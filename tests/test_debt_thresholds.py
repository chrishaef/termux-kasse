from __future__ import annotations

from fastapi.testclient import TestClient

from app import db
from app import debt_thresholds
from app.ledger_service import add_purchase, count_users_open_balance_gte
from app.main import app


def test_reminder_level_bands() -> None:
    t1, t2, t3 = 100, 200, 300
    assert debt_thresholds.reminder_level(0, t1, t2, t3) == 0
    assert debt_thresholds.reminder_level(50, t1, t2, t3) == 0
    assert debt_thresholds.reminder_level(100, t1, t2, t3) == 1
    assert debt_thresholds.reminder_level(199, t1, t2, t3) == 1
    assert debt_thresholds.reminder_level(200, t1, t2, t3) == 2
    assert debt_thresholds.reminder_level(299, t1, t2, t3) == 2
    assert debt_thresholds.reminder_level(300, t1, t2, t3) == 3
    assert debt_thresholds.reminder_level(5000, t1, t2, t3) == 3


def test_count_users_open_balance_gte() -> None:
    with TestClient(app):
        with db.get_connection() as conn:
            assert count_users_open_balance_gte(conn, 1) == 0
            assert count_users_open_balance_gte(conn, 0) == 0


def test_admin_shows_global_alert_when_balance_reaches_t3() -> None:
    with TestClient(app) as client:
        client.post("/admin/login", data={"password": "admin"}, follow_redirects=False)
        client.post(
            "/admin/debt-thresholds",
            data={
                "threshold_a_eur": "1",
                "threshold_b_eur": "2",
                "threshold_c_eur": "3",
                "age_threshold_a_days": "7",
                "age_threshold_b_days": "21",
                "age_threshold_c_days": "45",
            },
        )
        client.post("/admin/groups", data={"name": "G1"})
        with db.get_connection() as conn:
            gid = int(conn.execute("SELECT id FROM user_groups LIMIT 1").fetchone()[0])
        client.post("/admin/users", data={"name": "Max", "group_id": str(gid)})
        client.post(
            "/admin/products",
            data={"name": "Teuer", "price_eur": "5.00"},
        )
        with db.get_connection() as conn:
            uid = int(conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0])
            pid = int(conn.execute("SELECT id FROM products LIMIT 1").fetchone()[0])
            add_purchase(conn, uid, pid, "Teuer (x1)", 500)

        r = client.get("/admin")
        assert r.status_code == 200
        assert "Warnung 1 Nutzer über dem Limit" in r.text
        assert "admin-debt-global-alert" in r.text

        ru = client.get(f"/u/{uid}")
        assert ru.status_code == 200
        assert "k-debt-banner" in ru.text
        assert "-5,00 €" in ru.text


def test_admin_can_store_custom_threshold_messages() -> None:
    with TestClient(app) as client:
        client.post("/admin/login", data={"password": "admin"}, follow_redirects=False)
        client.post(
            "/admin/debt-thresholds",
            data={
                "threshold_a_eur": "1",
                "threshold_b_eur": "2",
                "threshold_c_eur": "3",
                "age_threshold_a_days": "7",
                "age_threshold_b_days": "21",
                "age_threshold_c_days": "45",
                "message_1": "Bitte zeitnah zahlen",
                "message_2": "Bitte diese Woche zahlen",
                "message_3": "Bitte sofort mit Admin klaeren",
            },
            follow_redirects=False,
        )
        client.post("/admin/groups", data={"name": "G1"})
        with db.get_connection() as conn:
            gid = int(conn.execute("SELECT id FROM user_groups LIMIT 1").fetchone()[0])
        client.post("/admin/users", data={"name": "Lea", "group_id": str(gid)})
        client.post("/admin/products", data={"name": "Wasser", "price_eur": "3.00"})
        with db.get_connection() as conn:
            uid = int(conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0])
            pid = int(conn.execute("SELECT id FROM products LIMIT 1").fetchone()[0])
            add_purchase(conn, uid, pid, "Wasser (x1)", 300)
        ru = client.get(f"/u/{uid}")
        assert ru.status_code == 200
        assert "Bitte sofort mit Admin klaeren" in ru.text


def test_age_based_warnstufe_can_trigger_level_3() -> None:
    with TestClient(app) as client:
        client.post("/admin/login", data={"password": "admin"}, follow_redirects=False)
        client.post(
            "/admin/debt-thresholds",
            data={
                "threshold_a_eur": "100",
                "threshold_b_eur": "200",
                "threshold_c_eur": "300",
                "age_threshold_a_days": "1",
                "age_threshold_b_days": "2",
                "age_threshold_c_days": "3",
                "message_1": "S1",
                "message_2": "S2",
                "message_3": "S3",
            },
            follow_redirects=False,
        )
        client.post("/admin/groups", data={"name": "G1"})
        with db.get_connection() as conn:
            gid = int(conn.execute("SELECT id FROM user_groups LIMIT 1").fetchone()[0])
        client.post("/admin/users", data={"name": "Tim", "group_id": str(gid)})
        client.post("/admin/products", data={"name": "Snack", "price_eur": "1.00"})
        with db.get_connection() as conn:
            uid = int(conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0])
            pid = int(conn.execute("SELECT id FROM products LIMIT 1").fetchone()[0])
            add_purchase(conn, uid, pid, "Snack", 100)
            conn.execute(
                "UPDATE ledger_entries SET created_at = '2020-01-01T00:00:00' WHERE user_id = ?",
                (uid,),
            )
        r = client.get("/admin")
        assert r.status_code == 200
        assert "Warnung 1 Nutzer über dem Limit" in r.text


def test_warn_repeat_on_purchase_is_opt_in_for_levels_2_and_3() -> None:
    with TestClient(app) as client:
        client.post("/admin/login", data={"password": "admin"}, follow_redirects=False)
        page = client.get("/admin/debt-thresholds")
        assert page.status_code == 200
        assert 'name="repeat_warn_2"' in page.text
        assert 'name="repeat_warn_3"' in page.text
        assert "Bei jeder Buchung abspielen, solange Warnstufe 2 gilt" in page.text

        client.post("/admin/groups", data={"name": "G1"})
        with db.get_connection() as conn:
            gid = int(conn.execute("SELECT id FROM user_groups LIMIT 1").fetchone()[0])
        client.post("/admin/users", data={"name": "U1", "group_id": str(gid)})
        with db.get_connection() as conn:
            uid = int(conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0])
            assert debt_thresholds.get_warn_repeat_on_purchase(conn) == (False, False)

        user_page = client.get(f"/u/{uid}")
        assert "2: false" in user_page.text
        assert "3: false" in user_page.text

        save = client.post(
            "/admin/debt-thresholds",
            data={
                "threshold_a_eur": "5",
                "threshold_b_eur": "15",
                "threshold_c_eur": "30",
                "age_threshold_a_days": "7",
                "age_threshold_b_days": "21",
                "age_threshold_c_days": "45",
                "repeat_warn_2": "1",
                "repeat_warn_3": "1",
            },
            follow_redirects=False,
        )
        assert save.status_code == 303
        with db.get_connection() as conn:
            assert debt_thresholds.get_warn_repeat_on_purchase(conn) == (True, True)

        enabled = client.get(f"/u/{uid}")
        assert "2: true" in enabled.text
        assert "3: true" in enabled.text

        client.post(
            "/admin/debt-thresholds",
            data={
                "threshold_a_eur": "5",
                "threshold_b_eur": "15",
                "threshold_c_eur": "30",
                "age_threshold_a_days": "7",
                "age_threshold_b_days": "21",
                "age_threshold_c_days": "45",
            },
            follow_redirects=False,
        )
        with db.get_connection() as conn:
            assert debt_thresholds.get_warn_repeat_on_purchase(conn) == (False, False)
