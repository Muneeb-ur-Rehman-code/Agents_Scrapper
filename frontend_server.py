from __future__ import annotations
# ============================================================
#  frontend_server.py — Flask API + Dashboard
#  Updated: range_start/range_end support, .env loading
# ============================================================
import sys

# Realtor (nodriver) needs Python 3.9+. Plain `python` on this PC is often 3.8.
if sys.version_info < (3, 9):
    print("=" * 60, file=sys.stderr)
    print("FATAL: This app needs Python 3.9+ (Realtor uses nodriver).", file=sys.stderr)
    print(f"You started: {sys.executable}  ({sys.version.split()[0]})", file=sys.stderr)
    print("Fix:  run_local.bat", file=sys.stderr)
    print("  or:  py -3.12 frontend_server.py", file=sys.stderr)
    print("Do NOT use:  python frontend_server.py  (that is Python 3.8 here)", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    sys.exit(1)

import logging
import os
import threading
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
from flask import (
    Flask, abort, jsonify, render_template,
    request, send_from_directory, url_for,
    redirect, session
)

load_dotenv()

import config
from config import OUTPUT_DIR
from run_registry import (
    create_run, dashboard_stats, delete_run,
    get_agents_for_run, get_run, list_runs,
    serialize_run, update_run,
)
from db import test_connection, execute
from location_utils import is_valid_realtor_location, normalize_realtor_location
from openpyxl import load_workbook
from werkzeug.security import generate_password_hash, check_password_hash

try:
    import nodriver  # noqa: F401 — required for Realtor.com scrapes
except ImportError:
    print("=" * 60, file=sys.stderr)
    print("FATAL: nodriver is not installed for this Python.", file=sys.stderr)
    print(f"Python: {sys.executable}", file=sys.stderr)
    print("Fix:  py -3.12 -m pip install nodriver", file=sys.stderr)
    print("Then: py -3.12 frontend_server.py", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    sys.exit(1)

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "fallback_secret_key")
app.config["TEMPLATES_AUTO_RELOAD"] = True

_RUN_LOCK       = threading.Lock()
_ACTIVE_RUN_IDS: set[str] = set()


# ── Auth / Users ─────────────────────────────────────────────
def _current_user_role() -> str | None:
    return session.get("role")


def _require_logged_in() -> bool:
    return session.get("user_id") is not None


def _require_admin() -> bool:
    return _current_user_role() == "admin"


def ensure_users_table() -> None:
    """
    One-time DB bootstrap for login/user management.
    Creates `users` table if missing and (optionally) a default admin if empty.
    """
    execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            SERIAL PRIMARY KEY,
            username      TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role          TEXT NOT NULL DEFAULT 'operator',
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    row = execute("SELECT COUNT(*) AS c FROM users", fetch="one")
    count = int((row or {}).get("c") or 0)
    if count > 0:
        return

    admin_username = os.getenv("ADMIN_USERNAME", "admin")
    admin_password = os.getenv("ADMIN_PASSWORD", "admin123")

    execute(
        """
        INSERT INTO users (username, password_hash, role)
        VALUES (%s, %s, 'admin')
        """,
        (admin_username, generate_password_hash(admin_password)),
    )
    logging.warning("Created initial admin: %s / %s", admin_username, admin_password)


@app.before_request
def _auth_guard():
    # Allow static assets and login routes
    if request.path.startswith("/static/"):
        return None
    if request.path in {"/login", "/api/login", "/api/logout"}:
        return None
    if request.method == "OPTIONS":
        return None

    if _require_logged_in():
        return None

    # For API calls, return JSON 401 to avoid breaking the JS redirect logic.
    if request.path.startswith("/api/") or request.path.startswith("/download/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("login_page"))


@app.get("/login")
def login_page():
    if _require_logged_in():
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.post("/api/login")
def api_login():
    payload = request.get_json(silent=True) or request.form
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    user = execute(
        """
        SELECT id, username, password_hash, role
        FROM users
        WHERE username = %s
        """,
        (username,),
        fetch="one",
    )

    if not user:
        return jsonify({"error": "Invalid username or password."}), 401

    if not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Invalid username or password."}), 401

    session["user_id"] = int(user["id"])
    session["username"] = user["username"]
    session["role"] = user.get("role") or "operator"

    return jsonify({"ok": True, "username": session["username"], "role": session["role"]})


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
def api_me():
    if not _require_logged_in():
        return jsonify({"logged_in": False})
    user_id = session.get("user_id")
    row = execute(
        "SELECT id, username, role, created_at FROM users WHERE id = %s",
        (user_id,),
        fetch="one",
    )
    if not row:
        return jsonify({"logged_in": False})
    created = row.get("created_at")
    if created and hasattr(created, "isoformat"):
        created = created.isoformat()
    return jsonify({
        "logged_in": True,
        "id": int(row["id"]),
        "username": row["username"],
        "role": row.get("role") or "operator",
        "created_at": created,
    })


@app.post("/api/me/password")
def api_me_password():
    if not _require_logged_in():
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True) or request.form
    current_password = payload.get("current_password") or ""
    new_password = payload.get("new_password") or ""
    confirm_password = payload.get("confirm_password") or ""

    if not current_password or not new_password:
        return jsonify({"error": "Current and new password are required."}), 400
    if len(new_password) < 6:
        return jsonify({"error": "New password must be at least 6 characters."}), 400
    if new_password != confirm_password:
        return jsonify({"error": "New password and confirmation do not match."}), 400
    if current_password == new_password:
        return jsonify({"error": "New password must be different from the current one."}), 400

    user_id = session.get("user_id")
    row = execute(
        "SELECT id, password_hash FROM users WHERE id = %s",
        (user_id,),
        fetch="one",
    )
    if not row:
        return jsonify({"error": "User not found."}), 404
    if not check_password_hash(row["password_hash"], current_password):
        return jsonify({"error": "Current password is incorrect."}), 400

    execute(
        "UPDATE users SET password_hash = %s WHERE id = %s",
        (generate_password_hash(new_password), user_id),
    )
    return jsonify({"ok": True, "message": "Password updated successfully."})


@app.get("/api/users")
def api_users_list():
    if not _require_logged_in():
        return jsonify({"error": "Unauthorized"}), 401
    rows = execute(
        "SELECT id, username, role, created_at FROM users ORDER BY id DESC",
        fetch="all",
    )
    users = [dict(r) for r in (rows or [])]
    for u in users:
        if u.get("created_at") and hasattr(u["created_at"], "isoformat"):
            u["created_at"] = u["created_at"].isoformat()
    return jsonify({"users": users})


@app.post("/api/users")
def api_users_add():
    if not _require_admin():
        return jsonify({"error": "Forbidden"}), 403

    payload = request.get_json(silent=True) or request.form
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    role = (payload.get("role") or "operator").strip().lower()

    if not username or len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters."}), 400
    if not password or len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if role not in {"admin", "operator"}:
        role = "operator"

    try:
        execute(
            """
            INSERT INTO users (username, password_hash, role)
            VALUES (%s, %s, %s)
            """,
            (username, generate_password_hash(password), role),
        )
    except Exception as e:
        return jsonify({"error": f"Could not create user: {e}"}), 400

    return jsonify({"ok": True})


@app.delete("/api/users/<int:user_id>")
def api_users_delete(user_id: int):
    if not _require_admin():
        return jsonify({"error": "Forbidden"}), 403

    if session.get("user_id") == user_id:
        return jsonify({"error": "You cannot delete your own account."}), 400

    target = execute(
        "SELECT id, username, role FROM users WHERE id = %s",
        (user_id,),
        fetch="one",
    )
    if not target:
        return jsonify({"error": "User not found."}), 404

    if (target.get("role") or "").lower() == "admin":
        admins = execute(
            "SELECT COUNT(*) AS c FROM users WHERE role = 'admin'",
            fetch="one",
        )
        if int((admins or {}).get("c") or 0) <= 1:
            return jsonify({"error": "Cannot delete the last admin user."}), 400

    execute("DELETE FROM users WHERE id = %s", (user_id,))
    return jsonify({"ok": True})


# ── Logging ───────────────────────────────────────────────────
def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if root.handlers:
        return
    handler   = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    handler.setFormatter(formatter)
    root.addHandler(handler)


# ── Active run helpers ────────────────────────────────────────
def _add_active_run(run_id: str) -> None:
    with _RUN_LOCK:
        _ACTIVE_RUN_IDS.add(run_id)


def _remove_active_run(run_id: str) -> None:
    with _RUN_LOCK:
        _ACTIVE_RUN_IDS.discard(run_id)


def _get_active_runs() -> list[str]:
    with _RUN_LOCK:
        return list(_ACTIVE_RUN_IDS)


def _is_run_active(run_id: str) -> bool:
    with _RUN_LOCK:
        return run_id in _ACTIVE_RUN_IDS


def _reconcile_stale_runs() -> None:
    """
    Rows stuck as queued/running with no live worker thread (crash, PM2 restart).
    Does not touch runs that are actively executing in this process.
    """
    with _RUN_LOCK:
        live = set(_ACTIVE_RUN_IDS)

    try:
        rows = execute(
            """
            SELECT run_id, status, scraped_agents, file_name, created_at
            FROM runs
            WHERE status IN ('queued', 'running')
            """,
            fetch="all",
        ) or []
    except Exception:
        logging.exception("Stale run reconcile query failed")
        return

    now = datetime.now()
    for row in rows:
        rid = row["run_id"]
        if rid in live:
            continue

        created = row.get("created_at")
        if row.get("status") == "queued" and created is not None:
            try:
                if (now - created).total_seconds() < 45:
                    continue
            except Exception:
                pass

        scraped = int(row.get("scraped_agents") or 0)
        if scraped > 0:
            note = (
                f"Recovered after worker stopped ({scraped} agents saved). "
                "Download partial data or re-run remaining range."
            )
            update_run(
                rid,
                status="completed",
                error=note,
                completed_at=datetime.now().isoformat(),
            )
            logging.warning("Reconciled stale run %s → completed (%s agents)", rid, scraped)
        else:
            update_run(
                rid,
                status="failed",
                error=(
                    "Scrape stopped unexpectedly (server restart or browser crash). "
                    "Retry this range."
                ),
                completed_at=datetime.now().isoformat(),
            )
            logging.warning("Reconciled stale run %s → failed (0 agents)", rid)


def _finalize_job_run_status(run_id: str) -> None:
    """If the job thread exits but DB is still queued/running, set a terminal status."""
    run = get_run(run_id)
    if not run or run.get("status") not in {"queued", "running"}:
        return
    scraped = int(run.get("scraped_agents") or 0)
    if scraped > 0:
        update_run(
            run_id,
            status="completed",
            error=f"Run finished ({scraped} agents saved) but status was not updated in time.",
            completed_at=datetime.now().isoformat(),
        )
    else:
        update_run(
            run_id,
            status="failed",
            error="Job ended without saving agents. Check logs and retry.",
            completed_at=datetime.now().isoformat(),
        )
    logging.warning("Finalized run %s status in job cleanup", run_id)


def _wait_for_peer_first_agent(run_id: str) -> None:
    """
    Parallel rule: only one Zillow browser opens at first.
    Extra jobs wait until a peer has saved at least one agent, then start Chrome.
    Capped at 120 s (was 900 s) so a solo run is never held waiting for a ghost peer.
    """
    from run_control import is_cancelled
    import time as _time

    # ── Solo run: no need to wait at all ─────────────────────
    others = [rid for rid in _get_active_runs() if rid != run_id]
    zillow_peers = []
    for oid in others:
        peer = get_run(oid)
        if peer and (peer.get("site") or "") == "zillow" and \
                (peer.get("status") or "").lower() in ("queued", "running"):
            zillow_peers.append(oid)

    if not zillow_peers:
        logging.info("Zillow %s — no parallel Zillow peer; launching immediately", run_id)
        return

    # ── Parallel run: wait for first peer agent (max 120 s) ──
    deadline = _time.time() + 120
    while _time.time() < deadline:
        if is_cancelled(run_id):
            return

        peers_still_live = False
        for oid in [rid for rid in _get_active_runs() if rid != run_id]:
            peer = get_run(oid)
            if not peer or (peer.get("site") or "") != "zillow":
                continue
            st = (peer.get("status") or "").lower()
            if st in ("queued", "running"):
                peers_still_live = True
            if int(peer.get("scraped_agents") or 0) >= 1:
                logging.info(
                    "Zillow %s — peer %s has %s agent(s); starting parallel browser",
                    run_id, oid, peer.get("scraped_agents"),
                )
                return

        if not peers_still_live:
            logging.info("Zillow %s — peer(s) gone; launching now", run_id)
            return

        _time.sleep(2)

    logging.warning("Zillow %s — peer wait timed out after 120s; launching anyway", run_id)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


# ── Debug log handler ─────────────────────────────────────────
def _attach_run_log_handler(
    run_id: str, debug_mode: bool
) -> tuple[logging.FileHandler | None, int]:
    if not debug_mode:
        return None, logging.getLogger().level

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    log_name = f"run_{run_id}_debug.log"
    log_path = os.path.join(OUTPUT_DIR, log_name)

    root           = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.DEBUG)

    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s")
    )
    root.addHandler(handler)
    update_run(run_id, debug_file_name=log_name)
    logging.info("[run %s] Log file: %s", run_id, log_path)
    return handler, previous_level


def _detach_run_log_handler(
    handler: logging.FileHandler | None, previous_level: int
) -> None:
    root = logging.getLogger()
    if handler:
        try:
            handler.flush()   # Ensure last lines are written before close
        except Exception:
            pass
        root.removeHandler(handler)
        handler.close()
    root.setLevel(previous_level)


# ── Scrape job ────────────────────────────────────────────────
# ── Auto-finish watchdog (Zillow) ────────────────────────────
# Safety net for a truly HUNG run (browser frozen, no activity at all). The
# scraper sends a heartbeat (run_control.touch) on every profile attempt, page
# and captcha try, so a run that is merely slow (captchas) is never cut off.
# The real "end of list" is detected inside zillow_scraper, not here.
IDLE_FINISH_SECS = int(os.getenv("ZILLOW_IDLE_FINISH_SECS", "900"))
_idle_finished: set[str] = set()


def _find_run_file(run_id: str) -> str:
    """Newest Excel file in OUTPUT_DIR belonging to this run ('' if none)."""
    import glob
    matches = glob.glob(os.path.join(OUTPUT_DIR, f"*_run-{run_id}_*.xlsx"))
    if not matches:
        return ""
    return os.path.basename(max(matches, key=os.path.getmtime))


def _run_file_name(run: dict | None, run_id: str) -> str:
    return ((run or {}).get("file_name") or "").strip() or _find_run_file(run_id)


def _finish_idle_run(run_id: str) -> None:
    """End a hung run (partial data kept, downloadable) and stop its browser."""
    run = get_run(run_id)
    if not run or (run.get("status") or "").lower() not in {"queued", "running"}:
        return
    scraped = int(run.get("scraped_agents") or 0)
    _idle_finished.add(run_id)
    update_run(
        run_id,
        status="failed",
        file_name=_run_file_name(run, run_id) or None,
        error=(
            f"Stopped automatically: no activity for {IDLE_FINISH_SECS // 60} min "
            f"({scraped} agents saved). Download the partial data or re-run."
        ),
        completed_at=datetime.now().isoformat(),
    )
    logging.warning(
        "Run %s had no activity for %ss at %s agents — stopped",
        run_id, IDLE_FINISH_SECS, scraped,
    )
    try:
        from run_control import cancel_run as signal_cancel
        signal_cancel(run_id)  # unblocks the scraper thread by closing Chrome
    except Exception:
        logging.exception("Could not stop browser for stopped run %s", run_id)


def _start_idle_watchdog(run_id: str) -> threading.Event:
    import time
    from run_control import last_activity
    stop = threading.Event()

    def _loop() -> None:
        last_sig = None
        last_change = time.time()
        while not stop.wait(15):
            run = get_run(run_id)
            if not run or (run.get("status") or "").lower() not in {"queued", "running"}:
                return
            sig = (run.get("scraped_agents"), run.get("pages_scraped"))
            if sig != last_sig:
                last_sig, last_change = sig, time.time()
                continue
            if int(run.get("scraped_agents") or 0) <= 0:
                continue  # nothing to save yet; the scraper has its own startup timeout
            quiet_since = max(last_change, last_activity(run_id))
            if time.time() - quiet_since >= IDLE_FINISH_SECS:
                _finish_idle_run(run_id)
                return

    threading.Thread(target=_loop, name=f"idle-watchdog-{run_id}", daemon=True).start()
    return stop


def _run_scrape_job(
    run_id:      str,
    site:        str,
    location:    str,
    max_agents:  int,
    range_start: int,
    range_end:   int,
    debug_mode:  bool,
) -> None:
    from run_control import begin_run, end_run, bind_resource, is_cancelled

    logging.info("Starting run %s (%s) range %d-%d", run_id, site, range_start, range_end)
    update_run(run_id, status="running", started_at=datetime.now().isoformat())
    file_handler, old_level = _attach_run_log_handler(run_id, debug_mode)
    begin_run(run_id)

    driver = None
    watchdog_stop = None
    try:
        config.RUN_ID        = run_id
        config.WEBSITE       = site
        config.SEARCH_QUERY  = location
        config.MAX_AGENTS    = max_agents
        config.RANGE_START   = range_start
        config.RANGE_END     = range_end
        config.DEBUG_REALTOR = debug_mode

        if site == "zillow":
            from run_control import is_cancelled

            _wait_for_peer_first_agent(run_id)
            if is_cancelled(run_id):
                update_run(
                    run_id,
                    status="cancelled",
                    error="Cancelled by user",
                    completed_at=datetime.now().isoformat(),
                )
                return

            from driver_setup import start_virtual_display_for_run

            start_virtual_display_for_run(run_id)

            from driver_setup import build_driver
            driver = build_driver()
            bind_resource(run_id, driver)
            watchdog_stop = _start_idle_watchdog(run_id)
            from zillow_scraper import run_zillow
            result = run_zillow(driver, run_id=run_id)
        else:
            from realtor_scraper import run_realtor
            result = run_realtor(run_id=run_id)

        if run_id in _idle_finished:
            logging.info("Run %s was auto-completed by the idle watchdog", run_id)
            return

        if is_cancelled(run_id):
            out_name = os.path.basename((result or {}).get("output_path") or "") if isinstance(result, dict) else ""
            update_run(
                run_id,
                status         = "cancelled",
                scraped_agents = result.get("total_scraped", 0) if isinstance(result, dict) else 0,
                pages_scraped  = result.get("pages_scraped", 0) if isinstance(result, dict) else 0,
                file_name      = out_name or _run_file_name(get_run(run_id), run_id) or None,
                error          = "Cancelled by user",
                completed_at   = datetime.now().isoformat(),
            )
            logging.info("Run %s cancelled", run_id)
            return

        output_path = result.get("output_path") or ""
        output_name = os.path.basename(output_path) if output_path else ""
        scrape_error = (result.get("error") or "").strip()
        list_ended = bool(result.get("list_ended"))
        if not list_ended:
            blob = f"{scrape_error} {result.get('completion_note') or ''}".lower()
            list_ended = any(
                marker in blob
                for marker in (
                    "list ended",
                    "list ends",
                    "past the end of results",
                    "next disabled",
                )
            )
        completion_note = (
            (result.get("completion_note") or "").strip()
            or (scrape_error if list_ended else "")
            or "List ended."
        )

        # Scraper may have marked list-end completed mid-run (instant UI update)
        current = get_run(run_id)
        if current and (current.get("status") or "").lower() == "completed":
            patch = {}
            if output_name and not (current.get("file_name") or "").strip():
                patch["file_name"] = output_name
            if list_ended and not (current.get("error") or "").strip():
                patch["error"] = completion_note
            scraped = result.get("total_scraped")
            if scraped is not None:
                patch["scraped_agents"] = scraped
            pages = result.get("pages_scraped")
            if pages is not None:
                patch["pages_scraped"] = pages
            if patch:
                update_run(run_id, **patch)
            logging.info("Run %s already completed during scrape", run_id)
            return

        # Another cancel may have already marked the row
        current = get_run(run_id)
        if current and current.get("status") == "cancelled":
            logging.info("Run %s already marked cancelled", run_id)
            return

        if list_ended:
            update_run(
                run_id,
                status         = "completed",
                scraped_agents = result.get("total_scraped", 0),
                pages_scraped  = result.get("pages_scraped", 0),
                file_name      = output_name or (current or {}).get("file_name"),
                error          = completion_note,
                completed_at   = datetime.now().isoformat(),
            )
            logging.info("Run %s completed (list ended)", run_id)
        elif scrape_error:
            # Keep partial Excel when some agents were saved
            update_run(
                run_id,
                status         = "failed",
                scraped_agents = result.get("total_scraped", 0),
                pages_scraped  = result.get("pages_scraped", 0),
                file_name      = output_name or None,
                error          = scrape_error,
                completed_at   = datetime.now().isoformat(),
            )
            logging.error("Run %s incomplete/failed: %s", run_id, scrape_error)
        else:
            update_run(
                run_id,
                status         = "completed",
                scraped_agents = result.get("total_scraped", 0),
                pages_scraped  = result.get("pages_scraped", 0),
                file_name      = output_name,
                completed_at   = datetime.now().isoformat(),
            )
            logging.info("Completed run %s", run_id)

    except Exception as e:
        if run_id in _idle_finished:
            logging.info("Run %s auto-completed; ignoring browser shutdown error", run_id)
        elif is_cancelled(run_id) or (get_run(run_id) or {}).get("status") == "cancelled":
            update_run(
                run_id,
                status       = "cancelled",
                file_name    = _run_file_name(get_run(run_id), run_id) or None,
                error        = "Cancelled by user",
                completed_at = datetime.now().isoformat(),
            )
            logging.info("Run %s cancelled during scrape", run_id)
        else:
            from browser_errors import humanize_browser_error
            update_run(
                run_id,
                status       = "failed",
                error        = humanize_browser_error(e),
                completed_at = datetime.now().isoformat(),
            )
            logging.exception("Run %s failed", run_id)

    finally:
        if watchdog_stop:
            watchdog_stop.set()
        _idle_finished.discard(run_id)
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        try:
            # After an automatic Chrome restart the live browser is a different one
            from run_control import get_resource
            live = get_resource(run_id)
            if live is not None and live is not driver:
                live.quit()
        except Exception:
            pass
        try:
            from driver_setup import release_profile_for_run
            release_profile_for_run(run_id)   # warm Chrome profile is free again
        except Exception:
            pass
        _detach_run_log_handler(file_handler, old_level)
        _remove_active_run(run_id)
        end_run(run_id)

        # Clean up temporary Chrome profile directory to save space
        try:
            import shutil
            profile_dir = os.path.join(os.path.dirname(__file__), "chrome_profile", "runs", run_id)
            if os.path.exists(profile_dir):
                shutil.rmtree(profile_dir, ignore_errors=True)
                logging.info("Cleaned up temp Chrome profile for run %s", run_id)
        except Exception as cleanup_err:
            logging.warning("Failed to clean up profile dir %s: %s", run_id, cleanup_err)

        try:
            from driver_setup import stop_virtual_display_for_run
            stop_virtual_display_for_run(run_id)
        except Exception as xvfb_err:
            logging.warning("Failed to stop per-run Xvfb for %s: %s", run_id, xvfb_err)

        _finalize_job_run_status(run_id)


def _agents_from_excel(file_name: str) -> list[dict]:
    if not file_name:
        return []
    path = os.path.join(OUTPUT_DIR, os.path.basename(file_name))
    if not os.path.isfile(path):
        return []
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        if not rows:
            return []
        headers = [str(h or "").strip().lower() for h in rows[0]]
        mapping = {
            "name": "name",
            "phone": "phone",
            "email": "email",
            "address": "address",
            "website": "website",
            "profile url": "profile_url",
            "profile_url": "profile_url",
            "scrape date": "scraped_at",
            "run id": "run_id",
            "site": "site",
        }
        agents = []
        for i, row in enumerate(rows[1:], start=1):
            item = {"id": i}
            for idx, header in enumerate(headers):
                key = mapping.get(header)
                if key and idx < len(row):
                    item[key] = row[idx] if row[idx] is not None else "N/A"
            if item.get("name"):
                agents.append(item)
        return agents
    except Exception:
        logging.exception("Failed reading excel %s", file_name)
        return []


def _serialize_agent(row: dict) -> dict:
    out = dict(row)
    if "scraped_at" in out and hasattr(out["scraped_at"], "isoformat"):
        out["scraped_at"] = out["scraped_at"].isoformat()
    return out


# ── Routes ────────────────────────────────────────────────────
def _render_app():
    from ip_settings import proxy_ui_enabled
    return render_template(
        "dashboard.html",
        current_username=session.get("username"),
        current_role=session.get("role"),
        proxy_ui_enabled=proxy_ui_enabled(),
    )


@app.get("/")
@app.get("/dashboard")
@app.get("/scrape")
@app.get("/data")
@app.get("/agents")
@app.get("/userhub")
@app.get("/settings")
@app.get("/ip-settings")
@app.get("/detail/<run_id>")
def dashboard(run_id: str | None = None):
    return _render_app()


@app.get("/api/ip-settings")
def ip_settings_get():
    from ip_settings import realtor_proxy_status
    return jsonify(realtor_proxy_status())


@app.post("/api/ip-settings")
def ip_settings_save():
    from ip_settings import set_realtor_proxy, realtor_proxy_status, proxy_ui_enabled
    if not proxy_ui_enabled():
        return jsonify({
            "error": "IP Settings / proxy is only for Linux VPS. On local Windows, Realtor uses your home internet — leave proxy empty.",
            "proxy_ui_enabled": False,
            "local_mode": True,
        }), 400
    payload = request.get_json(silent=True) or {}
    proxy = payload.get("realtor_proxy")
    if proxy is None:
        proxy = payload.get("proxy") or ""
    ok, message = set_realtor_proxy(str(proxy))
    if not ok:
        return jsonify({"error": message}), 400
    status = realtor_proxy_status()
    status["ok"] = True
    status["message"] = message
    return jsonify(status)


@app.get("/api/dashboard")
def dashboard_api():
    _reconcile_stale_runs()
    stats = dashboard_stats()
    active_ids = _get_active_runs()
    return jsonify({
        **stats,
        "active_run_id":  active_ids[0] if active_ids else None,  # legacy compat
        "active_run_ids": active_ids,
    })


@app.get("/api/runs/covered-ranges")
def covered_ranges():
    """
    Return scraped/in-progress ranges for a site + location.
    - ranges: all matching runs (for overlap checks)
    - last:   most recent COMPLETED run (true "last scraped" chip)
    """
    site     = (request.args.get("site")     or "").strip().lower()
    location = (request.args.get("location") or "").strip()
    if not site or not location:
        return jsonify({"ranges": [], "last": None})

    rows = execute(
        """
        SELECT run_id, range_start, range_end, status, scraped_agents, created_at, completed_at
        FROM runs
        WHERE site = %s
          AND LOWER(location) = LOWER(%s)
          AND status IN ('queued','running','completed','cancelled')
        ORDER BY COALESCE(completed_at, created_at) DESC
        """,
        (site, location),
        fetch="all",
    )
    ranges = []
    for r in (rows or []):
        ranges.append({
            "run_id":         r["run_id"],
            "range_start":    r["range_start"],
            "range_end":      r["range_end"],
            "status":         r["status"],
            "scraped_agents": r["scraped_agents"] or 0,
            "completed_at":   r["completed_at"].isoformat() if hasattr(r.get("completed_at"), "isoformat") else r.get("completed_at"),
            "created_at":     r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else r.get("created_at"),
        })

    last_row = execute(
        """
        SELECT run_id, range_start, range_end, status, scraped_agents, created_at, completed_at
        FROM runs
        WHERE site = %s
          AND LOWER(location) = LOWER(%s)
          AND status = 'completed'
        ORDER BY COALESCE(completed_at, created_at) DESC
        LIMIT 1
        """,
        (site, location),
        fetch="one",
    )
    last = None
    if last_row:
        last = {
            "run_id":         last_row["run_id"],
            "range_start":    last_row["range_start"],
            "range_end":      last_row["range_end"],
            "status":         last_row["status"],
            "scraped_agents": last_row["scraped_agents"] or 0,
            "completed_at":   last_row["completed_at"].isoformat() if hasattr(last_row.get("completed_at"), "isoformat") else last_row.get("completed_at"),
            "created_at":     last_row["created_at"].isoformat() if hasattr(last_row.get("created_at"), "isoformat") else last_row.get("created_at"),
        }
    return jsonify({"ranges": ranges, "last": last})


@app.get("/api/runs/active")
def active_runs_detail():
    """Active parallel sessions with site/location/range for the scrape panel."""
    ids = _get_active_runs()
    runs = []
    for run_id in ids:
        run = get_run(run_id)
        if run:
            runs.append(serialize_run(run))
    return jsonify({"runs": runs, "total": len(runs)})


@app.post("/api/runs/<run_id>/cancel")
def cancel_run_api(run_id: str):
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404
    if run.get("status") not in {"queued", "running"}:
        return jsonify({"error": f"Run is already {run.get('status')}."}), 409

    from run_control import cancel_run as signal_cancel
    signal_cancel(run_id)
    update_run(
        run_id,
        status="cancelled",
        file_name=_run_file_name(run, run_id) or None,  # keep partial data downloadable
        error="Cancelled by user",
        completed_at=datetime.now().isoformat(),
    )
    _remove_active_run(run_id)
    return jsonify({"ok": True, "run_id": run_id, "status": "cancelled"})


@app.get("/api/runs")
def runs_list():
    site   = (request.args.get("site") or "").strip().lower() or None
    status = (request.args.get("status") or "").strip().lower() or None
    q      = (request.args.get("q") or "").strip() or None
    _reconcile_stale_runs()
    runs   = list_runs(site=site, status=status, q=q)
    payload = []
    for i, run in enumerate(runs, start=1):
        item = serialize_run(run) or {}
        item["serial"] = i
        if item.get("file_name") and item.get("status") in {"completed", "failed", "cancelled"}:
            item["download_url"] = url_for("download_file", filename=item["file_name"])
        payload.append(item)
    return jsonify({"runs": payload, "total": len(payload)})


@app.get("/api/runs/<run_id>/agents")
def run_agents(run_id: str):
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404

    agents = get_agents_for_run(run_id, run.get("site") or "zillow")
    if not agents and run.get("file_name"):
        agents = _agents_from_excel(run["file_name"])

    return jsonify({
        "run": serialize_run(run),
        "agents": [_serialize_agent(a) for a in agents],
        "total": len(agents),
    })


@app.post("/api/runs")
def start_run():
    payload     = request.get_json(silent=True) or request.form
    site        = (payload.get("site") or "zillow").strip().lower()
    location    = (payload.get("location") or "").strip()
    debug_mode  = _as_bool(payload.get("debug_mode"))

    # ── Range ─────────────────────────────────────────────────
    try:
        range_start = int(payload.get("range_start") or 1)
        range_end   = int(payload.get("range_end")   or 100)
    except ValueError:
        return jsonify({"error": "range_start and range_end must be numbers."}), 400

    max_agents = range_end - range_start + 1

    # ── Validation ────────────────────────────────────────────
    if site not in ("zillow", "realtor"):
        return jsonify({"error": "Supported sites: zillow, realtor"}), 400
    if not location:
        return jsonify({"error": "Location is required."}), 400
    if site == "realtor":
        if not is_valid_realtor_location(location):
            return jsonify({
                "error": (
                    "Realtor.com needs City, ST (e.g. New York, NY), City ST without comma, "
                    "full state name (Austin, Texas), or a 5-digit ZIP. "
                    f"Could not parse: “{location.strip()[:80]}”."
                ),
            }), 400
        location = normalize_realtor_location(location)
    if range_start < 1:
        return jsonify({"error": "range_start must be at least 1."}), 400
    if range_end < range_start:
        return jsonify({"error": "range_end must be greater than range_start."}), 400
    if max_agents > 1000:
        return jsonify({"error": "Max 1000 agents per run."}), 400

    # ── Concurrency guard (parallel scrapes) ──────────────────
    active_now = _get_active_runs()
    max_parallel = getattr(config, "MAX_CONCURRENT_SCRAPES", 5)
    if len(active_now) >= max_parallel:
        return jsonify({
            "error": (
                f"Already {len(active_now)} scrape(s) running. "
                f"Max parallel is {max_parallel}. Wait for one to finish, "
                "or raise MAX_CONCURRENT_SCRAPES in .env."
            ),
            "active_run_ids": active_now,
            "concurrent_runs": len(active_now),
        }), 409

    # ── Create run ────────────────────────────────────────────
    run    = create_run(
        site             = site,
        location         = location,
        requested_agents = max_agents,
        range_start      = range_start,
        range_end        = range_end,
    )
    run_id = run["run_id"]
    update_run(run_id, debug_mode=debug_mode)
    _add_active_run(run_id)

    thread = threading.Thread(
        target = _run_scrape_job,
        args   = (run_id, site, location, max_agents, range_start, range_end, debug_mode),
        daemon = True,
    )
    thread.start()

    active_ids = _get_active_runs()
    return jsonify({
        "run_id":          run_id,
        "status":          "queued",
        "status_url":      url_for("run_status", run_id=run_id),
        "debug_mode":      debug_mode,
        "range":           f"{range_start}-{range_end}",
        "active_run_ids":  active_ids,
        "concurrent_runs": len(active_ids),
    })


@app.get("/api/runs/<run_id>")
def run_status(run_id: str):
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404

    payload = serialize_run(run) or {}
    if run.get("status") in {"completed", "failed", "cancelled"}:
        fname = _run_file_name(run, run_id)
        if fname:
            payload["file_name"] = fname
            payload["download_url"] = url_for("download_file", filename=fname)

    return jsonify(payload)


@app.delete("/api/runs/<run_id>")
def remove_run(run_id: str):
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404
    if run.get("status") in {"queued", "running"}:
        return jsonify({"error": "Cannot delete a run in progress."}), 409

    delete_run(run_id, remove_files=True)
    return jsonify({"ok": True})


@app.get("/download/<path:filename>")
def download_file(filename: str):
    safe_name = os.path.basename(filename)
    if safe_name != filename:
        abort(404)
    file_path = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.isfile(file_path):
        abort(404)
    return send_from_directory(OUTPUT_DIR, safe_name, as_attachment=True)


@app.get("/api/runs/<run_id>/log")
def download_run_log(run_id: str):
    """Download the debug log file for a run."""
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404

    log_name = (run.get("debug_file_name") or "").strip()
    if not log_name:
        return jsonify({"error": "No log file for this run. Enable debug logging when starting."}), 404

    safe_name = os.path.basename(log_name)
    log_path  = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.isfile(log_path):
        return jsonify({"error": f"Log file not found on disk: {safe_name}"}), 404

    return send_from_directory(OUTPUT_DIR, safe_name, as_attachment=True,
                               download_name=safe_name)


@app.get("/api/runs/<run_id>/log/tail")
def tail_run_log(run_id: str):
    """
    Return the last N lines of the run's debug log as JSON.
    Query param: ?lines=200  (default 200, max 2000)
    Works even while the run is still executing — useful for live monitoring.
    """
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404

    log_name = (run.get("debug_file_name") or "").strip()
    if not log_name:
        return jsonify({"error": "No log file for this run."}), 404

    safe_name = os.path.basename(log_name)
    log_path  = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.isfile(log_path):
        return jsonify({"error": "Log file not found on disk.", "log_name": safe_name}), 404

    try:
        n = min(int(request.args.get("lines", 200)), 2000)
    except (ValueError, TypeError):
        n = 200

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            all_lines = fh.readlines()
        tail = all_lines[-n:] if len(all_lines) > n else all_lines
        content = "".join(tail)
    except OSError as e:
        return jsonify({"error": f"Could not read log: {e}"}), 500

    return jsonify({
        "run_id":    run_id,
        "log_name":  safe_name,
        "total_lines": len(all_lines),
        "returned":  len(tail),
        "content":   content,
        "status":    run.get("status"),
    })


@app.delete("/api/runs/<run_id>/log")
def remove_run_log(run_id: str):
    """Delete the debug log file for a specific run and clear the DB reference."""
    run = get_run(run_id)
    if not run:
        return jsonify({"error": "Run not found."}), 404
        
    log_name = (run.get("debug_file_name") or "").strip()
    if not log_name:
        return jsonify({"ok": True})
        
    safe_name = os.path.basename(log_name)
    log_path  = os.path.join(OUTPUT_DIR, safe_name)
    if os.path.isfile(log_path):
        try:
            os.remove(log_path)
        except OSError as e:
            return jsonify({"error": f"Failed to delete log file: {e}"}), 500
            
    execute("UPDATE runs SET debug_file_name = NULL WHERE run_id = %s", (run_id,))
    return jsonify({"ok": True})


@app.get("/api/agents")
def get_global_agents():
    """Paginated, searchable endpoint for all agents across all runs by site."""
    site = request.args.get("site", "zillow")
    if site not in ("zillow", "realtor"):
        return jsonify({"error": "Invalid site"}), 400
        
    table = "zillow_agents" if site == "zillow" else "realtor_agents"
    
    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(500, max(1, int(request.args.get("limit", 50))))
    except ValueError:
        return jsonify({"error": "Invalid pagination params"}), 400
        
    offset = (page - 1) * limit
    search = request.args.get("search", "").strip()
    
    query = f"SELECT * FROM {table}"
    count_query = f"SELECT COUNT(*) as total FROM {table}"
    params = []
    
    if search:
        search_term = f"%{search}%"
        cond = " WHERE name ILIKE %s OR address ILIKE %s OR email ILIKE %s OR phone ILIKE %s"
        query += cond
        count_query += cond
        params.extend([search_term] * 4)
        
    query += " ORDER BY scraped_at DESC LIMIT %s OFFSET %s"
    
    total_res = execute(count_query, params, fetch="one")
    total = total_res["total"] if total_res else 0
    
    query_params = list(params) + [limit, offset]
    rows = execute(query, query_params, fetch="all")
    
    agents = []
    if rows:
        from run_registry import _iso
        for r in rows:
            d = dict(r)
            if d.get("scraped_at"):
                d["scraped_at"] = _iso(d["scraped_at"])
            agents.append(d)
            
    return jsonify({
        "site": site,
        "total": total,
        "page": page,
        "limit": limit,
        "agents": agents
    })


@app.post("/api/agents/export")
def export_global_agents():
    """Export selected agents to Excel."""
    payload = request.json or {}
    site = payload.get("site", "zillow")
    if site not in ("zillow", "realtor"):
        return jsonify({"error": "Invalid site"}), 400
        
    table = "zillow_agents" if site == "zillow" else "realtor_agents"
    select_all = payload.get("all", False)
    ids = payload.get("ids", [])
    search = (payload.get("search") or "").strip()

    if not select_all and not ids:
        return jsonify({"error": "No agents selected"}), 400

    query = f"SELECT * FROM {table}"
    params = []

    if not select_all:
        placeholders = ",".join(["%s"] * len(ids))
        query += f" WHERE id IN ({placeholders})"
        params.extend(ids)
    elif search:
        search_term = f"%{search}%"
        query += " WHERE name ILIKE %s OR address ILIKE %s OR email ILIKE %s OR phone ILIKE %s"
        params.extend([search_term] * 4)

    query += " ORDER BY scraped_at DESC"
    rows = execute(query, params, fetch="all")
    
    if not rows:
        return jsonify({"error": "No agents found matching criteria"}), 404
        
    # Generate Excel
    from openpyxl import Workbook
    from datetime import datetime
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Agents"
    
    headers = ["id", "run_id", "name", "phone", "email", "address", "website", "profile_url", "scraped_at"]
    ws.append(headers)
    
    for r in rows:
        d = dict(r)
        # remove timezone info for excel
        scraped_at = d.get("scraped_at")
        if scraped_at and hasattr(scraped_at, "replace"):
            scraped_at = scraped_at.replace(tzinfo=None)
        
        row_data = [
            d.get("id"), d.get("run_id"), d.get("name"), d.get("phone"), 
            d.get("email"), d.get("address"), d.get("website"), 
            d.get("profile_url"), scraped_at
        ]
        ws.append(row_data)
        
    fname = f"export_{site}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    fpath = os.path.join(OUTPUT_DIR, fname)
    wb.save(fpath)
    
    return jsonify({"ok": True, "download_url": f"/download/{fname}"})


if __name__ == "__main__":
    setup_logging()
    test_connection()
    ensure_users_table()

    from driver_setup import start_virtual_display, stop_virtual_display
    import atexit
    start_virtual_display()
    atexit.register(stop_virtual_display)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    port = int(os.getenv("FLASK_PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)