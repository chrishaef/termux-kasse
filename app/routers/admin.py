from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from app import admin_auth
from app import app_logging
from app import backup_service
from app import branding
from app import db
from app import debt_thresholds
from app import group_logo_util
from app import kiosk_notice
from app import kiosk_sounds
from app import ledger_service
from app import sort_order_util
from app import system_settings
from app.config import data_dir, db_path, read_master_password, year_end_exports_dir
from app.db import init_db
from app.export_service import (
    build_pdf_bytes,
    build_statistics_pdf_bytes,
    build_statistics_xlsx_bytes,
    build_xlsx_bytes,
    build_year_end_pdf_bytes,
    build_year_end_xlsx_bytes,
)
from app.templates_env import TEMPLATES

router = APIRouter(prefix="/admin", tags=["admin"])
ADMIN_LOG = app_logging.get_logger("admin")
LOG_VIEW_MAX_BYTES = 128_000
LOG_VIEW_MAX_LINES = 400
ROLLBACK_STATE_FILE = "last_update_rollback.json"


def _backup_archive_dir() -> Path:
    return backup_service.backup_archive_dir()


def _root_dir() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _syslog_base_paths() -> dict[str, Path]:
    root = _root_dir()
    return {
        "app": app_logging.app_log_path(),
        "server": root / "server.log",
        "update-trigger": root / "update-trigger.log",
    }


def _syslog_path_for_key(key: str) -> Path | None:
    if "." in key or "/" in key or "\\" in key:
        return None
    base_key, _, suffix = key.partition(":")
    base_path = _syslog_base_paths().get(base_key)
    if base_path is None:
        return None
    if not suffix:
        return base_path
    if not suffix.isdigit():
        return None
    idx = int(suffix)
    if idx < 1 or idx > app_logging.PLAIN_LOG_BACKUP_COUNT:
        return None
    return base_path.with_name(f"{base_path.name}.{idx}")


def _available_syslogs() -> list[dict[str, Any]]:
    logs: list[dict[str, Any]] = []
    root = _root_dir()
    for base_key, base_path in _syslog_base_paths().items():
        candidates = [(base_key, base_path)]
        candidates.extend(
            (f"{base_key}:{idx}", base_path.with_name(f"{base_path.name}.{idx}"))
            for idx in range(1, app_logging.PLAIN_LOG_BACKUP_COUNT + 1)
        )
        for key, path in candidates:
            if not path.exists() or not path.is_file():
                continue
            stat = path.stat()
            logs.append(
                {
                    "key": key,
                    "name": path.name,
                    "path_label": str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
                    "size_kb": max(1, round(stat.st_size / 1024)),
                    "modified_label": datetime.fromtimestamp(stat.st_mtime).strftime("%d.%m.%y %H:%M:%S"),
                }
            )
    return logs


def _read_syslog_tail(path: Path) -> list[str]:
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - LOG_VIEW_MAX_BYTES), os.SEEK_SET)
        data = f.read()
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > LOG_VIEW_MAX_LINES:
        lines = lines[-LOG_VIEW_MAX_LINES:]
    lines = list(reversed(lines))
    if data and len(data) >= LOG_VIEW_MAX_BYTES:
        lines.append(f"... nur die neuesten {LOG_VIEW_MAX_LINES} Zeilen / {LOG_VIEW_MAX_BYTES // 1024} KB werden angezeigt ...")
    return lines


def _backup_archive_list() -> list[dict]:
    return backup_service.backup_archive_list()


def _backup_archive_prune() -> None:
    backup_service.backup_archive_prune()


def _rollback_state_path() -> Path:
    return data_dir() / ROLLBACK_STATE_FILE


def _git_head_full(root: Path) -> str:
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        value = (head.stdout or "").strip()
        if re.fullmatch(r"[0-9a-f]{40}", value):
            return value
    except Exception:
        pass
    return ""


def _git_commit_exists(root: Path, commit: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        return False
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        return result.returncode == 0
    except Exception:
        return False


def _write_update_rollback_state(
    *,
    root: Path,
    update_channel: str,
    previous_commit: str,
    backup_path: Path | None,
) -> dict[str, str]:
    state = {
        "version": "1",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "previous_commit": previous_commit,
        "previous_commit_short": previous_commit[:7],
        "previous_branch": _current_branch(root),
        "update_channel": update_channel,
        "backup_name": backup_path.name if backup_path is not None else "",
    }
    path = _rollback_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=True, indent=2), encoding="utf-8")
    return state


def _read_update_rollback_state() -> dict[str, str] | None:
    path = _rollback_state_path()
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    commit = str(raw.get("previous_commit") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    backup_name = str(raw.get("backup_name") or "").strip()
    return {
        "created_at": str(raw.get("created_at") or ""),
        "previous_commit": commit,
        "previous_commit_short": str(raw.get("previous_commit_short") or commit[:7]),
        "previous_branch": str(raw.get("previous_branch") or ""),
        "update_channel": str(raw.get("update_channel") or ""),
        "backup_name": backup_name,
        "backup_exists": "1"
        if backup_name and (backup_service.backup_archive_dir() / backup_name).is_file()
        else "0",
    }


def _redirect_login(request: Request) -> Optional[RedirectResponse]:
    if not request.session.get("admin_user"):
        return RedirectResponse("/admin/login", status_code=303)
    return None


def _update_pid_path() -> Path:
    root = Path(__file__).resolve().parent.parent.parent
    return root / "update-trigger.pid"


def _is_update_running() -> bool:
    pid_path = _update_pid_path()
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
        pid = int(raw)
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        try:
            pid_path.unlink(missing_ok=True)
        except Exception:
            pass
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _current_branch(root: Path) -> str:
    try:
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
        name = (branch.stdout or "").strip()
        if name and name != "HEAD":
            return name
    except Exception:
        pass
    return "main"


def _default_remote_branch(root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        ref = (out.stdout or "").strip()
        if ref.startswith("origin/") and len(ref) > len("origin/"):
            return ref[len("origin/") :]
    except Exception:
        pass
    return _current_branch(root)


def _trigger_background_update(update_channel: str = "release") -> None:
    root = Path(__file__).resolve().parent.parent.parent
    run_script = root / "run.sh"
    if not run_script.exists():
        raise FileNotFoundError("run.sh nicht gefunden")
    if _is_update_running():
        raise RuntimeError("Update läuft bereits")
    log_path = root / "update-trigger.log"
    app_logging.rotate_plain_log(
        log_path,
        max_bytes=app_logging.UPDATE_LOG_MAX_BYTES,
    )
    pid_path = _update_pid_path()
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(f"\n=== Update ausgelöst: {datetime.now().isoformat()} ===\n")
        previous_commit = _git_head_full(root)
        backup_path = None
        if previous_commit:
            log_file.write(f">>> Rollback-Ziel vor Update: {previous_commit[:7]}\n")
        try:
            backup_path = backup_service.create_system_backup_archive(
                automatic=True,
                purpose="pre_update",
                source_commit=previous_commit or None,
            )
            if backup_path is not None:
                log_file.write(f">>> Pre-Update-Backup erstellt: {backup_path.name}\n")
            else:
                log_file.write(">>> Kein Pre-Update-Backup erstellt: Datenbank nicht gefunden.\n")
        except Exception as ex:
            log_file.write(f">>> Pre-Update-Backup fehlgeschlagen: {ex}\n")
            raise
        if previous_commit:
            _write_update_rollback_state(
                root=root,
                update_channel=update_channel,
                previous_commit=previous_commit,
                backup_path=backup_path,
            )
        log_file.flush()
        # Older run.sh used flock and let uvicorn inherit the lock fd, which
        # blocked every later update. Clear stale lock dirs before starting.
        for stale_lock in (root / ".run.lock.dir", root / ".run.lock"):
            try:
                if stale_lock.is_dir():
                    shutil.rmtree(stale_lock, ignore_errors=True)
                elif stale_lock.exists():
                    stale_lock.unlink()
            except OSError as ex:
                log_file.write(f">>> Hinweis: Lock konnte nicht geleert werden ({stale_lock.name}): {ex}\n")
        cmd = ["bash", str(run_script)]
        if update_channel == "commit":
            cmd.append("--update-mode=commit")
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        pid_path.write_text(str(proc.pid), encoding="utf-8")


def _trigger_background_rollback(state: dict[str, str]) -> None:
    root = Path(__file__).resolve().parent.parent.parent
    if _is_update_running():
        raise RuntimeError("Update oder Rollback läuft bereits")
    commit = str(state.get("previous_commit") or "").strip().lower()
    if not _git_commit_exists(root, commit):
        raise RuntimeError("Rollback-Commit nicht gefunden")
    log_path = root / "update-trigger.log"
    app_logging.rotate_plain_log(
        log_path,
        max_bytes=app_logging.UPDATE_LOG_MAX_BYTES,
    )
    pid_path = _update_pid_path()
    server_log = root / "server.log"
    venv_activate = root / ".venv" / "bin" / "activate"
    uvicorn_path = root / ".venv" / "bin" / "uvicorn"
    script = f"""
set -e
cd {shlex.quote(str(root))}
echo "=== Rollback ausgelöst: $(date -Iseconds) ==="
echo ">>> Ziel-Commit: {commit[:7]} ({commit})"
echo ">>> Setze Code auf gespeicherten Commit zurück"
git checkout -f {shlex.quote(commit)}
if [ -f {shlex.quote(str(venv_activate))} ]; then
  . {shlex.quote(str(venv_activate))}
fi
if [ -f requirements.txt ]; then
  echo ">>> pip install -r requirements.txt"
  pip install -q -r requirements.txt
fi
date +"%Y-%m-%d %H:%M:%S" > {shlex.quote(str(root / ".last_sync"))}
sleep 2
echo ">>> Beende bisherigen Server"
if [ -f {shlex.quote(str(root / ".server.pid"))} ]; then
  OLD_PID="$(cat {shlex.quote(str(root / ".server.pid"))} 2>/dev/null || true)"
  if [ -n "$OLD_PID" ]; then kill "$OLD_PID" 2>/dev/null || true; fi
  rm -f {shlex.quote(str(root / ".server.pid"))}
fi
pkill -f "uvicorn app.main:app" 2>/dev/null || true
sleep 1
echo ">>> Starte Server nach Rollback"
if [ -x {shlex.quote(str(uvicorn_path))} ]; then
  nohup {shlex.quote(str(uvicorn_path))} app.main:app --host "${{HOST:-0.0.0.0}}" --port "${{PORT:-8000}}" --no-access-log >> {shlex.quote(str(server_log))} 2>&1 &
else
  nohup uvicorn app.main:app --host "${{HOST:-0.0.0.0}}" --port "${{PORT:-8000}}" --no-access-log >> {shlex.quote(str(server_log))} 2>&1 &
fi
echo $! > {shlex.quote(str(root / ".server.pid"))}
echo ">>> Rollback abgeschlossen"
"""
    with log_path.open("a", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            ["bash", "-lc", script],
            cwd=str(root),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        pid_path.write_text(str(proc.pid), encoding="utf-8")


def _system_update_precheck() -> dict[str, str | bool]:
    root = Path(__file__).resolve().parent.parent.parent
    branch = _default_remote_branch(root)
    installed_version = "unbekannt"
    installed_commit = "unbekannt"
    installed_head_full = ""
    try:
        version = subprocess.run(
            ["git", "describe", "--tags", "--abbrev=0"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
        vtag = (version.stdout or "").strip()
        if vtag:
            installed_version = re.sub(r"^[vV]", "", vtag)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
        installed_head_full = (head.stdout or "").strip()
        if installed_head_full:
            installed_commit = installed_head_full[:7]
    except Exception:
        pass

    online = False
    latest_version = "unbekannt"
    latest_commit = "unbekannt"
    latest_head_full = ""
    try:
        remote_tags = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", "origin"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=2.5,
        )
        best_tag: tuple[int, int, int] | None = None
        best_version = "unbekannt"
        for raw_line in (remote_tags.stdout or "").splitlines():
            parts = raw_line.strip().split()
            if len(parts) != 2:
                continue
            ref = parts[1]
            m = re.fullmatch(r"refs/tags/v?(\d+)\.(\d+)\.(\d+)", ref)
            if not m:
                continue
            key = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if best_tag is None or key > best_tag:
                best_tag = key
                best_version = f"{key[0]}.{key[1]}.{key[2]}"
        if best_tag is not None:
            latest_version = best_version

        remote = subprocess.run(
            ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=2.5,
        )
        line = (remote.stdout or "").strip()
        sha = line.split()[0] if line else ""
        if remote.returncode == 0 and sha:
            online = True
            latest_head_full = sha
            latest_commit = sha[:7]
    except Exception:
        online = False
        latest_commit = "unbekannt"

    def _parse_semver(raw: str) -> tuple[int, int, int] | None:
        m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", (raw or "").strip())
        if not m:
            return None
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))

    installed_ver = _parse_semver(installed_version)
    latest_ver = _parse_semver(latest_version)
    release_update_available = bool(
        online and installed_ver is not None and latest_ver is not None and latest_ver > installed_ver
    )
    commit_update_available = bool(
        online and installed_head_full and latest_head_full and installed_head_full != latest_head_full
    )
    commit_only_update_available = bool(commit_update_available and not release_update_available)
    update_available = bool(release_update_available or commit_update_available)
    return {
        "online": online,
        "online_label": "Ja" if online else "Nein",
        "online_badge": "online" if online else "offline",
        "installed_version_commit": f"{installed_version} ({installed_commit})",
        "latest_version_commit": f"{latest_version} ({latest_commit})",
        "update_available": update_available,
        "commit_update_available": commit_update_available,
        "release_update_available": release_update_available,
        "commit_only_update_available": commit_only_update_available,
    }


def _read_update_log_snippet(max_lines: int = 80) -> list[str]:
    root = Path(__file__).resolve().parent.parent.parent
    log_path = root / "update-trigger.log"
    try:
        if not log_path.exists():
            return []
        lines = [line.rstrip("\r\n") for line in log_path.read_text(encoding="utf-8").splitlines()]
        if not lines:
            return []
        return list(reversed(lines[-max_lines:]))
    except Exception:
        return []


def _parse_price_eur_to_cents(raw: str) -> int:
    s = raw.strip().replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        raise ValueError("Preis ungültig")
    return int(round(float(s) * 100))


def _parse_optional_percent(raw: str, fallback: int) -> int:
    value = (raw or "").strip()
    if not value:
        return fallback
    return int(value)


def _parse_signed_eur_to_cents(raw: str) -> int:
    s = raw.strip().replace(",", ".")
    if not re.fullmatch(r"-?\d+(\.\d{1,2})?", s):
        raise ValueError("Betrag ungültig")
    return int(round(float(s) * 100))


GROUP_TILE_LOGO_SIZES = ("small", "normal", "large", "xlarge", "max")


def _normalize_group_tile_logo_size(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in GROUP_TILE_LOGO_SIZES else "normal"


_FN_UNSAFE = re.compile(r'[\s<>:"/\\|?*\x00-\x1f]+')


def _settlement_filename_stem(header: sqlite3.Row) -> str:
    name = str(header["user_name"] or "Nutzer").strip() or "Nutzer"
    name = _FN_UNSAFE.sub("_", name)
    name = re.sub(r"_+", "_", name).strip("_") or "Nutzer"
    name = name[:45]
    created = str(header["created_at"] or "")
    if len(created) >= 10 and created[4] == "-" and created[7] == "-":
        day = created[:10]
    else:
        day = "unbekannt"
    return f"Abrechnung_{name}_{day}"


def _year_end_export_stem(created_iso: str) -> str:
    s = (created_iso or "")[:19].replace(":", "-")
    s = _FN_UNSAFE.sub("_", s)
    return f"Jahresabschluss_{s}" if s else "Jahresabschluss"


def _attachment_disposition(stem: str, ext: str) -> str:
    ext = ext if ext.startswith(".") else f".{ext}"
    full = f"{stem}{ext}"
    ascii_fallback = full.encode("ascii", "replace").decode("ascii").replace("?", "_")[:180]
    if not ascii_fallback.strip():
        ascii_fallback = f"abrechnung{ext}"
    # Some Android WebView/DownloadManager combinations ignore or misparse filename*
    # and then derive broken names like "pdf.odf". A plain ASCII filename is the
    # most reliable cross-platform fallback for this kiosk deployment.
    return f'attachment; filename="{ascii_fallback}"'


def _parse_date_input(raw: str | None) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="Datum ungültig (YYYY-MM-DD)")
    return dt.strftime("%Y-%m-%dT00:00:00")


def _parse_date_end_input(raw: str | None) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="Datum ungültig (YYYY-MM-DD)")
    end = dt + timedelta(days=1) - timedelta(seconds=1)
    return end.strftime("%Y-%m-%dT%H:%M:%S")


@router.get("/login", response_class=HTMLResponse)
def admin_login_form(request: Request) -> Response:
    if request.session.get("admin_user"):
        return RedirectResponse("/admin", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/login.html",
        {"title": "Admin-Login"},
    )


@router.post("/login")
def admin_login_post(
    request: Request,
    password: str = Form(...),
) -> Response:
    with db.get_connection() as conn:
        ok, is_master = admin_auth.verify_admin_password(conn, password)
    if not ok:
        app_logging.log_event(ADMIN_LOG, 30, "admin_login_failed", request)
        return TEMPLATES.TemplateResponse(
            request,
            "admin/login.html",
            {"title": "Admin-Login", "error": "Passwort ungültig"},
            status_code=401,
        )
    request.session["admin_user"] = "master" if is_master else "admin"
    request.session["admin_master"] = bool(is_master)
    app_logging.log_event(ADMIN_LOG, 20, "admin_login_success", request, master=bool(is_master))
    return RedirectResponse("/admin", status_code=303)


@router.post("/logout")
def admin_logout(request: Request) -> RedirectResponse:
    request.session.clear()
    with db.get_connection() as conn:
        timeouts = system_settings.get_timeout_settings(conn)
    target = "/preisliste" if timeouts["kiosk_preisliste_enabled"] else "/"
    app_logging.log_event(ADMIN_LOG, 20, "admin_logout", request, target=target)
    return RedirectResponse(target, status_code=303)


@router.get("/password", response_class=HTMLResponse)
def admin_password_form(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    return TEMPLATES.TemplateResponse(
        request,
        "admin/password.html",
        {
            "title": "Passwort ändern",
            "saved": request.query_params.get("saved") == "1",
        },
    )


@router.post("/password")
def admin_password_post(
    request: Request,
    master_password: str = Form(...),
    new_password: str = Form(...),
    new_password2: str = Form(...),
) -> Response:
    if (r := _redirect_login(request)):
        return r
    if not new_password or len(new_password) < 4:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/password.html",
            {
                "title": "Passwort ändern",
                "error": "Neues Passwort muss mindestens 4 Zeichen haben.",
            },
            status_code=400,
        )
    if new_password != new_password2:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/password.html",
            {
                "title": "Passwort ändern",
                "error": "Neue Passwörter stimmen nicht überein.",
            },
            status_code=400,
        )
    if read_master_password() is None:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/password.html",
            {
                "title": "Passwort ändern",
                "error": "Kein Master-Passwort konfiguriert.",
            },
            status_code=400,
        )
    if not admin_auth.is_master_password(master_password):
        return TEMPLATES.TemplateResponse(
            request,
            "admin/password.html",
            {
                "title": "Passwort ändern",
                "error": "Master-Passwort falsch.",
            },
            status_code=400,
        )
    with db.get_connection() as conn:
        admin_auth.set_regular_password(conn, new_password)
    app_logging.log_event(ADMIN_LOG, 20, "admin_password_changed", request)
    return RedirectResponse("/admin/password?saved=1", status_code=303)


@router.get("", response_class=HTMLResponse)
def admin_dashboard(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        stats = {
            "groups": db.fetch_one(conn, "SELECT COUNT(*) AS c FROM user_groups", ())["c"],
            "users": db.fetch_one(conn, "SELECT COUNT(*) AS c FROM users", ())["c"],
            "products": db.fetch_one(conn, "SELECT COUNT(*) AS c FROM products", ())["c"],
        }
        finance = ledger_service.finance_overview(conn)
        today_row = db.fetch_one(
            conn,
            """
            SELECT
                COUNT(*) AS entries_count,
                COALESCE(SUM(amount_cents), 0) AS total_cents
            FROM ledger_entries
            WHERE date(created_at, 'localtime') = date('now', 'localtime')
            """,
            (),
        )
        last_auto_backup_at = backup_service.get_last_existing_auto_backup_at()

    today_entries_count = int(today_row["entries_count"]) if today_row else 0
    today_total_cents = int(today_row["total_cents"]) if today_row else 0
    if last_auto_backup_at:
        next_due = last_auto_backup_at + timedelta(days=backup_service.AUTO_BACKUP_INTERVAL_DAYS)
        remaining_days = max(0, (next_due.date() - datetime.now().date()).days)
        auto_backup_label = last_auto_backup_at.strftime("%d.%m.%y")
        auto_backup_next_label = f"in {remaining_days} Tag{'en' if remaining_days != 1 else ''}"
    else:
        auto_backup_label = "noch nicht erfolgt"
        auto_backup_next_label = "sofort fällig"

    usage = shutil.disk_usage(str(data_dir()))
    free_gb = usage.free / (1024**3)
    used_gb = usage.used / (1024**3)
    disk_free_used_label = f"{free_gb:.1f} GB frei / {used_gb:.1f} GB belegt"

    return TEMPLATES.TemplateResponse(
        request,
        "admin/dashboard.html",
        {
            "title": "Admin",
            "stats": stats,
            "finance": finance,
            "telemetry_extra": {
                "auto_backup_label": auto_backup_label,
                "auto_backup_next_label": auto_backup_next_label,
                "today_entries_count": today_entries_count,
                "today_total_cents": today_total_cents,
                "disk_free_used_label": disk_free_used_label,
            },
        },
    )


@router.get("/syslogs", response_class=HTMLResponse)
def admin_syslogs(request: Request, log: str | None = Query(default=None)) -> Response:
    if (r := _redirect_login(request)):
        return r
    logs = _available_syslogs()
    selected_key = (log or "").strip()
    if selected_key:
        selected_path = _syslog_path_for_key(selected_key)
        if selected_path is None or not selected_path.exists() or not selected_path.is_file():
            raise HTTPException(status_code=404, detail="Logdatei nicht gefunden")
    elif logs:
        selected_key = str(logs[0]["key"])
        selected_path = _syslog_path_for_key(selected_key)
    else:
        selected_path = None

    selected_lines: list[str] = []
    if selected_path is not None:
        selected_lines = _read_syslog_tail(selected_path)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/syslogs.html",
        {
            "title": "Syslogs",
            "logs": logs,
            "selected_key": selected_key,
            "selected_lines": selected_lines,
            "max_lines": LOG_VIEW_MAX_LINES,
            "max_kb": LOG_VIEW_MAX_BYTES // 1024,
        },
    )


@router.post("/system-update")
def admin_system_update_start(
    request: Request,
    master_password: str = Form(""),
    update_channel: str = Form("release"),
) -> Response:
    if (r := _redirect_login(request)):
        return r
    master_password = (master_password or "").strip()
    precheck = _system_update_precheck()
    update_running = _is_update_running()
    update_log_lines = _read_update_log_snippet()
    rollback_state = _read_update_rollback_state()
    if update_running:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "running",
                "started": False,
                "update_running": True,
                "rollback_state": rollback_state,
                "operation": "update",
            },
            status_code=409,
        )
    if read_master_password() is None:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "nomaster",
                "started": False,
                "update_running": False,
                "rollback_state": rollback_state,
                "operation": "update",
            },
            status_code=400,
        )
    if not admin_auth.is_master_password(master_password):
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "master",
                "started": False,
                "update_running": False,
                "rollback_state": rollback_state,
                "operation": "update",
            },
            status_code=400,
        )
    update_channel = (update_channel or "release").strip().lower()
    if update_channel not in ("release", "commit"):
        update_channel = "release"
    if update_channel == "commit" and not precheck.get("commit_update_available", False):
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "commit_unavailable",
                "started": False,
                "update_running": False,
                "rollback_state": rollback_state,
                "operation": "update",
            },
            status_code=400,
        )
    try:
        app_logging.log_event(
            ADMIN_LOG,
            20,
            "system_update_start",
            request,
            update_channel=update_channel,
        )
        _trigger_background_update(update_channel)
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "started": True,
                "err": None,
                "update_running": True,
                "rollback_state": _read_update_rollback_state(),
                "operation": "update",
            },
        )
    except Exception:
        app_logging.log_event(
            ADMIN_LOG,
            40,
            "system_update_start_failed",
            request,
            update_channel=update_channel,
        )
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "start",
                "started": False,
                "update_running": _is_update_running(),
                "rollback_state": _read_update_rollback_state(),
                "operation": "update",
            },
            status_code=500,
        )


@router.post("/system-update/rollback")
def admin_system_rollback_start(
    request: Request,
    master_password: str = Form(""),
) -> Response:
    if (r := _redirect_login(request)):
        return r
    precheck = _system_update_precheck()
    update_log_lines = _read_update_log_snippet()
    rollback_state = _read_update_rollback_state()
    if _is_update_running():
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "rollback_running",
                "started": False,
                "update_running": True,
                "rollback_state": rollback_state,
                "operation": "rollback",
            },
            status_code=409,
        )
    if rollback_state is None:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "rollback_unavailable",
                "started": False,
                "update_running": False,
                "rollback_state": None,
                "operation": "rollback",
            },
            status_code=400,
        )
    if read_master_password() is None:
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "nomaster",
                "started": False,
                "update_running": False,
                "rollback_state": rollback_state,
                "operation": "rollback",
            },
            status_code=400,
        )
    if not admin_auth.is_master_password((master_password or "").strip()):
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "rollback_master",
                "started": False,
                "update_running": False,
                "rollback_state": rollback_state,
                "operation": "rollback",
            },
            status_code=400,
        )
    try:
        app_logging.log_event(
            ADMIN_LOG,
            30,
            "system_rollback_start",
            request,
            target_commit=rollback_state["previous_commit_short"],
            backup=rollback_state.get("backup_name") or None,
        )
        _trigger_background_rollback(rollback_state)
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "started": True,
                "err": None,
                "update_running": True,
                "rollback_state": rollback_state,
                "operation": "rollback",
            },
        )
    except Exception:
        app_logging.log_event(
            ADMIN_LOG,
            40,
            "system_rollback_start_failed",
            request,
            target_commit=rollback_state["previous_commit_short"],
        )
        return TEMPLATES.TemplateResponse(
            request,
            "admin/system_update.html",
            {
                "title": "System-Update",
                "precheck": precheck,
                "update_log_lines": update_log_lines,
                "err": "rollback_start",
                "started": False,
                "update_running": _is_update_running(),
                "rollback_state": rollback_state,
                "operation": "rollback",
            },
            status_code=500,
        )


@router.get("/system-update", response_class=HTMLResponse)
def admin_system_update_page(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    precheck = _system_update_precheck()
    master_ok = bool(read_master_password())
    update_running = _is_update_running()
    update_log_lines = _read_update_log_snippet()
    rollback_state = _read_update_rollback_state()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/system_update.html",
        {
            "title": "System-Update",
            "precheck": precheck,
            "update_log_lines": update_log_lines,
            "master_configured": master_ok,
            "err": None,
            "started": False,
            "update_running": update_running,
            "rollback_state": rollback_state,
            "operation": "update",
        },
    )


@router.get("/system-update/result", response_class=HTMLResponse)
def admin_system_update_result_page(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    update_log_lines = _read_update_log_snippet()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/system_update_result.html",
        {
            "title": "System-Update Log",
            "update_log_lines": update_log_lines,
        },
    )


def _is_valid_sqlite_file(path: Path) -> bool:
    try:
        with sqlite3.connect(path) as conn:
            conn.execute("PRAGMA schema_version").fetchone()
        return True
    except Exception:
        return False


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        pass


def _replace_with_retry(src: Path, dst: Path, retries: int = 8, delay_s: float = 0.05) -> None:
    last_err: Exception | None = None
    for _ in range(retries):
        try:
            src.replace(dst)
            return
        except PermissionError as ex:
            last_err = ex
            time.sleep(delay_s)
    if last_err:
        raise last_err


def _sqlite_copy_into(src_path: Path, dst_path: Path) -> None:
    with sqlite3.connect(str(src_path)) as src_conn:
        with sqlite3.connect(str(dst_path)) as dst_conn:
            src_conn.backup(dst_conn)


def _build_backup_manifest(db_file: Path, exports_dir: Path, created_at: str) -> dict:
    return backup_service._build_backup_manifest(
        db_file,
        exports_dir,
        created_at,
        automatic=False,
    )


def _validate_backup_manifest(raw: bytes, zip_names: set[str]) -> bool:
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("format") != "kasse-system-backup":
        return False
    files = data.get("files")
    if not isinstance(files, dict):
        return False
    db_info = files.get("db")
    if not isinstance(db_info, dict):
        return False
    if db_info.get("path") != "kasse.db":
        return False
    return "kasse.db" in zip_names


def _parse_preview_payload(data: bytes) -> dict:
    if not data:
        raise ValueError("empty")
    if data.startswith(b"SQLite format 3\x00"):
        return {"kind": "legacy_db", "message": "Legacy-Backup (.db) erkannt."}
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = set(zf.namelist())
            if "kasse.db" not in names:
                raise ValueError("invalid")
            manifest = None
            if "manifest.json" in names:
                raw = zf.read("manifest.json")
                if not _validate_backup_manifest(raw, names):
                    raise ValueError("invalid_manifest")
                manifest = json.loads(raw.decode("utf-8"))
            year_end_files = sorted(
                name
                for name in names
                if name.startswith("jahresabschluss/") and not name.endswith("/")
            )
            return {
                "kind": "system_zip",
                "has_manifest": bool(manifest),
                "manifest_created_at": (manifest or {}).get("created_at"),
                "db_path": ((manifest or {}).get("files") or {}).get("db", {}).get("path", "kasse.db"),
                "year_end_files": year_end_files,
            }
    except zipfile.BadZipFile as ex:
        raise ValueError("invalid_zip") from ex


@router.get("/backup", response_class=HTMLResponse)
def admin_backup_get(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    db_file = db_path()
    mp = read_master_password()
    master_ok = bool(mp and str(mp).strip())
    archive = _backup_archive_list()
    last_auto_backup_at = backup_service.get_last_existing_auto_backup_at()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/backup.html",
        {
            "title": "Sicherung",
            "db_exists": db_file.exists(),
            "saved": request.query_params.get("saved") == "1",
            "created": request.query_params.get("created") == "1",
            "error": request.query_params.get("err") == "invalid",
            "reset_ok": request.query_params.get("reset") == "1",
            "master_configured": master_ok,
            "reset_err": request.query_params.get("reset_err"),
            "archive": archive,
            "archive_deleted": request.query_params.get("deleted") == "1",
            "last_auto_backup_at": last_auto_backup_at,
            "export_err": request.query_params.get("export_err"),
            "import_err": request.query_params.get("import_err"),
        },
    )


@router.post("/backup/export")
def admin_backup_export(request: Request, master_password: str = Form("")) -> Response:
    if (r := _redirect_login(request)):
        return r
    if read_master_password() is None:
        return RedirectResponse("/admin/backup?export_err=nomaster", status_code=303)
    if not admin_auth.is_master_password(master_password):
        app_logging.log_event(ADMIN_LOG, 30, "backup_export_rejected", request, reason="master")
        return RedirectResponse("/admin/backup?export_err=master", status_code=303)
    if not db_path().exists():
        raise HTTPException(status_code=404, detail="Datenbank nicht gefunden")
    backup_service.create_system_backup_archive()
    app_logging.log_event(ADMIN_LOG, 20, "backup_export_created", request)
    return RedirectResponse("/admin/backup?created=1", status_code=303)


@router.get("/backup/archive/{filename}")
def admin_backup_archive_download(request: Request, filename: str) -> Response:
    if (r := _redirect_login(request)):
        return r
    safe = Path(filename).name
    if not safe.endswith(".zip"):
        raise HTTPException(status_code=404)
    path = _backup_archive_dir() / safe
    if not path.exists():
        raise HTTPException(status_code=404)
    return FileResponse(path=path, media_type="application/zip", filename=safe)


@router.post("/backup/archive/{filename}/delete")
def admin_backup_archive_delete(request: Request, filename: str) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    safe = Path(filename).name
    if not safe.endswith(".zip"):
        raise HTTPException(status_code=404)
    path = _backup_archive_dir() / safe
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass
    return RedirectResponse("/admin/backup?deleted=1", status_code=303)


@router.post("/backup/preview")
def admin_backup_preview(request: Request, backup_file: UploadFile = File(...)) -> Response:
    if (r := _redirect_login(request)):
        return r
    try:
        payload = _parse_preview_payload(backup_file.file.read())
    except ValueError:
        return Response(content='{"ok":false,"error":"invalid"}', media_type="application/json", status_code=400)
    body = json.dumps({"ok": True, "preview": payload}, ensure_ascii=True)
    return Response(content=body, media_type="application/json")


@router.post("/backup/import")
def admin_backup_import(
    request: Request,
    master_password: str = Form(""),
    backup_file: UploadFile = File(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    if read_master_password() is None:
        return RedirectResponse("/admin/backup?import_err=nomaster", status_code=303)
    if not admin_auth.is_master_password(master_password):
        app_logging.log_event(ADMIN_LOG, 30, "backup_import_rejected", request, reason="master")
        return RedirectResponse("/admin/backup?import_err=master", status_code=303)
    data = backup_file.file.read()
    if not data:
        return RedirectResponse("/admin/backup?err=invalid", status_code=303)

    db_file = db_path()
    exports_dir = year_end_exports_dir()
    data_root = data_dir()
    data_root.mkdir(parents=True, exist_ok=True)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = db_file.with_name(f"{db_file.name}.importing")
    old_file = db_file.with_name(f"{db_file.name}.before-import")
    backup_exports_dir = data_root / "jahresabschluss.before-import"

    db_bytes = data
    imported_exports: list[tuple[str, bytes]] = []
    imported_group_logos: list[tuple[str, bytes]] = []
    if data.startswith(b"SQLite format 3\x00"):
        # Legacy fallback: allow importing plain .db backups.
        db_bytes = data
    else:
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                names = set(zf.namelist())
                if "kasse.db" not in names:
                    app_logging.log_event(ADMIN_LOG, 30, "backup_import_invalid", request, reason="missing_db")
                    return RedirectResponse("/admin/backup?err=invalid", status_code=303)
                if "manifest.json" in names:
                    if not _validate_backup_manifest(zf.read("manifest.json"), names):
                        app_logging.log_event(ADMIN_LOG, 30, "backup_import_invalid", request, reason="manifest")
                        return RedirectResponse("/admin/backup?err=invalid", status_code=303)
                db_bytes = zf.read("kasse.db")
                for name in sorted(names):
                    if not name.startswith("jahresabschluss/") or name.endswith("/"):
                        continue
                    rel = name[len("jahresabschluss/") :].strip()
                    rel = Path(rel).name
                    if not rel:
                        continue
                    imported_exports.append((rel, zf.read(name)))
                for name in sorted(names):
                    if not name.startswith("group_logos/") or name.endswith("/"):
                        continue
                    safe = group_logo_util.safe_group_logo_arcname(name)
                    if not safe:
                        continue
                    base = Path(safe).name
                    imported_group_logos.append((base, zf.read(name)))
        except zipfile.BadZipFile:
            return RedirectResponse("/admin/backup?err=invalid", status_code=303)

    try:
        tmp_file.write_bytes(db_bytes)
        if not _is_valid_sqlite_file(tmp_file):
            _safe_unlink(tmp_file)
            app_logging.log_event(ADMIN_LOG, 30, "backup_import_invalid", request, reason="sqlite")
            return RedirectResponse("/admin/backup?err=invalid", status_code=303)
        if backup_exports_dir.exists():
            for p in backup_exports_dir.glob("*"):
                if p.is_file():
                    _safe_unlink(p)
            backup_exports_dir.rmdir()
        backup_exports_dir.mkdir(parents=True, exist_ok=True)
        if exports_dir.exists():
            for p in exports_dir.glob("*"):
                if p.is_file():
                    (backup_exports_dir / p.name).write_bytes(p.read_bytes())
        used_inplace_copy = False
        if old_file.exists():
            _safe_unlink(old_file)
        if db_file.exists():
            try:
                _replace_with_retry(db_file, old_file)
                _replace_with_retry(tmp_file, db_file)
            except PermissionError:
                used_inplace_copy = True
                if old_file.exists():
                    _safe_unlink(old_file)
                _sqlite_copy_into(tmp_file, db_file)
        else:
            _replace_with_retry(tmp_file, db_file)
        for p in exports_dir.glob("*"):
            if p.is_file():
                p.unlink(missing_ok=True)
        for fname, fbytes in imported_exports:
            (exports_dir / fname).write_bytes(fbytes)
        group_logo_util.unlink_all_logo_files()
        for fname, fbytes in imported_group_logos:
            (group_logo_util.group_logos_dir() / fname).write_bytes(fbytes)
        try:
            init_db()
        except Exception:
            if db_file.exists():
                _safe_unlink(db_file)
            if old_file.exists() and not used_inplace_copy:
                _replace_with_retry(old_file, db_file)
            for p in exports_dir.glob("*"):
                if p.is_file():
                    _safe_unlink(p)
            if backup_exports_dir.exists():
                for p in backup_exports_dir.glob("*"):
                    if p.is_file():
                        (exports_dir / p.name).write_bytes(p.read_bytes())
            raise
    finally:
        if tmp_file.exists():
            _safe_unlink(tmp_file)
        if backup_exports_dir.exists():
            for p in backup_exports_dir.glob("*"):
                if p.is_file():
                    _safe_unlink(p)
            backup_exports_dir.rmdir()
    app_logging.log_event(ADMIN_LOG, 20, "backup_import_completed", request)
    return RedirectResponse("/admin/backup?saved=1", status_code=303)


@router.post("/backup/reset-transactional")
def admin_backup_reset_transactional(
    request: Request,
    master_password: str = Form(""),
    confirm_reset: str | None = Form(None),
) -> RedirectResponse:
    """Alle Buchungen und Abrechnungen löschen; Nutzer, Gruppen, Artikel bleiben."""
    if (r := _redirect_login(request)):
        return r
    if read_master_password() is None:
        return RedirectResponse("/admin/backup?reset_err=nomaster", status_code=303)
    if not admin_auth.is_master_password(master_password):
        app_logging.log_event(ADMIN_LOG, 30, "transaction_reset_rejected", request, reason="master")
        return RedirectResponse("/admin/backup?reset_err=master", status_code=303)
    if confirm_reset not in ("1", "on", "yes", "true"):
        app_logging.log_event(ADMIN_LOG, 30, "transaction_reset_rejected", request, reason="confirm")
        return RedirectResponse("/admin/backup?reset_err=noconfirm", status_code=303)
    with db.get_connection() as conn:
        ledger_service.purge_ledger_and_settlements(conn)
    app_logging.log_event(ADMIN_LOG, 30, "transaction_reset_completed", request)
    return RedirectResponse("/admin/backup?reset=1", status_code=303)


@router.get("/news", response_class=HTMLResponse)
def admin_news_form(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    settings = kiosk_notice.get_settings()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/news.html",
        {
            "title": "Kiosk-Nachricht",
            "notice_settings": settings,
            "notice_alignments": kiosk_notice.ALIGNMENTS,
            "notice_sizes": kiosk_notice.SIZES,
            "notice_icons": kiosk_notice.ICONS,
            "notice_icon_labels": kiosk_notice.ICON_LABELS,
            "notice_icon_files": kiosk_notice.ICON_FILES,
            "saved": request.query_params.get("saved") == "1",
        },
    )


@router.post("/news")
def admin_news_save(
    request: Request,
    message: str = Form(""),
    alignment: str = Form(kiosk_notice.DEFAULT_ALIGNMENT),
    size: str = Form(kiosk_notice.DEFAULT_SIZE),
    icon: str = Form(kiosk_notice.DEFAULT_ICON),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    kiosk_notice.set_custom_message(
        message,
        alignment=alignment,
        size=size,
        icon=icon,
    )
    app_logging.log_event(
        ADMIN_LOG,
        20,
        "kiosk_notice_saved",
        request,
        has_message=bool(message.strip()),
        alignment=alignment,
        size=size,
        icon=icon,
    )
    return RedirectResponse("/admin/news?saved=1", status_code=303)


def _eur_field_from_cents(cents: int) -> str:
    return f"{int(cents) / 100:.2f}"


@router.get("/system-settings", response_class=HTMLResponse)
def admin_system_settings_get(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        timeouts = system_settings.get_timeout_settings(conn)
        shop_branding = branding.get_branding(conn)
    err = (request.query_params.get("err") or "").strip()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/system_settings.html",
        {
            "title": "Systemeinstellungen",
            "timeouts": timeouts,
            "branding": shop_branding,
            "saved": request.query_params.get("saved") == "1",
            "error": err if err in ("invalid", "logo_invalid") else "",
        },
    )


@router.post("/system-settings")
async def admin_system_settings_post(
    request: Request,
    admin_logout_seconds: str = Form(...),
    kiosk_preisliste_seconds: str = Form(...),
    kiosk_home_seconds: str = Form(...),
    shop_display_name: str = Form(default="Shopkasse"),
    shop_powered_by: str = Form(default=""),
    kiosk_preisliste_enabled: str | None = Form(default=None),
    kiosk_group_logo_zoom_enabled: str | None = Form(default=None),
    kiosk_skip_group_selection: str | None = Form(default=None),
    kiosk_group_logo_animation_speed: str = Form(default="normal"),
    remove_logo: str = Form(default="0"),
    logo_png: Optional[UploadFile] = File(default=None),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    try:
        admin_seconds = int((admin_logout_seconds or "").strip())
        preisliste_seconds = int((kiosk_preisliste_seconds or "").strip())
        home_seconds = int((kiosk_home_seconds or "").strip())
    except ValueError:
        return RedirectResponse("/admin/system-settings?err=invalid", status_code=303)

    # Re-read branding fields from multipart form. Some Android WebView / older
    # python-multipart stacks skip Form() defaults that contain non-ASCII and can
    # drop the posted value; reading the parsed form is reliable.
    form = await request.form()

    def _form_text(key: str, fallback: str = "") -> str:
        raw = form.get(key)
        if raw is None:
            return fallback
        if hasattr(raw, "filename"):
            return fallback
        return str(raw)

    shop_display_name = _form_text("shop_display_name", shop_display_name)
    shop_powered_by = _form_text("shop_powered_by", shop_powered_by)

    raw_logo: bytes | None = None
    if logo_png is not None and (logo_png.filename or "").strip():
        raw = await logo_png.read()
        if raw:
            raw_logo = raw
    if raw_logo is not None:
        try:
            group_logo_util.validate_png_bytes(raw_logo)
        except ValueError:
            app_logging.log_event(ADMIN_LOG, 30, "branding_logo_invalid", request)
            return RedirectResponse("/admin/system-settings?err=logo_invalid", status_code=303)

    skip_group = kiosk_skip_group_selection in ("1", "on", "yes", "true")
    preisliste_on = kiosk_preisliste_enabled in ("1", "on", "yes", "true")
    logo_zoom_on = kiosk_group_logo_zoom_enabled in ("1", "on", "yes", "true")

    with db.get_connection() as conn:
        system_settings.save_timeout_settings(
            conn,
            admin_logout_seconds=admin_seconds,
            kiosk_preisliste_seconds=preisliste_seconds,
            kiosk_home_seconds=home_seconds,
            kiosk_preisliste_enabled=preisliste_on,
            kiosk_group_logo_zoom_enabled=logo_zoom_on,
            kiosk_group_logo_animation_speed=kiosk_group_logo_animation_speed,
            kiosk_skip_group_selection=skip_group,
        )
        display_name = branding.save_display_name(conn, shop_display_name)
        powered_by = branding.save_powered_by(conn, shop_powered_by)
        if raw_logo is not None:
            branding.save_logo_png(raw_logo)
            app_logging.log_event(ADMIN_LOG, 20, "branding_logo_saved", request)
        elif str(remove_logo).strip() == "1":
            branding.delete_custom_logo()
            app_logging.log_event(ADMIN_LOG, 20, "branding_logo_removed", request)

    app_logging.log_event(
        ADMIN_LOG,
        20,
        "system_settings_saved",
        request,
        admin_logout_seconds=admin_seconds,
        kiosk_preisliste_seconds=preisliste_seconds,
        kiosk_home_seconds=home_seconds,
        kiosk_preisliste_enabled=preisliste_on,
        kiosk_group_logo_zoom_enabled=logo_zoom_on,
        kiosk_group_logo_animation_speed=kiosk_group_logo_animation_speed,
        kiosk_skip_group_selection=skip_group,
        shop_display_name=display_name,
        shop_powered_by=powered_by,
    )
    return RedirectResponse("/admin/system-settings?saved=1", status_code=303)


@router.get("/debt-thresholds", response_class=HTMLResponse)
def admin_debt_thresholds_get(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        t1, t2, t3 = debt_thresholds.get_thresholds(conn)
        d1, d2, d3 = debt_thresholds.get_age_thresholds(conn)
        m1, m2, m3 = debt_thresholds.get_threshold_messages(conn)
        v1, v2, v3 = debt_thresholds.get_warn_volumes_percent(conn)
        repeat_2, repeat_3 = debt_thresholds.get_warn_repeat_on_purchase(conn)
    err = (request.query_params.get("err") or "").strip()
    return TEMPLATES.TemplateResponse(
        request,
        "admin/debt_thresholds.html",
        {
            "title": "Ausstands-Warnstufen",
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "t1_eur": _eur_field_from_cents(t1),
            "t2_eur": _eur_field_from_cents(t2),
            "t3_eur": _eur_field_from_cents(t3),
            "d1_days": d1,
            "d2_days": d2,
            "d3_days": d3,
            "m1": m1,
            "m2": m2,
            "m3": m3,
            "v1": v1,
            "v2": v2,
            "v3": v3,
            "repeat_warn_2": repeat_2,
            "repeat_warn_3": repeat_3,
            "sounds": kiosk_sounds.get_sounds_admin_state(),
            "saved": request.query_params.get("saved") == "1",
            "error": err if err in ("invalid", "sound_invalid") else "",
        },
    )


@router.post("/debt-thresholds")
def admin_debt_thresholds_post(
    request: Request,
    threshold_a_eur: str = Form(...),
    threshold_b_eur: str = Form(...),
    threshold_c_eur: str = Form(...),
    age_threshold_a_days: str = Form(...),
    age_threshold_b_days: str = Form(...),
    age_threshold_c_days: str = Form(...),
    message_1: str = Form(""),
    message_2: str = Form(""),
    message_3: str = Form(""),
    volume_1_percent: str = Form(""),
    volume_2_percent: str = Form(""),
    volume_3_percent: str = Form(""),
    repeat_warn_2: str | None = Form(default=None),
    repeat_warn_3: str | None = Form(default=None),
    remove_warn1: str = Form(default="0"),
    remove_warn2: str = Form(default="0"),
    remove_warn3: str = Form(default="0"),
    remove_click: str = Form(default="0"),
    warn_sound_1: Optional[UploadFile] = File(default=None),
    warn_sound_2: Optional[UploadFile] = File(default=None),
    warn_sound_3: Optional[UploadFile] = File(default=None),
    click_sound: Optional[UploadFile] = File(default=None),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    try:
        ca = _parse_price_eur_to_cents(threshold_a_eur)
        cb = _parse_price_eur_to_cents(threshold_b_eur)
        cc = _parse_price_eur_to_cents(threshold_c_eur)
        da = int((age_threshold_a_days or "").strip())
        dbb = int((age_threshold_b_days or "").strip())
        dc = int((age_threshold_c_days or "").strip())
    except ValueError:
        return RedirectResponse("/admin/debt-thresholds?err=invalid", status_code=303)

    uploads: list[tuple[str, bytes]] = []
    for key, upload in (
        ("warn1", warn_sound_1),
        ("warn2", warn_sound_2),
        ("warn3", warn_sound_3),
        ("click", click_sound),
    ):
        if upload is not None and (upload.filename or "").strip():
            raw = upload.file.read()
            if raw:
                try:
                    kiosk_sounds.validate_mp3_bytes(raw)
                except ValueError:
                    app_logging.log_event(
                        ADMIN_LOG, 30, "kiosk_sound_invalid", request, sound_key=key
                    )
                    return RedirectResponse(
                        "/admin/debt-thresholds?err=sound_invalid", status_code=303
                    )
                uploads.append((key, raw))

    with db.get_connection() as conn:
        current_v1, current_v2, current_v3 = debt_thresholds.get_warn_volumes_percent(conn)
        try:
            v1 = _parse_optional_percent(volume_1_percent, current_v1)
            v2 = _parse_optional_percent(volume_2_percent, current_v2)
            v3 = _parse_optional_percent(volume_3_percent, current_v3)
        except ValueError:
            return RedirectResponse("/admin/debt-thresholds?err=invalid", status_code=303)
        debt_thresholds.save_thresholds_cents(conn, ca, cb, cc)
        debt_thresholds.save_age_thresholds_days(conn, da, dbb, dc)
        current_m1, current_m2, current_m3 = debt_thresholds.get_threshold_messages(conn)
        debt_thresholds.save_threshold_messages(
            conn,
            message_1.strip() or current_m1,
            message_2.strip() or current_m2,
            message_3.strip() or current_m3,
        )
        debt_thresholds.save_warn_volumes_percent(conn, v1, v2, v3)
        debt_thresholds.save_warn_repeat_on_purchase(
            conn,
            (repeat_warn_2 or "").strip() in ("1", "on", "yes", "true"),
            (repeat_warn_3 or "").strip() in ("1", "on", "yes", "true"),
        )

    for key, raw in uploads:
        kiosk_sounds.save_sound_mp3(key, raw)
        app_logging.log_event(ADMIN_LOG, 20, "kiosk_sound_saved", request, sound_key=key)

    for key, remove_flag in (
        ("warn1", remove_warn1),
        ("warn2", remove_warn2),
        ("warn3", remove_warn3),
        ("click", remove_click),
    ):
        if remove_flag.strip() == "1" and not any(k == key for k, _ in uploads):
            kiosk_sounds.delete_custom_sound(key)
            app_logging.log_event(ADMIN_LOG, 20, "kiosk_sound_removed", request, sound_key=key)

    return RedirectResponse("/admin/debt-thresholds?saved=1", status_code=303)


@router.get("/groups", response_class=HTMLResponse)
def admin_groups(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
    return TEMPLATES.TemplateResponse(
        request,
        "admin/groups.html",
        {"title": "Nutzergruppen", "groups": groups},
    )


@router.post("/groups")
def admin_groups_create(request: Request, name: str = Form(...)) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse("/admin/groups", status_code=303)
    with db.get_connection() as conn:
        so = sort_order_util.next_sort_order(conn, "user_groups")
        conn.execute(
            "INSERT INTO user_groups (name, sort_order) VALUES (?, ?)",
            (name, so),
        )
    return RedirectResponse("/admin/groups", status_code=303)


@router.post("/groups/{group_id}/sort")
def admin_groups_sort(
    request: Request,
    group_id: int,
    direction: str = Form(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    if direction not in ("up", "down"):
        return RedirectResponse("/admin/groups", status_code=303)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM user_groups WHERE id = ?", (group_id,))
        if not row:
            raise HTTPException(status_code=404)
        sort_order_util.swap_sort_order(conn, "user_groups", group_id, direction)  # type: ignore[arg-type]
    return RedirectResponse("/admin/groups", status_code=303)


@router.get("/groups/{group_id}/edit", response_class=HTMLResponse)
def admin_groups_edit_form(request: Request, group_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        group = db.fetch_one(
            conn,
            """
            SELECT id, name, has_logo, tile_show_name, tile_logo_size
            FROM user_groups
            WHERE id = ?
            """,
            (group_id,),
        )
        if not group:
            raise HTTPException(status_code=404)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/groups_edit.html",
        {
            "title": "Gruppe bearbeiten",
            "group": group,
            "tile_logo_sizes": GROUP_TILE_LOGO_SIZES,
        },
    )


@router.post("/groups/{group_id}/edit")
def admin_groups_edit_save(
    request: Request,
    group_id: int,
    name: str = Form(...),
    remove_logo: str = Form("0"),
    tile_logo_only: str | None = Form(default=None),
    tile_logo_size: str = Form("normal"),
    logo_png: Optional[UploadFile] = File(default=None),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse(f"/admin/groups/{group_id}/edit", status_code=303)

    raw_logo: bytes | None = None
    if logo_png is not None and (logo_png.filename or "").strip():
        raw = logo_png.file.read()
        if raw:
            raw_logo = raw

    if raw_logo is not None:
        try:
            group_logo_util.validate_png_bytes(raw_logo)
        except ValueError:
            app_logging.log_event(ADMIN_LOG, 30, "group_logo_invalid", request, group_id=group_id)
            return RedirectResponse(
                f"/admin/groups/{group_id}/edit?err=logo_invalid", status_code=303
            )

    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM user_groups WHERE id = ?", (group_id,))
        if not row:
            raise HTTPException(status_code=404)
        conn.execute(
            """
            UPDATE user_groups
            SET name = ?, tile_show_name = ?, tile_logo_size = ?
            WHERE id = ?
            """,
            (
                name,
                0 if tile_logo_only in ("1", "on", "yes", "true") else 1,
                _normalize_group_tile_logo_size(tile_logo_size),
                group_id,
            ),
        )
        if raw_logo is not None:
            group_logo_util.save_logo_png(group_id, raw_logo)
            conn.execute(
                "UPDATE user_groups SET has_logo = 1 WHERE id = ?", (group_id,)
            )
            app_logging.log_event(ADMIN_LOG, 20, "group_logo_saved", request, group_id=group_id)
        elif remove_logo.strip() == "1":
            group_logo_util.delete_logo_file(group_id)
            conn.execute(
                "UPDATE user_groups SET has_logo = 0 WHERE id = ?", (group_id,)
            )
            app_logging.log_event(ADMIN_LOG, 20, "group_logo_removed", request, group_id=group_id)
    return RedirectResponse("/admin/groups", status_code=303)


@router.post("/groups/{group_id}/delete")
def admin_groups_delete(request: Request, group_id: int) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        group_logo_util.delete_logo_file(group_id)
        conn.execute("DELETE FROM user_groups WHERE id = ?", (group_id,))
    return RedirectResponse("/admin/groups", status_code=303)


@router.get("/users", response_class=HTMLResponse)
def admin_users(request: Request, group_id: str | None = Query(default=None)) -> Response:
    if (r := _redirect_login(request)):
        return r
    selected_group_id: int | None = None
    try:
        if group_id is not None and str(group_id).strip() != "":
            gid = int(str(group_id).strip())
            if gid > 0:
                selected_group_id = gid
    except ValueError:
        selected_group_id = None
    with db.get_connection() as conn:
        users = ledger_service.users_admin_overview(conn)
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
        if selected_group_id is not None:
            users = [u for u in users if int(u["group_id"]) == selected_group_id]
        overview_totals = {
            "open_balance_cents": sum(int(u["open_balance_cents"]) for u in users),
            "open_entries_count": sum(int(u["open_entries_count"]) for u in users),
            "settled_total_cents": sum(int(u["settled_total_cents"]) for u in users),
            "settlements_count": sum(int(u["settlements_count"]) for u in users),
        }
    return TEMPLATES.TemplateResponse(
        request,
        "admin/users.html",
        {
            "title": "Nutzer",
            "users": users,
            "groups": groups,
            "overview_totals": overview_totals,
            "selected_group_id": selected_group_id,
        },
    )


@router.get("/users/over-limit", response_class=HTMLResponse)
def admin_users_over_limit(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        _t1, _t2, t3 = debt_thresholds.get_thresholds(conn)
        _d1, _d2, d3 = debt_thresholds.get_age_thresholds(conn)
        rows = ledger_service.users_over_warnstufe_3_details(conn)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/users_over_limit.html",
        {
            "title": "Nutzer über Warnstufe 3",
            "threshold_3_cents": t3,
            "threshold_3_days": d3,
            "rows": rows,
        },
    )


@router.post("/users")
def admin_users_create(
    request: Request,
    name: str = Form(...),
    group_id: int = Form(...),
    opening_balance_eur: str = Form(""),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse("/admin/users", status_code=303)
    opening_balance_cents = 0
    opening_balance_raw = (opening_balance_eur or "").strip()
    if opening_balance_raw:
        try:
            opening_balance_cents = _parse_signed_eur_to_cents(opening_balance_raw)
        except ValueError:
            return RedirectResponse("/admin/users?err=invalid_opening_balance", status_code=303)
        if opening_balance_cents >= 0:
            return RedirectResponse("/admin/users?err=opening_balance_not_negative", status_code=303)
    with db.get_connection() as conn:
        so = sort_order_util.next_user_sort_order_in_group(conn, group_id)
        cur = conn.execute(
            "INSERT INTO users (group_id, name, sort_order) VALUES (?, ?, ?)",
            (group_id, name, so),
        )
        user_id = int(cur.lastrowid)
        if opening_balance_cents != 0:
            # UI/Operator semantics: only negative input is allowed and means debt.
            # Internally, debts are positive open balances in ledger_entries.
            ledger_amount_cents = -opening_balance_cents
            conn.execute(
                """
                INSERT INTO ledger_entries (user_id, product_id, description, amount_cents, created_at)
                VALUES (?, NULL, ?, ?, ?)
                """,
                (
                    user_id,
                    "Startsaldo-Übertrag Altsystem",
                    ledger_amount_cents,
                    ledger_service.utc_now_iso(),
                ),
            )
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/users/{user_id}/edit", response_class=HTMLResponse)
def admin_users_edit_form(request: Request, user_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        user = db.fetch_one(
            conn,
            "SELECT id, name, group_id FROM users WHERE id = ?",
            (user_id,),
        )
        if not user:
            raise HTTPException(status_code=404)
        open_balance_cents = ledger_service.user_balance_cents(conn, user_id)
        settled_total_cents = ledger_service.total_previously_settled_cents(conn, user_id)
        settlements_count = ledger_service.settlement_count_for_user(conn, user_id)
        row_entries = db.fetch_one(
            conn,
            "SELECT COUNT(*) AS c FROM ledger_entries WHERE user_id = ?",
            (user_id,),
        )
        entries_count = int(row_entries["c"]) if row_entries else 0
        last_s = ledger_service.last_settlement(conn, user_id)
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
    return TEMPLATES.TemplateResponse(
        request,
        "admin/users_edit.html",
        {
            "title": "Nutzer bearbeiten",
            "user": user,
            "groups": groups,
            "balance_display_cents": -open_balance_cents,
            "stats": {
                "open_balance_cents": open_balance_cents,
                "settled_total_cents": settled_total_cents,
                "settlements_count": settlements_count,
                "entries_count": entries_count,
                "last_settlement": last_s,
            },
        },
    )


@router.post("/users/{user_id}/edit")
def admin_users_edit_save(
    request: Request,
    user_id: int,
    name: str = Form(...),
    group_id: int = Form(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse(f"/admin/users/{user_id}/edit", status_code=303)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM users WHERE id = ?", (user_id,))
        if not row:
            raise HTTPException(status_code=404)
        conn.execute(
            "UPDATE users SET name = ?, group_id = ? WHERE id = ?",
            (name, group_id, user_id),
        )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/sort")
def admin_users_sort(
    request: Request,
    user_id: int,
    direction: str = Form(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    if direction not in ("up", "down"):
        return RedirectResponse("/admin/users", status_code=303)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM users WHERE id = ?", (user_id,))
        if not row:
            raise HTTPException(status_code=404)
        sort_order_util.swap_user_sort_in_group(conn, user_id, direction)  # type: ignore[arg-type]
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/delete")
def admin_users_delete(request: Request, user_id: int) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/products", response_class=HTMLResponse)
def admin_products(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        products = db.fetch_all(
            conn,
            """
            SELECT id, name, price_cents, active, show_in_pricelist
            FROM products
            ORDER BY sort_order, name COLLATE NOCASE
            """,
        )
    return TEMPLATES.TemplateResponse(
        request,
        "admin/products.html",
        {"title": "Artikel", "products": products},
    )


@router.post("/products")
def admin_products_create(
    request: Request,
    name: str = Form(...),
    price_eur: str = Form(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse("/admin/products", status_code=303)
    try:
        cents = _parse_price_eur_to_cents(price_eur)
    except ValueError:
        return RedirectResponse("/admin/products", status_code=303)
    with db.get_connection() as conn:
        so = sort_order_util.next_sort_order(conn, "products")
        conn.execute(
            "INSERT INTO products (name, price_cents, active, show_in_pricelist, sort_order) VALUES (?, ?, 1, 1, ?)",
            (name, cents, so),
        )
    return RedirectResponse("/admin/products", status_code=303)


@router.get("/products/{product_id}/edit", response_class=HTMLResponse)
def admin_products_edit_form(request: Request, product_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        product = db.fetch_one(
            conn,
            "SELECT id, name, price_cents, active, show_in_pricelist FROM products WHERE id = ?",
            (product_id,),
        )
        if not product:
            raise HTTPException(status_code=404)
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
        hidden_rows = db.fetch_all(
            conn,
            "SELECT group_id FROM product_group_hidden WHERE product_id = ?",
            (product_id,),
        )
        hidden_group_ids = {int(r["group_id"]) for r in hidden_rows}
    return TEMPLATES.TemplateResponse(
        request,
        "admin/products_edit.html",
        {
            "title": "Artikel bearbeiten",
            "product": product,
            "price_eur": _eur_field_from_cents(int(product["price_cents"])),
            "groups": groups,
            "hidden_group_ids": hidden_group_ids,
        },
    )


@router.post("/products/{product_id}/edit")
def admin_products_edit_save(
    request: Request,
    product_id: int,
    name: str = Form(...),
    price_eur: str = Form(...),
    show_in_pricelist: str | None = Form(default=None),
    visible_group_ids: list[int] = Form(default=[]),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    name = name.strip()
    if not name:
        return RedirectResponse(f"/admin/products/{product_id}/edit", status_code=303)
    try:
        cents = _parse_price_eur_to_cents(price_eur)
    except ValueError:
        return RedirectResponse(f"/admin/products/{product_id}/edit", status_code=303)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM products WHERE id = ?", (product_id,))
        if not row:
            raise HTTPException(status_code=404)
        groups = db.fetch_all(conn, "SELECT id FROM user_groups")
        all_group_ids = {int(g["id"]) for g in groups}
        selected_visible = {int(gid) for gid in visible_group_ids}
        hidden_group_ids = sorted(all_group_ids - selected_visible)
        conn.execute(
            "UPDATE products SET name = ?, price_cents = ?, show_in_pricelist = ? WHERE id = ?",
            (name, cents, 1 if show_in_pricelist else 0, product_id),
        )
        conn.execute("DELETE FROM product_group_hidden WHERE product_id = ?", (product_id,))
        for group_id in hidden_group_ids:
            conn.execute(
                "INSERT INTO product_group_hidden (product_id, group_id) VALUES (?, ?)",
                (product_id, int(group_id)),
            )
    return RedirectResponse("/admin/products", status_code=303)


@router.post("/products/{product_id}/sort")
def admin_products_sort(
    request: Request,
    product_id: int,
    direction: str = Form(...),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    if direction not in ("up", "down"):
        return RedirectResponse("/admin/products", status_code=303)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id FROM products WHERE id = ?", (product_id,))
        if not row:
            raise HTTPException(status_code=404)
        sort_order_util.swap_sort_order(conn, "products", product_id, direction)  # type: ignore[arg-type]
    return RedirectResponse("/admin/products", status_code=303)


@router.post("/products/{product_id}/delete")
def admin_products_delete(request: Request, product_id: int) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
    return RedirectResponse("/admin/products", status_code=303)


@router.post("/products/{product_id}/toggle")
def admin_products_toggle(request: Request, product_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        row = db.fetch_one(conn, "SELECT id, active FROM products WHERE id = ?", (product_id,))
        if not row:
            raise HTTPException(status_code=404)
        conn.execute(
            "UPDATE products SET active = CASE WHEN active = 1 THEN 0 ELSE 1 END WHERE id = ?",
            (product_id,),
        )
        updated = db.fetch_one(conn, "SELECT active FROM products WHERE id = ?", (product_id,))
    accepts_json = "application/json" in (request.headers.get("accept") or "").lower()
    fetch_toggle = (request.headers.get("x-requested-with") or "").lower() == "fetch"
    if accepts_json or fetch_toggle:
        return JSONResponse(
            {
                "ok": True,
                "product_id": int(product_id),
                "active": bool(updated and int(updated["active"]) == 1),
            }
        )
    return RedirectResponse("/admin/products", status_code=303)


@router.get("/settlements", response_class=HTMLResponse)
def admin_settlements_list(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        settlements = db.fetch_all(
            conn,
            """
            SELECT
                s.id,
                s.created_at,
                s.total_cents,
                u.name AS user_name,
                g.name AS group_name,
                'settlement' AS row_type
            FROM settlements s
            JOIN users u ON u.id = s.user_id
            JOIN user_groups g ON g.id = u.group_id
            ORDER BY datetime(s.created_at) DESC
            LIMIT 100
            """,
        )
        year_end_runs = db.fetch_all(
            conn,
            """
            SELECT
                y.id,
                y.created_at,
                y.settlements_sum_cents AS total_cents,
                'Jahresabschluss' AS user_name,
                ('System · ' || y.settlements_count || ' Abrechnungen') AS group_name,
                'year_end' AS row_type
            FROM year_end_runs y
            ORDER BY datetime(y.created_at) DESC
            LIMIT 100
            """,
        )
    rows = sorted(
        [dict(r) for r in settlements] + [dict(r) for r in year_end_runs],
        key=lambda x: str(x.get("created_at") or ""),
        reverse=True,
    )[:100]
    return TEMPLATES.TemplateResponse(
        request,
        "admin/settlements.html",
        {"title": "Abrechnungen", "settlements": rows},
    )


@router.get("/settlements/year-end", response_class=HTMLResponse)
def admin_year_end_get(request: Request) -> Response:
    if (r := _redirect_login(request)):
        return r
    mp = read_master_password()
    master_ok = bool(mp and str(mp).strip())
    return TEMPLATES.TemplateResponse(
        request,
        "admin/year_end.html",
        {
            "title": "Jahresabschluss",
            "master_configured": master_ok,
            "err": request.query_params.get("err"),
        },
    )


@router.post("/settlements/year-end")
def admin_year_end_post(
    request: Request,
    master_password: str = Form(""),
    confirm_irreversible: str | None = Form(None),
) -> Response:
    if (r := _redirect_login(request)):
        return r
    if read_master_password() is None:
        return RedirectResponse("/admin/settlements/year-end?err=nomaster", status_code=303)
    if not admin_auth.is_master_password(master_password):
        return RedirectResponse("/admin/settlements/year-end?err=master", status_code=303)
    if confirm_irreversible not in ("1", "on", "yes", "true"):
        return RedirectResponse("/admin/settlements/year-end?err=noconfirm", status_code=303)

    with db.get_connection() as conn:
        snapshot = ledger_service.year_end_snapshot(conn)
    pdf_bytes = build_year_end_pdf_bytes(snapshot)
    xlsx_bytes = build_year_end_xlsx_bytes(snapshot)
    stem = _year_end_export_stem(str(snapshot["created_at_iso"]))
    out_dir = year_end_exports_dir()
    # Keep system storage bounded: remove older year-end archives before writing new ones.
    for old in out_dir.glob("*"):
        if old.is_file():
            old.unlink(missing_ok=True)
    (out_dir / f"{stem}.pdf").write_bytes(pdf_bytes)
    (out_dir / f"{stem}.xlsx").write_bytes(xlsx_bytes)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{stem}.pdf", pdf_bytes)
        zf.writestr(f"{stem}.xlsx", xlsx_bytes)
    zip_bytes = buf.getvalue()
    (out_dir / f"{stem}.zip").write_bytes(zip_bytes)

    with db.get_connection() as conn:
        # Keep only the latest year-end run in history view.
        conn.execute("DELETE FROM year_end_runs")
        conn.execute(
            """
            INSERT INTO year_end_runs (
                created_at, settlements_count, settlements_sum_cents,
                zip_filename, pdf_filename, xlsx_filename
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(snapshot["created_at_iso"]),
                int(snapshot["totals"]["settlements_count"]),
                int(snapshot["totals"]["settlements_sum_cents"]),
                f"{stem}.zip",
                f"{stem}.pdf",
                f"{stem}.xlsx",
            ),
        )
        ledger_service.purge_settled_ledger_and_settlements(conn)

    return RedirectResponse("/admin?year_end=1", status_code=303)


def _year_end_file_response(request: Request, run_id: int, ext: str) -> Response:
    if (r := _redirect_login(request)):
        return r
    col = {"zip": "zip_filename", "pdf": "pdf_filename", "xlsx": "xlsx_filename"}.get(ext)
    if not col:
        raise HTTPException(status_code=404)
    with db.get_connection() as conn:
        row = db.fetch_one(conn, f"SELECT {col} AS filename FROM year_end_runs WHERE id = ?", (run_id,))
    if not row:
        raise HTTPException(status_code=404)
    filename = str(row["filename"] or "").strip()
    if not filename:
        raise HTTPException(status_code=404)
    path = year_end_exports_dir() / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Archivdatei nicht gefunden")
    media = {
        "zip": "application/zip",
        "pdf": "application/pdf",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }[ext]
    return FileResponse(path=path, media_type=media, filename=filename)


@router.get("/settlements/year-end/{run_id}/zip")
def admin_year_end_zip(request: Request, run_id: int) -> Response:
    return _year_end_file_response(request, run_id, "zip")


@router.get("/settlements/year-end/{run_id}/pdf")
def admin_year_end_pdf(request: Request, run_id: int) -> Response:
    return _year_end_file_response(request, run_id, "pdf")


@router.get("/settlements/year-end/{run_id}/xlsx")
def admin_year_end_xlsx(request: Request, run_id: int) -> Response:
    return _year_end_file_response(request, run_id, "xlsx")


@router.get("/settlements/start", response_class=HTMLResponse)
def admin_settlement_start_get(
    request: Request,
    group_id: str = "",
    user_id: str = "",
) -> Response:
    if (r := _redirect_login(request)):
        return r
    gid = int(group_id) if group_id.strip().isdigit() else None
    uid = int(user_id) if user_id.strip().isdigit() else None
    with db.get_connection() as conn:
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
        if gid is None and groups:
            gid = int(groups[0]["id"])
        if gid is not None:
            grow = db.fetch_one(conn, "SELECT id FROM user_groups WHERE id = ?", (gid,))
            if not grow:
                raise HTTPException(status_code=404, detail="Nutzergruppe nicht gefunden")
        users = db.fetch_all(
            conn,
            """
            SELECT u.id, u.name, g.name AS group_name
            FROM users u
            JOIN user_groups g ON g.id = u.group_id
            WHERE (? IS NULL OR u.group_id = ?)
            ORDER BY u.sort_order, u.name COLLATE NOCASE
            """,
            (gid, gid),
        )
        if uid is None and users:
            uid = int(users[0]["id"])
        selected_user = None
        selected_balance_cents = 0
        selected_settled_total_cents = 0
        selected_last_settlement = None
        if uid is not None:
            selected_user = db.fetch_one(
                conn,
                """
                SELECT u.id, u.name, g.name AS group_name
                FROM users u
                JOIN user_groups g ON g.id = u.group_id
                WHERE u.id = ? AND (? IS NULL OR u.group_id = ?)
                """,
                (uid, gid, gid),
            )
            if selected_user:
                selected_balance_cents = ledger_service.user_balance_cents(conn, uid)
                selected_settled_total_cents = ledger_service.total_previously_settled_cents(conn, uid)
                selected_last_settlement = ledger_service.last_settlement(conn, uid)
            else:
                uid = None
    return TEMPLATES.TemplateResponse(
        request,
        "admin/settlement_start.html",
        {
            "title": "Abrechnung starten",
            "users": users,
            "groups": groups,
            "selected_group_id": gid,
            "selected_user_id": uid,
            "selected_user": selected_user,
            "selected_balance_cents": selected_balance_cents,
            "selected_settled_total_cents": selected_settled_total_cents,
            "selected_last_settlement": selected_last_settlement,
        },
    )


@router.post("/settlements/start")
def admin_settlement_start_post(request: Request, user_id: int = Form(...)) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    return RedirectResponse(f"/admin/settlements/confirm?user_id={user_id}", status_code=303)


@router.get("/settlements/confirm", response_class=HTMLResponse)
def admin_settlement_confirm_get(request: Request, user_id: int = Query(...)) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        user = db.fetch_one(
            conn,
            """
            SELECT u.id, u.name, g.name AS group_name
            FROM users u
            JOIN user_groups g ON g.id = u.group_id
            WHERE u.id = ?
            """,
            (user_id,),
        )
        if not user:
            raise HTTPException(status_code=404)
        open_cents = ledger_service.user_balance_cents(conn, user_id)
        previously_settled_cents = ledger_service.total_previously_settled_cents(conn, user_id)
        settlement_count = ledger_service.settlement_count_for_user(conn, user_id)
        raw_lines = ledger_service.open_ledger_for_user(conn, user_id)
        open_agg = ledger_service.aggregate_ledger_lines(raw_lines)
    if open_cents == 0 or not raw_lines:
        return RedirectResponse("/admin/settlements/start?err=no_open", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/settlement_confirm.html",
        {
            "title": "Abrechnung bestätigen",
            "user": user,
            "open_cents": open_cents,
            "previously_settled_cents": previously_settled_cents,
            "settlement_count": settlement_count,
            "open_agg": open_agg,
        },
    )


@router.post("/settlements/confirm")
def admin_settlement_confirm_post(
    request: Request,
    user_id: int = Form(...),
    note: str = Form(""),
    received_confirmed: str | None = Form(None),
) -> RedirectResponse:
    if (r := _redirect_login(request)):
        return r
    if received_confirmed not in ("1", "on", "yes", "true"):
        return RedirectResponse(
            f"/admin/settlements/confirm?user_id={user_id}&err=noconfirm",
            status_code=303,
        )
    note = note.strip() or None
    with db.get_connection() as conn:
        sid = ledger_service.create_settlement_for_user(
            conn, user_id, note, None, None, received_confirmed=1
        )
    if sid is None:
        return RedirectResponse("/admin/settlements/start?err=no_open", status_code=303)
    return RedirectResponse("/admin?settlement_done=1", status_code=303)


@router.get("/settlements/{settlement_id}/xlsx")
def admin_settlement_xlsx(request: Request, settlement_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        header = ledger_service.settlement_header(conn, settlement_id)
        if not header:
            raise HTTPException(status_code=404)
        lines = ledger_service.settlement_lines(conn, settlement_id)
        agg = ledger_service.aggregate_ledger_lines(lines)
    stem = _settlement_filename_stem(header)
    data = build_xlsx_bytes(header, agg)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _attachment_disposition(stem, ".xlsx")},
    )


@router.get("/settlements/{settlement_id}/pdf")
def admin_settlement_pdf(request: Request, settlement_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    with db.get_connection() as conn:
        header = ledger_service.settlement_header(conn, settlement_id)
        if not header:
            raise HTTPException(status_code=404)
        lines = ledger_service.settlement_lines(conn, settlement_id)
        agg = ledger_service.aggregate_ledger_lines(lines)
    stem = _settlement_filename_stem(header)
    data = build_pdf_bytes(header, agg)
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": _attachment_disposition(stem, ".pdf")},
    )


@router.get("/settlements/{settlement_id}/done", response_class=HTMLResponse)
def admin_settlement_done(request: Request, settlement_id: int) -> Response:
    if (r := _redirect_login(request)):
        return r
    return TEMPLATES.TemplateResponse(
        request,
        "admin/settlement_done.html",
        {"title": "Abrechnung erstellt", "settlement_id": settlement_id},
    )


@router.get("/statistics", response_class=HTMLResponse)
def admin_statistics(
    request: Request,
    start: str = "",
    end: str = "",
    group_id: str = "",
) -> Response:
    if (r := _redirect_login(request)):
        return r
    period_start = _parse_date_input(start) if start else None
    period_end = _parse_date_end_input(end) if end else None
    gid = int(group_id) if group_id.strip().isdigit() else None
    with db.get_connection() as conn:
        groups = db.fetch_all(
            conn,
            "SELECT id, name FROM user_groups ORDER BY sort_order, name COLLATE NOCASE",
        )
        group_row = (
            db.fetch_one(conn, "SELECT id, name FROM user_groups WHERE id = ?", (gid,))
            if gid is not None
            else None
        )
        if gid is not None and not group_row:
            raise HTTPException(status_code=404, detail="Nutzergruppe nicht gefunden")
        selected_group_name = str(group_row["name"]) if group_row else None
        totals = ledger_service.period_totals(conn, period_start, period_end, gid)
        user_rows = ledger_service.period_user_toplist(conn, period_start, period_end, gid)
        open_balance_rows = ledger_service.open_balance_toplist(conn, period_start, period_end, gid)
        product_rows = ledger_service.period_product_stats(conn, period_start, period_end, gid)
    return TEMPLATES.TemplateResponse(
        request,
        "admin/statistics.html",
        {
            "title": "Statistik",
            "start": start,
            "end": end,
            "group_id": group_id,
            "selected_group_id": gid,
            "groups": groups,
            "selected_group_name": selected_group_name,
            "totals": totals,
            "user_rows": user_rows,
            "open_balance_rows": open_balance_rows,
            "product_rows": product_rows,
        },
    )


@router.get("/statistics/pdf")
def admin_statistics_pdf(
    request: Request,
    start: str = "",
    end: str = "",
    group_id: str = "",
) -> Response:
    if (r := _redirect_login(request)):
        return r
    period_start = _parse_date_input(start) if start else None
    period_end = _parse_date_end_input(end) if end else None
    gid = int(group_id) if group_id.strip().isdigit() else None
    with db.get_connection() as conn:
        group_row = (
            db.fetch_one(conn, "SELECT id, name FROM user_groups WHERE id = ?", (gid,))
            if gid is not None
            else None
        )
        if gid is not None and not group_row:
            raise HTTPException(status_code=404, detail="Nutzergruppe nicht gefunden")
        selected_group_name = str(group_row["name"]) if group_row else None
        totals = ledger_service.period_totals(conn, period_start, period_end, gid)
        user_rows = [
            dict(r)
            for r in ledger_service.period_user_toplist(conn, period_start, period_end, gid)
        ]
        all_group_users: list[dict[str, Any]] = []
        if gid is not None:
            overview_rows = [
                dict(r)
                for r in ledger_service.users_admin_overview(conn)
                if int(r["group_id"]) == gid
            ]
            overview_by_user_id = {int(r["id"]): r for r in overview_rows}
            users_in_group = db.fetch_all(
                conn,
                """
                SELECT u.id, u.name
                FROM users u
                WHERE u.group_id = ?
                ORDER BY u.sort_order, u.name COLLATE NOCASE
                """,
                (gid,),
            )
            sql = """
                SELECT
                    le.user_id,
                    le.product_id,
                    p.sort_order AS product_sort_order,
                    p.name AS product_name,
                    le.description,
                    COUNT(*) AS quantity
                FROM ledger_entries le
                JOIN users u ON u.id = le.user_id
                LEFT JOIN products p ON p.id = le.product_id
                WHERE u.group_id = ?
            """
            params: list[Any] = [gid]
            if period_start:
                sql += " AND datetime(le.created_at) >= datetime(?)"
                params.append(period_start)
            if period_end:
                sql += " AND datetime(le.created_at) <= datetime(?)"
                params.append(period_end)
            sql += """
                GROUP BY le.user_id, le.product_id, p.sort_order, p.name, le.description
            """
            product_count_rows = db.fetch_all(conn, sql, params)
            label_order_map: dict[str, tuple[int, int, str]] = {}
            per_user_counts: dict[int, dict[str, int]] = {}
            per_user_total: dict[int, int] = {}
            for r in product_count_rows:
                uid = int(r["user_id"])
                qty = int(r["quantity"])
                label = str((r["product_name"] or "").strip() or (r["description"] or "").strip() or "Unbekannt")
                pid = r["product_id"]
                if pid is not None:
                    raw_sort = r["product_sort_order"]
                    sort_order = int(raw_sort) if raw_sort is not None else 10**9
                    order_key = (0, sort_order, label.casefold())
                else:
                    # Manuelle Buchungen ohne Produkt-ID hinter Shop-Artikeln einordnen.
                    order_key = (1, 10**9, label.casefold())
                prev_key = label_order_map.get(label)
                if prev_key is None or order_key < prev_key:
                    label_order_map[label] = order_key
                counts = per_user_counts.setdefault(uid, {})
                counts[label] = counts.get(label, 0) + qty
                per_user_total[uid] = per_user_total.get(uid, 0) + qty
            label_order = sorted(label_order_map.keys(), key=lambda x: label_order_map[x])
            for u in users_in_group:
                uid = int(u["id"])
                o = overview_by_user_id.get(uid, {})
                counts = per_user_counts.get(uid, {})
                article_items = [
                    {"label": label, "quantity": int(counts[label])}
                    for label in label_order
                    if counts.get(label, 0) > 0
                ]
                all_group_users.append(
                    {
                        "name": str(u["name"]),
                        "open_balance_cents": int(o.get("open_balance_cents", 0)),
                        "open_entries_count": int(o.get("open_entries_count", 0)),
                        "settled_total_cents": int(o.get("settled_total_cents", 0)),
                        "settlements_count": int(o.get("settlements_count", 0)),
                        "article_count_total": int(per_user_total.get(uid, 0)),
                        "article_items": article_items,
                    }
                )
        product_rows = ledger_service.period_product_stats(conn, period_start, period_end, gid)
    data = build_statistics_pdf_bytes(
        period_start,
        period_end,
        selected_group_name,
        totals,
        user_rows,
        product_rows,
        all_group_users,
    )
    stem = "Statistik_Zeitraum"
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": _attachment_disposition(stem, ".pdf")},
    )


@router.get("/statistics/xlsx")
def admin_statistics_xlsx(
    request: Request,
    start: str = "",
    end: str = "",
    group_id: str = "",
) -> Response:
    if (r := _redirect_login(request)):
        return r
    period_start = _parse_date_input(start) if start else None
    period_end = _parse_date_end_input(end) if end else None
    gid = int(group_id) if group_id.strip().isdigit() else None
    with db.get_connection() as conn:
        group_row = (
            db.fetch_one(conn, "SELECT id, name FROM user_groups WHERE id = ?", (gid,))
            if gid is not None
            else None
        )
        if gid is not None and not group_row:
            raise HTTPException(status_code=404, detail="Nutzergruppe nicht gefunden")
        selected_group_name = str(group_row["name"]) if group_row else None
        totals = ledger_service.period_totals(conn, period_start, period_end, gid)
        user_rows = [
            dict(r)
            for r in ledger_service.period_user_toplist(conn, period_start, period_end, gid)
        ]
        product_rows = ledger_service.period_product_stats(conn, period_start, period_end, gid)
    data = build_statistics_xlsx_bytes(
        period_start, period_end, selected_group_name, totals, user_rows, product_rows
    )
    stem = "Statistik_Zeitraum"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _attachment_disposition(stem, ".xlsx")},
    )
