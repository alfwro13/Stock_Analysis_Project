# GUI name: "Scheduled Dependency Update". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
import re
import subprocess
from datetime import datetime, timedelta, timezone

from config import BASE_DIR
from constants import (
    MODEL_BREAKING_PACKAGES, SCHEDULED_UPDATE_HEAVY_JOB_MIN_SEC, SCHEDULED_UPDATE_HORIZON_DAYS,
    SCHEDULED_UPDATE_INSTALL_ALLOWANCE_SEC, SCHEDULED_UPDATE_TRAINING_FALLBACK_SEC, SCHEDULED_UPDATE_TRAINING_MARGIN,
)
from db.database import get_connection
from time_engine import parse_stored_utc

logger = logging.getLogger(__name__)

JOB_ID = "scheduled_dependency_update_job"
_EARLIEST_DELAY = timedelta(minutes=10)
_STAMP = "%Y-%m-%d %H:%M:%S"


def pinned_version(lock_text: str, package: str) -> str | None:
    match = re.search(rf"(?im)^{re.escape(package)}\s*==\s*([^\s;#]+)", lock_text)
    return match.group(1) if match else None


def model_package_changes(old_lock: str, new_lock: str) -> dict[str, dict[str, str]]:
    """{package: {from_version, to_version}} for each package in MODEL_BREAKING_PACKAGES whose pin differs."""
    changes = {}
    for package in MODEL_BREAKING_PACKAGES:
        old, new = pinned_version(old_lock, package), pinned_version(new_lock, package)
        if old != new:
            changes[package] = {"from_version": old or "not installed", "to_version": new or "removed"}
    return changes


def incoming_lock() -> str | None:
    """requirements.lock as the upstream branch has it after a fetch; None when git cannot tell."""
    try:
        fetched = subprocess.run(["git", "fetch"], capture_output=True, text=True, timeout=30, cwd=str(BASE_DIR))
        if fetched.returncode != 0:
            logger.error("git fetch failed (exit %s): %s", fetched.returncode, fetched.stderr.strip())
            return None
        shown = subprocess.run(["git", "show", "@{u}:requirements.lock"], capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR))
    except (OSError, subprocess.SubprocessError) as e:
        logger.error("Could not read the upstream requirements.lock: %s", type(e).__name__)
        return None
    if shown.returncode != 0:
        logger.error("git show of the upstream requirements.lock failed (exit %s): %s", shown.returncode, shown.stderr.strip())
        return None
    return shown.stdout


def training_need_sec() -> float:
    """Seconds the update needs: install and restart plus a margin over the longer of Global Model Training's mean and its longest recent run."""
    from scheduling.scheduler_engine import get_all_job_last_runs, get_all_job_run_history
    runs = [r["duration_sec"] for r in get_all_job_run_history() if r["job_id"] == "ml_training_job" and r["status"] == "success"][:5]
    mean = get_all_job_last_runs().get("ml_training_job", {}).get("avg_duration_sec")
    training = max([mean or 0, *runs]) or SCHEDULED_UPDATE_TRAINING_FALLBACK_SEC
    return SCHEDULED_UPDATE_INSTALL_ALLOWANCE_SEC + training * SCHEDULED_UPDATE_TRAINING_MARGIN


def plan_start(now: datetime | None = None) -> datetime:
    """First quiet stretch long enough for the update; the start of the coming week's horizon end when none fits, so the update never waits forever."""
    from scheduling.scheduler_monitor import quiet_window_start
    earliest = (now or datetime.now(timezone.utc)) + _EARLIEST_DELAY
    horizon = timedelta(days=SCHEDULED_UPDATE_HORIZON_DAYS)
    start = quiet_window_start(training_need_sec(), earliest, horizon, SCHEDULED_UPDATE_HEAVY_JOB_MIN_SEC)
    if start is None:
        logger.warning("No quiet stretch for the Scheduled Dependency Update within %s days; planning it at the end of that horizon.", SCHEDULED_UPDATE_HORIZON_DAYS)
        start = earliest + horizon
    return start


def pending() -> dict | None:
    """{scheduled_for (aware UTC), changes} of the planned update, or None."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT scheduled_for, changes FROM scheduled_dependency_update WHERE id = 1").fetchone()
    finally:
        if conn:
            conn.close()
    if row is None:
        return None
    return {"scheduled_for": parse_stored_utc(row[0]), "changes": json.loads(row[1])}


def _store(scheduled_for: datetime, changes: dict) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO scheduled_dependency_update (id, scheduled_for, changes, created_at) VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET scheduled_for = excluded.scheduled_for, changes = excluded.changes",
            (scheduled_for.strftime(_STAMP), json.dumps(changes), datetime.now(timezone.utc).strftime(_STAMP)),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def clear() -> None:
    from scheduling.scheduler_engine import scheduler
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM scheduled_dependency_update")
        conn.commit()
    finally:
        if conn:
            conn.close()
    if scheduler.get_job(JOB_ID) is not None:
        scheduler.remove_job(JOB_ID)


def schedule(changes: dict, at: datetime | None = None) -> datetime:
    """Stores the planned update and (re)arms its one-off job; plans the start when *at* is None."""
    from scheduling.scheduler_engine import arm_scheduled_dependency_update
    start = at or plan_start()
    _store(start, changes)
    arm_scheduled_dependency_update(start)
    logger.info("Scheduled Dependency Update planned for %s UTC: %s", start.strftime(_STAMP), describe(changes))
    return start


def restore_on_startup() -> None:
    """Re-arms a planned update after a restart; one whose time passed while the service was down is planned afresh."""
    plan = pending()
    if plan is None:
        return
    start = plan["scheduled_for"]
    if start is None or start < datetime.now(timezone.utc):
        start = None
    schedule(plan["changes"], start)


def describe(changes: dict) -> str:
    return ", ".join(f"{package} {c['from_version']} → {c['to_version']}" for package, c in changes.items())
