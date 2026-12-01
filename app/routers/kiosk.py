from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from app import db
from app import debt_thresholds
from app import group_logo_util
from app import kiosk_sounds
from app import ledger_service
from app import system_settings
from app.ledger_service import add_purchase, last_settlement, oldest_open_age_days, user_balance_cents
from app.templates_env import TEMPLATES

router = APIRouter(tags=["kiosk"])


@router.get("/", response_class=HTMLResponse)
def kiosk_home(request: Request) -> Response:
    with db.get_connection() as conn:
        settings = system_settings.get_timeout_settings(conn)
        if bool(settings.get("kiosk_skip_group_selection")):
            users = db.fetch_all(
                conn,
                """
                SELECT u.id, u.name, g.name AS group_name
                FROM users u
                JOIN user_groups g ON g.id = u.group_id
                ORDER BY u.name COLLATE NOCASE, g.name COLLATE NOCASE
                """,
            )
            letters: list[str] = []
            seen: set[str] = set()
            for row in users:
                name = str(row["name"] or "").strip()
                if not name:
                    continue
                letter = name[0].upper()
                if letter not in seen:
                    seen.add(letter)
                    letters.append(letter)
            return TEMPLATES.TemplateResponse(
                request,
                "kiosk/members.html",
                {
                    "group": None,
                    "users": users,
                    "letters": letters,
                    "all_users_mode": True,
                    "title": "Nutzer",
                },
            )
        groups = db.fetch_all(
            conn,
            """
            SELECT id, name, has_logo, tile_show_name, tile_logo_size
            FROM user_groups
            ORDER BY sort_order, name COLLATE NOCASE
            """,
        )
    return TEMPLATES.TemplateResponse(
        request,
        "kiosk/groups.html",
        {"groups": groups, "title": "Kiosk"},
    )


@router.get("/group-logo/{group_id}")
def kiosk_group_logo(group_id: int) -> FileResponse:
    with db.get_connection() as conn:
        row = db.fetch_one(
            conn,
            "SELECT id, has_logo FROM user_groups WHERE id = ?",
            (group_id,),
        )
    if not row or int(row["has_logo"] or 0) != 1:
        raise HTTPException(status_code=404, detail="Kein Logo")
    path = group_logo_util.logo_file_path(group_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Datei fehlt")
    return FileResponse(
        path,
        media_type="image/png",
        filename=f"group-{group_id}.png",
    )


@router.get("/top-ten", response_class=HTMLResponse)
def kiosk_top_ten(request: Request, ranking: str = "entries") -> HTMLResponse:
    ranking_mode = "payments" if ranking == "payments" else "entries"
    with db.get_connection() as conn:
        rows = ledger_service.top_ten_active_users(conn, ranking_mode)
    return TEMPLATES.TemplateResponse(
        request,
        "kiosk/top_ten.html",
        {"title": "Top Ten", "rows": rows, "ranking_mode": ranking_mode},
    )


@router.get("/preisliste", response_class=HTMLResponse)
def kiosk_preisliste(request: Request) -> HTMLResponse:
    with db.get_connection() as conn:
        products = db.fetch_all(
            conn,
            """
            SELECT name, price_cents
            FROM products
            WHERE active = 1
              AND show_in_pricelist = 1
            ORDER BY sort_order, name COLLATE NOCASE
            """,
        )
    return TEMPLATES.TemplateResponse(
        request,
        "kiosk/preisliste.html",
        {"title": "Preisliste", "products": products},
    )


@router.get("/g/{group_id}", response_class=HTMLResponse)
def kiosk_group(request: Request, group_id: int) -> HTMLResponse:
    with db.get_connection() as conn:
        g = db.fetch_one(conn, "SELECT id, name FROM user_groups WHERE id = ?", (group_id,))
        if not g:
            raise HTTPException(status_code=404, detail="Gruppe nicht gefunden")
        users = db.fetch_all(
            conn,
            """
            SELECT id, name FROM users
            WHERE group_id = ?
            ORDER BY sort_order, name COLLATE NOCASE
            """,
            (group_id,),
        )
    return TEMPLATES.TemplateResponse(
        request,
        "kiosk/members.html",
        {
            "group": g,
            "users": users,
            "letters": [],
            "all_users_mode": False,
            "title": g["name"],
        },
    )


@router.get("/u/{user_id}", response_class=HTMLResponse)
def kiosk_user(request: Request, user_id: int) -> HTMLResponse:
    with db.get_connection() as conn:
        u = db.fetch_one(
            conn,
            """
            SELECT u.id, u.name, u.group_id, g.name AS group_name
            FROM users u
            JOIN user_groups g ON g.id = u.group_id
            WHERE u.id = ?
            """,
            (user_id,),
        )
        if not u:
            raise HTTPException(status_code=404, detail="Nutzer nicht gefunden")
        balance = user_balance_cents(conn, user_id)
        t1, t2, t3 = debt_thresholds.get_thresholds(conn)
        d1, d2, d3 = debt_thresholds.get_age_thresholds(conn)
        m1, m2, m3 = debt_thresholds.get_threshold_messages(conn)
        v1, v2, v3 = debt_thresholds.get_warn_volumes_percent(conn)
        repeat_warn_2, repeat_warn_3 = debt_thresholds.get_warn_repeat_on_purchase(conn)
        age_days = oldest_open_age_days(conn, user_id)
        debt_reminder_level = debt_thresholds.reminder_level(balance, t1, t2, t3, age_days, d1, d2, d3)
        debt_message = ""
        if debt_reminder_level == 1:
            debt_message = m1
        elif debt_reminder_level == 2:
            debt_message = m2
        elif debt_reminder_level == 3:
            debt_message = m3
        last_s = last_settlement(conn, user_id)
        products = db.fetch_all(
            conn,
            """
            SELECT p.id, p.name, p.price_cents
            FROM products p
            LEFT JOIN product_group_hidden pgh
                ON pgh.product_id = p.id
                AND pgh.group_id = ?
            WHERE p.active = 1
              AND pgh.product_id IS NULL
            ORDER BY p.sort_order, p.name COLLATE NOCASE
            """,
            (int(u["group_id"]),),
        )
    sound_urls = kiosk_sounds.get_sound_urls()
    return TEMPLATES.TemplateResponse(
        request,
        "kiosk/user.html",
        {
            "user": u,
            "balance_cents": balance,
            "display_balance_cents": -balance,
            "debt_reminder_level": debt_reminder_level,
            "debt_message": debt_message,
            "debt_threshold_1": t1,
            "debt_threshold_2": t2,
            "debt_threshold_3": t3,
            "warn_volume_1": v1 / 100.0,
            "warn_volume_2": v2 / 100.0,
            "warn_volume_3": v3 / 100.0,
            "warn_repeat_2": repeat_warn_2,
            "warn_repeat_3": repeat_warn_3,
            "sound_click_url": sound_urls["click"],
            "sound_warn1_url": sound_urls["warn1"],
            "sound_warn2_url": sound_urls["warn2"],
            "sound_warn3_url": sound_urls["warn3"],
            "last_settlement": last_s,
            "products": products,
            "title": u["name"],
        },
    )


@router.post("/u/{user_id}/add")
def kiosk_add(
    request: Request,
    user_id: int,
    product_id: int = Form(...),
) -> Response:
    with db.get_connection() as conn:
        u = db.fetch_one(conn, "SELECT id FROM users WHERE id = ?", (user_id,))
        if not u:
            raise HTTPException(status_code=404)
        p = db.fetch_one(
            conn,
            """
            SELECT p.id, p.name, p.price_cents, p.active
            FROM users u
            JOIN products p ON p.id = ?
            LEFT JOIN product_group_hidden pgh
                ON pgh.product_id = p.id
                AND pgh.group_id = u.group_id
            WHERE u.id = ?
              AND p.active = 1
              AND pgh.product_id IS NULL
            """,
            (product_id, user_id),
        )
        if not p:
            raise HTTPException(status_code=400, detail="Artikel ungültig")
        desc = f'{p["name"]} (x1)'
        add_purchase(conn, user_id, int(p["id"]), desc, int(p["price_cents"]))
        balance = user_balance_cents(conn, user_id)
        t1, t2, t3 = debt_thresholds.get_thresholds(conn)
        d1, d2, d3 = debt_thresholds.get_age_thresholds(conn)
        m1, m2, m3 = debt_thresholds.get_threshold_messages(conn)
        age_days = oldest_open_age_days(conn, user_id)
        debt_reminder_level = debt_thresholds.reminder_level(
            balance, t1, t2, t3, age_days, d1, d2, d3
        )
        debt_message = ""
        if debt_reminder_level == 1:
            debt_message = m1
        elif debt_reminder_level == 2:
            debt_message = m2
        elif debt_reminder_level == 3:
            debt_message = m3

    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept:
        return JSONResponse(
            {
                "ok": True,
                "balance_cents": balance,
                "display_balance_cents": -balance,
                "debt_reminder_level": debt_reminder_level,
                "debt_message": debt_message,
            }
        )
    return RedirectResponse(url=f"/u/{user_id}", status_code=303)


@router.get("/egg/flappy", response_class=HTMLResponse)
def kiosk_flappy_easter_egg(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
        request,
        "kiosk/flappy.html",
        {"title": "Flappy"},
    )
