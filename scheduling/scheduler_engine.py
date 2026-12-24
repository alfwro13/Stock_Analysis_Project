import logging
import contextlib as _contextlib
import copy as _copy
import functools as _functools
import threading as _threading
import time as _time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR
from config import load_config
import time_engine
from notifications.notification_engine import notify, set_job_source, clear_job_source, current_job_source, SCHEDULER_STATUS_SOURCE
import memory_helpers
from constants import JOB_HANG_DURATION_FACTOR, JOB_HANG_MIN_SECONDS, MEMORY_SAMPLE_INTERVAL_MINUTES, SCHEDULER_RUN_HISTORY_LIMIT
from db.database import get_accounts, get_connection, get_etf_predictor_configs, replaying_deferred_write, write_or_defer
from db.account_reminders import get_reminders
from db.helpers import refresh_job_average_duration
from news.news_feed_engine import run_news_feed_job

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60})


def _with_job_source(job_id, fn):
    """Tags the worker thread with its job id so log_sched_notification routes to that job's status source."""
    @_functools.wraps(fn)
    def _runner(*args, **kwargs):
        return _run_tracked_job(job_id, "scheduled", fn, *args, **kwargs)
    return _runner


_orig_add_job = scheduler.add_job


def _tracked_add_job(func, *args, **kwargs):
    job_id = kwargs.get("id")
    return _orig_add_job(_with_job_source(job_id, func) if job_id else func, *args, **kwargs)


scheduler.add_job = _tracked_add_job

_active_jobs: dict[str, str] = {}
_active_job_ids: dict[str, str] = {}
_running_job_runs: dict[str, int] = {}
_running_job_since: dict[str, float] = {}
_restore_in_progress = False
_pending_restarts = 0
_mcp_writes = 0
RESTORE_ACTIVITY_NAME = "Backup & Recovery restore"
RESTART_ACTIVITY_NAME = "Service restart"
MCP_WRITE_ACTIVITY_NAME = "MCP Server write"
_active_jobs_lock = _threading.Lock()
_job_execution_context = _threading.local()

def _mark_job_started(name: str, job_id: str | None = None) -> None:
    resolved_id = job_id or job_id_for_label(name)
    with _active_jobs_lock:
        _active_jobs[name] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        if resolved_id:
            _active_job_ids[name] = resolved_id

def _mark_job_done(name: str) -> None:
    with _active_jobs_lock:
        _active_jobs.pop(name, None)
        _active_job_ids.pop(name, None)

def get_active_jobs() -> dict[str, str]:
    with _active_jobs_lock:
        return dict(_active_jobs)

def jobs_blocking_restart() -> list[str]:
    """Names of the running jobs a restart would cut off: Active Jobs plus every tracked run, since not every runner registers in Active Jobs; the job that asks does not block itself."""
    own = current_job_source()
    with _active_jobs_lock:
        shown = set(_active_job_ids.values())
        unshown = [job_id for job_id in _running_job_runs if job_id != own and job_id not in shown]
    # Read second: a job that registers in between is then listed by at least one of the two.
    names = get_active_jobs()
    for job_id in unshown:
        names.setdefault(job_label(job_id), "")
    return list(names)

def is_job_running(job_id: str) -> bool:
    with _active_jobs_lock:
        return _running_job_runs.get(job_id, 0) > 0

def running_job_overdue(job_id: str, now: float) -> bool:
    """True when the run in progress has lasted so long that it probably hangs: over JOB_HANG_DURATION_FACTOR times the job's average, and at least JOB_HANG_MIN_SECONDS."""
    with _active_jobs_lock:
        since = _running_job_since.get(job_id)
    if since is None:
        return False
    elapsed = now - since
    if elapsed <= JOB_HANG_MIN_SECONDS:
        return False
    average = get_all_job_last_runs().get(job_id, {}).get("avg_duration_sec") or 0
    return elapsed > JOB_HANG_DURATION_FACTOR * average

def restore_in_progress() -> bool:
    with _active_jobs_lock:
        return _restore_in_progress

def claim_restart() -> bool:
    """Registers a queued restart unless a restore is running; the restore refuses to start while one is registered, under the same lock."""
    global _pending_restarts
    with _active_jobs_lock:
        if _restore_in_progress:
            return False
        _pending_restarts += 1
        return True

def release_restart() -> None:
    global _pending_restarts
    with _active_jobs_lock:
        _pending_restarts = max(0, _pending_restarts - 1)

@_contextlib.contextmanager
def mcp_write_claim():
    """Yields False (holding nothing) while a restore runs, else True, and the restore refuses to start until the MCP write ends, under the same lock."""
    global _mcp_writes
    with _active_jobs_lock:
        claimed = not _restore_in_progress
        if claimed:
            _mcp_writes += 1
    try:
        yield claimed
    finally:
        if claimed:
            with _active_jobs_lock:
                _mcp_writes -= 1

def get_active_job_average_durations() -> dict[str, float | None]:
    with _active_jobs_lock:
        names = list(_active_jobs)
        job_ids = dict(_active_job_ids)
    runs = get_all_job_last_runs() if names else {}
    return {name: runs.get(job_ids.get(name), {}).get("avg_duration_sec") for name in names}

def force_clear_active_jobs() -> None:
    with _active_jobs_lock:
        _active_jobs.clear()
        _active_job_ids.clear()

def record_run_error(detail: str) -> None:
    """Marks the tracked run on this thread as failed without a notification, for a step that has sent its own; does nothing outside a tracked run."""
    context = getattr(_job_execution_context, "current", None)
    if context is not None:
        context["error_detail"] = detail


def log_sched_notification(msg_type: str, msg_text: str):
    level = "error" if msg_type == "Error" else ("warning" if msg_type == "Warning" else "info")
    if msg_type == "Error":
        record_run_error(msg_text)
    notify(current_job_source() or SCHEDULER_STATUS_SOURCE, msg_type, msg_text, level=level)

_RUN_LOG_NEWER_ONLY = " WHERE excluded.last_run >= scheduler_run_log.last_run"


def _run_log_guard() -> str:
    return _RUN_LOG_NEWER_ONLY if replaying_deferred_write() else ""


def record_job_run(job_id: str):
    ran_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    def write():
        conn = None
        try:
            conn = get_connection()
            conn.execute(
                "INSERT INTO scheduler_run_log (job_id, last_run) VALUES (?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET last_run = excluded.last_run" + _run_log_guard(),
                (job_id, ran_at)
            )
            conn.commit()
        finally:
            if conn:
                conn.close()

    try:
        write_or_defer(f"Workflow Monitor run time of {job_id}", write)
    except Exception as e:
        logger.error("Failed to record job run for %s: %s", job_id, e)

def next_run_epoch(job_id: str) -> float | None:
    """Epoch of the job's next scheduled run; None when the job is not scheduled (disabled) or the scheduler is not running."""
    job = scheduler.get_job(job_id)
    next_run = getattr(job, "next_run_time", None) if job is not None else None
    return None if next_run is None else next_run.timestamp()


def get_all_job_last_runs() -> dict:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT job_id, last_run, last_started, last_duration_sec, avg_duration_sec, last_status FROM scheduler_run_log")
        rows = cursor.fetchall()
        return {
            row[0]: {
                "last_run": row[1],
                "last_started": row[2],
                "last_duration_sec": row[3],
                "avg_duration_sec": row[4],
                "last_status": row[5],
            }
            for row in rows
        }
    except Exception:
        return {}
    finally:
        if conn:
            conn.close()


_model_retraining_queue: list[str] = []
_model_retraining_expected: dict[str, float] = {}
# The startup scan queues every family before the shortest one is dispatched.
_model_retraining_held = False
# The market stress model is refitted by the Quantamental Analysis Engine run itself, so a queued extra run would only repeat the nightly pipeline.
_RETRAINED_BY_OWN_RUN = frozenset({"quant_analysis_job"})
_model_retraining_queued: set[str] = set()
_model_retraining_current: str | None = None
_model_retraining_lock = _threading.Lock()
_MODEL_RETRAIN_RUNNERS: dict[str, object] = {}


def _dispatch_next_model_retraining() -> None:
    global _model_retraining_current
    with _model_retraining_lock:
        if _model_retraining_current is not None or not _model_retraining_queue:
            return
        job_id = _model_retraining_queue.pop(0)
        _model_retraining_queued.discard(job_id)
        _model_retraining_current = job_id

    runner = _MODEL_RETRAIN_RUNNERS.get(job_id)
    if runner is None:
        logger.error("No retraining runner is registered for %s", job_id)
        with _model_retraining_lock:
            _model_retraining_current = None
        _dispatch_next_model_retraining()
        return

    run_at = datetime.now(timezone.utc) + timedelta(seconds=2)
    if scheduler.get_job(job_id) is not None:
        scheduler.modify_job(job_id, next_run_time=run_at)
    else:
        scheduler.add_job(
            runner,
            DateTrigger(run_date=run_at, timezone=timezone.utc),
            id=job_id,
        )


def queue_model_retraining(job_id: str, artifact_path, original_version: str) -> None:
    """Queue an affected training job once and run model families sequentially."""
    if job_id in _RETRAINED_BY_OWN_RUN:
        notify(
            "system_update_status",
            "Warning",
            f"{job_label(job_id)} uses a model trained with {original_version}. Its next scheduled run retrains it.",
            level="warning",
        )
        logger.warning("Incompatible model %s is retrained by the next scheduled %s run", artifact_path, job_id)
        return
    expected = get_all_job_last_runs().get(job_id, {}).get("avg_duration_sec")
    with _model_retraining_lock:
        if job_id == _model_retraining_current or job_id in _model_retraining_queued:
            return
        _model_retraining_expected[job_id] = float("inf") if expected is None else expected
        _model_retraining_queue.append(job_id)
        _model_retraining_queue.sort(key=lambda queued: _model_retraining_expected[queued])
        _model_retraining_queued.add(job_id)
        should_dispatch = _model_retraining_current is None and not _model_retraining_held

    notify(
        "system_update_status",
        "Warning",
        (
            f"{job_label(job_id)} was trained with {original_version}. "
            "The incompatible artifact will not be used. Retraining is queued to begin "
            "immediately after startup, one model family at a time."
        ),
        level="warning",
    )
    logger.warning(
        "Queued %s after incompatible model %s was detected",
        job_id,
        artifact_path,
    )
    if not should_dispatch and scheduler.get_job(job_id) is not None:
        scheduler.pause_job(job_id)
    if should_dispatch:
        _dispatch_next_model_retraining()


def _finish_model_retraining(job_id: str) -> None:
    global _model_retraining_current
    with _model_retraining_lock:
        if job_id != _model_retraining_current:
            return
        _model_retraining_current = None
    _dispatch_next_model_retraining()


def start_model_compatibility_guard() -> None:
    """Register automatic retraining and inspect persisted models after scheduler startup."""
    from ml.model_compatibility_engine import scan_model_compatibility, set_retraining_callback

    global _model_retraining_held
    _model_retraining_held = True
    try:
        set_retraining_callback(queue_model_retraining)
        scan_model_compatibility()
    finally:
        _model_retraining_held = False
        _dispatch_next_model_retraining()



def _record_job_duration(
    job_id: str,
    started_iso: str,
    finished_iso: str,
    duration_sec: float,
    status: str,
    trigger_source: str,
    error_detail: str | None = None,
) -> None:
    def write():
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO scheduler_run_log (job_id, last_run, last_started, last_duration_sec, last_status) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET last_run = excluded.last_run, last_started = excluded.last_started, "
                "last_duration_sec = excluded.last_duration_sec, last_status = excluded.last_status" + _run_log_guard(),
                (job_id, finished_iso, started_iso, duration_sec, status),
            )
            cursor.execute(
                "INSERT INTO scheduler_run_history "
                "(job_id, started_at, finished_at, duration_sec, trigger_source, status, error_detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_id, started_iso, finished_iso, duration_sec, trigger_source, status, error_detail),
            )
            refresh_job_average_duration(cursor, job_id)
            conn.commit()
        finally:
            if conn:
                conn.close()

    try:
        write_or_defer(f"Workflow Monitor run record of {job_id}", write)
    except Exception as e:
        logger.error("Failed to record duration for %s: %s", job_id, e)


def _run_tracked_job(job_id: str, trigger_source: str, fn, *args, **kwargs):
    with _active_jobs_lock:
        restoring = _restore_in_progress
        already_running = _running_job_runs.get(job_id, 0) > 0
        if not restoring and not (already_running and trigger_source == "manual"):
            _running_job_runs[job_id] = _running_job_runs.get(job_id, 0) + 1
            _running_job_since.setdefault(job_id, _time.time())
    if restoring:
        logger.warning("Run of %s skipped: a backup restore is in progress.", job_id)
        return None
    if already_running and trigger_source == "manual":
        logger.warning("Manual run of %s skipped: it is already running.", job_id)
        return None
    started = datetime.now(timezone.utc)
    rss_before = None
    previous_context = getattr(_job_execution_context, "current", None)
    context = {"error_detail": None, "chained": []}
    _job_execution_context.current = context
    set_job_source(job_id)
    try:
        rss_before = memory_helpers.rss_mib()
        result = fn(*args, **kwargs)
    except Exception as e:
        context["error_detail"] = str(e) or type(e).__name__
        raise
    finally:
        finished = datetime.now(timezone.utc)
        status = "error" if context["error_detail"] else "success"
        _record_job_duration(
            job_id,
            started.strftime("%Y-%m-%d %H:%M:%S"),
            finished.strftime("%Y-%m-%d %H:%M:%S"),
            max(0.0, (finished - started).total_seconds()),
            status,
            trigger_source,
            context["error_detail"],
        )
        _job_execution_context.current = previous_context
        clear_job_source()
        with _active_jobs_lock:
            remaining = _running_job_runs.get(job_id, 0) - 1
            if remaining > 0:
                _running_job_runs[job_id] = remaining
            else:
                _running_job_runs.pop(job_id, None)
                _running_job_since.pop(job_id, None)
        if rss_before is not None:
            memory_helpers.log_job_memory(job_id, rss_before, (finished - started).total_seconds())
    for start_chained in context["chained"]:
        start_chained(trigger_source)
    return result


def chain_after_run(start) -> None:
    """Queues start(trigger_source) to run once the current tracked run is recorded and no longer busy, so its duration excludes the chained job."""
    _job_execution_context.current["chained"].append(start)


def _on_job_event(event) -> None:
    if event.code in (EVENT_JOB_EXECUTED, EVENT_JOB_ERROR):
        _finish_model_retraining(event.job_id)


def run_manual_job(job_id: str, fn, *args, **kwargs):
    return _run_tracked_job(job_id, "manual", fn, *args, **kwargs)


def get_job_run_history(job_id: str, limit: int = SCHEDULER_RUN_HISTORY_LIMIT) -> list[dict]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT id, job_id, started_at, finished_at, duration_sec, trigger_source, status, error_detail "
            "FROM scheduler_run_history WHERE job_id = ? "
            "ORDER BY started_at DESC, id DESC LIMIT ?",
            (job_id, min(max(limit, 1), SCHEDULER_RUN_HISTORY_LIMIT)),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def last_success_finished_at(job_id: str) -> str | None:
    """finished_at of the job's latest successful run in the retained history; None when it has none."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT MAX(finished_at) FROM scheduler_run_history WHERE job_id = ? AND status = 'success'", (job_id,)
        ).fetchone()
        return row[0] if row else None
    finally:
        if conn:
            conn.close()


def last_due_run_epoch(job_id: str, now: datetime | None = None, lookback_days: int = 8) -> float | None:
    """Epoch of the job's latest scheduled fire time at or before now, from its own trigger (FREQUENCY, window, timezone); None when not scheduled or nothing was due in the lookback."""
    job = scheduler.get_job(job_id)
    if job is None:
        return None
    trigger = job.trigger
    if getattr(trigger, "jitter", None):
        # APScheduler adds a fresh random jitter on every get_next_fire_time call, which would move the due time call to call.
        trigger = _copy.copy(trigger)
        trigger.jitter = None
    now = now or datetime.now(timezone.utc)
    for days in sorted({1, lookback_days}):
        fire = trigger.get_next_fire_time(None, now - timedelta(days=days))
        last = None
        while fire is not None and fire <= now:
            last = fire
            fire = trigger.get_next_fire_time(fire, fire + timedelta(microseconds=1))
        if last is not None:
            return last.timestamp()
    return None


def get_all_job_run_history() -> list[dict]:
    """Every retained run (at most SCHEDULER_RUN_HISTORY_LIMIT per job), newest first per job."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT job_id, started_at, finished_at, duration_sec, trigger_source, status "
            "FROM scheduler_run_history ORDER BY job_id, started_at DESC, id DESC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()


def reload_scheduler():
    logger.info("Reloading scheduled jobs from configuration...")
    scheduler.remove_all_jobs()
    user_tz = time_engine.get_user_tz()

    config = load_config()
    notifications = config.get("NOTIFICATIONS", {})
    scheduling = config.get("SCHEDULING", {})

    sentiment_cfg = notifications.get("MARKET_SENTIMENT", {})
    if sentiment_cfg.get("ENABLED"):
        time_str = sentiment_cfg.get("TIME", "09:30")
        freq = sentiment_cfg.get("FREQUENCY", "mon-fri")
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                trigger_sentiment_report,
                CronTrigger(day_of_week=freq, hour=hour, minute=minute, timezone=user_tz),
                id='market_sentiment_job'
            )
            logger.info("Market Sentiment Job scheduled for %s at %s", freq, time_str)
        except Exception as e:
            logger.error("Failed to schedule Market Sentiment: %s", e)

    earnings_cfg = notifications.get("EARNINGS_ALERTS", {})
    if earnings_cfg.get("ENABLED"):
        time_str = earnings_cfg.get("TIME", "08:00")
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                run_earnings_alert_job,
                CronTrigger(day_of_week='mon-fri', hour=hour, minute=minute, timezone=user_tz),
                id='earnings_alert_job'
            )
            logger.info("Earnings Alerts Job scheduled for mon-fri at %s", time_str)
        except Exception as e:
            logger.error("Failed to schedule Earnings Alerts: %s", e)

    insider_cfg = notifications.get("INSIDER_TRADING", {})
    if insider_cfg.get("ENABLED_PORTFOLIO") or insider_cfg.get("ENABLED_WATCHLIST"):
        time_str = insider_cfg.get("TIME", "18:00")
        freq = insider_cfg.get("FREQUENCY", "mon-fri")
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                run_insider_alert_job,
                CronTrigger(day_of_week=freq, hour=hour, minute=minute, timezone=user_tz),
                id='insider_alert_job'
            )
            logger.info("Insider Trading Alert Job scheduled for %s at %s", freq, time_str)
        except Exception as e:
            logger.error("Failed to schedule Insider Alerts: %s", e)

    analyst_cfg = notifications.get("ANALYST_ACTIONS", {})
    if analyst_cfg.get("ENABLED_PORTFOLIO") or analyst_cfg.get("ENABLED_WATCHLIST"):
        time_str = analyst_cfg.get("TIME", "09:00")
        freq = analyst_cfg.get("FREQUENCY", "mon-fri")
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                run_analyst_alert_job,
                CronTrigger(day_of_week=freq, hour=hour, minute=minute, timezone=user_tz),
                id='analyst_alert_job'
            )
            logger.info("Analyst Action Alert Job scheduled for %s at %s", freq, time_str)
        except Exception as e:
            logger.error("Failed to schedule Analyst Action Alerts: %s", e)

    ghost_cfg = scheduling.get("GHOSTFOLIO_SYNC", {})
    if ghost_cfg.get("ENABLED"):
        interval = int(ghost_cfg.get("INTERVAL_HOURS", 0))
        freq = ghost_cfg.get("FREQUENCY", "mon-fri")
        if interval > 0:
            scheduler.add_job(run_ghostfolio_sync, IntervalTrigger(hours=interval), id='ghostfolio_sync_job')
            logger.info("Ghostfolio Sync scheduled every %d hours.", interval)
        else:
            time_str = ghost_cfg.get("TIME", "06:00")
            try:
                hour, minute = map(int, time_str.split(':'))
                scheduler.add_job(
                    run_ghostfolio_sync,
                    CronTrigger(day_of_week=freq, hour=hour, minute=minute, timezone=user_tz),
                    id='ghostfolio_sync_job'
                )
                logger.info("Ghostfolio Sync scheduled for %s at %s", freq, time_str)
            except Exception as e:
                logger.error("Failed to schedule Ghostfolio Sync: %s", e)

    quant_cfg = scheduling.get("QUANT_ANALYSIS", {})
    if quant_cfg.get("ENABLED"):
        interval = int(quant_cfg.get("INTERVAL_HOURS", 0))
        freq = quant_cfg.get("FREQUENCY", "mon-fri")
        if interval > 0:
            scheduler.add_job(run_update_pipeline, IntervalTrigger(hours=interval), id='quant_analysis_job')
            logger.info("Quant Analysis scheduled every %d hours.", interval)
        else:
            time_str = quant_cfg.get("TIME", "18:00")
            try:
                hour, minute = map(int, time_str.split(':'))
                scheduler.add_job(
                    run_update_pipeline,
                    CronTrigger(day_of_week=freq, hour=hour, minute=minute, timezone=user_tz),
                    id='quant_analysis_job'
                )
                logger.info("Quant Analysis scheduled for %s at %s", freq, time_str)
            except Exception as e:
                logger.error("Failed to schedule Quant Analysis: %s", e)

    sent_scan_cfg = scheduling.get("SENTIMENT_ENGINE", {})
    if sent_scan_cfg.get("ENABLED"):
        freq = sent_scan_cfg.get("FREQUENCY", "mon-fri")
        start_time = sent_scan_cfg.get("START_TIME", "09:30")
        end_time = sent_scan_cfg.get("END_TIME", "16:00")
        interval_hours = int(sent_scan_cfg.get("INTERVAL_HOURS", 4))
        try:
            start_h, _ = map(int, start_time.split(':'))
            end_h, _ = map(int, end_time.split(':'))
            scheduler.add_job(
                run_sentiment_scan,
                # minute=12, not 0: this job runs ~12 min and writes to SQLite every couple of
                # seconds throughout — starting off the hour keeps it from launching in the same
                # instant as every other on-the-hour job (trap monitor, AI contagion, etc.),
                # which was producing "database is locked" pileups (found 2026-07-21).
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}/{interval_hours}", minute=12, timezone=user_tz),
                id='sentiment_scan_job'
            )
            logger.info("Sentiment Scan scheduled for %s between %s-%s every %d hours.", freq, start_time, end_time, interval_hours)
        except Exception as e:
            logger.error("Failed to schedule Sentiment Scan: %s", e)

    crash_cfg = scheduling.get("CRASH_ALERTS", {})
    moon_cfg = scheduling.get("MOONSHOT_ALERTS", {})
    crash_enabled = crash_cfg.get("ENABLED", False)
    moon_enabled = moon_cfg.get("ENABLED", False)
    if crash_enabled or moon_enabled:
        active_cfg = crash_cfg if crash_enabled else moon_cfg
        freq = active_cfg.get("FREQUENCY", "mon-fri")
        start_time = active_cfg.get("START_TIME", "09:30")
        end_time = active_cfg.get("END_TIME", "16:00")
        interval_mins = int(active_cfg.get("INTERVAL_MINUTES", 10))
        try:
            start_h, _ = map(int, start_time.split(':'))
            end_h, end_m = map(int, end_time.split(':'))
            # Bump end_h up when END_TIME has a non-zero minute so the */interval_mins ticks still reach
            # it — hour/minute cron fields combine independently, so a truncated end_h can stop the last
            # tick short of the configured end time. run_intraday_orchestrator's own bounds check (in
            # IntradayOrchestrator._run) gates the exact window, so over-covering here is harmless.
            if end_m > 0:
                end_h += 1
            scheduler.add_job(
                run_intraday_orchestrator,
                # Starts at minute 2, not 0 — see the sentiment_scan_job offset comment above for why
                # on-the-hour jobs are staggered rather than all firing at :00/:10/:20/:30.
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}", minute=f"2-59/{interval_mins}", timezone=user_tz),
                id='intraday_orchestrator_job'
            )
            logger.info("Unified Intraday Orchestrator scheduled for %s between %s-%s every %d mins.", freq, start_time, end_time, interval_mins)
        except Exception as e:
            logger.error("Failed to schedule Intraday Orchestrator: %s", e)

    maint_cfg = scheduling.get("MAINTENANCE", {})
    if maint_cfg.get("ENABLED", True):
        time_str = maint_cfg.get("TIME", "02:00")
        day_of_week = maint_cfg.get("DAY_OF_WEEK", "sun")
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                run_maintenance_engine,
                CronTrigger(day_of_week=day_of_week, hour=hour, minute=minute, timezone=user_tz),
                id='maintenance_job'
            )
            logger.info("DB/File Maintenance scheduled for %s at %s", day_of_week, time_str)
        except Exception as e:
            logger.error("Failed to schedule Maintenance Job: %s", e)

    snapshot_cfg = scheduling.get("ACCOUNT_VALUE_SNAPSHOT", {})
    if snapshot_cfg.get("ENABLED", True):
        # Must run after overnight_quant_scan_job (default 01:00, ~5min) writes the verified
        # daily close to stock_signals — snapshotting earlier bakes in a stale pre-close price.
        snapshot_time = snapshot_cfg.get("TIME", "01:30")
        try:
            hour, minute = map(int, snapshot_time.split(':'))
            scheduler.add_job(
                run_account_value_snapshot,
                CronTrigger(hour=hour, minute=minute, timezone=user_tz),
                id='account_value_snapshot_job'
            )
            logger.info("Account Value Snapshot scheduled daily at %s.", snapshot_time)
        except Exception as e:
            logger.error("Failed to schedule Account Value Snapshot job: %s", e)

    quant_cfg = scheduling.get("QUANT_ENGINE", {})
    quant_days_list = quant_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"])
    quant_days = ",".join(quant_days_list) if quant_days_list else "mon-fri"
    quant_time = quant_cfg.get("TIME", "01:00")
    try:
        hour, minute = map(int, quant_time.split(':'))
        scheduler.add_job(
            run_overnight_quant_scan,
            CronTrigger(day_of_week=quant_days, hour=hour, minute=minute, timezone=user_tz),
            id='overnight_quant_scan_job'
        )
        logger.info("Overnight Quant Scan scheduled for %s at %s", quant_days, quant_time)
    except Exception as e:
        logger.error("Failed to schedule Overnight Quant Scan: %s", e)

    earn_cfg = scheduling.get("EARNINGS_ENGINE", {})
    earn_days_list = earn_cfg.get("DAYS", ["sat"])
    earn_days = ",".join(earn_days_list) if earn_days_list else "sat"
    earn_time = earn_cfg.get("TIME", "10:00")
    try:
        hour, minute = map(int, earn_time.split(':'))
        scheduler.add_job(
            run_weekend_earnings_scan,
            CronTrigger(day_of_week=earn_days, hour=hour, minute=minute, timezone=user_tz),
            id='weekend_earnings_vol_scan_job'
        )
        logger.info("Earnings Volatility Scan scheduled for %s at %s", earn_days, earn_time)
    except Exception as e:
        logger.error("Failed to schedule Earnings Volatility Scan: %s", e)

    uni_cfg = scheduling.get("UNIVERSE_ENGINE", {})
    if uni_cfg.get("ENABLED"):
        uni_days_list = uni_cfg.get("DAYS", ["sat"])
        uni_days = ",".join(uni_days_list) if uni_days_list else "sat"
        uni_time = uni_cfg.get("TIME", "02:00")
        try:
            hour, minute = map(int, uni_time.split(':'))
            scheduler.add_job(
                run_weekend_universe_routine,
                CronTrigger(day_of_week=uni_days, hour=hour, minute=minute, timezone=user_tz),
                id='universe_routine_job'
            )
            logger.info("Weekend Universe Routine scheduled for %s at %s", uni_days, uni_time)
        except Exception as e:
            logger.error("Failed to schedule Weekend Universe Routine: %s", e)

    ml_backfill_cfg = scheduling.get("ML_BACKFILL", {})
    if ml_backfill_cfg.get("ENABLED", False):
        backfill_days_list = ml_backfill_cfg.get("DAYS", ["sat"])
        backfill_days = ",".join(backfill_days_list) if backfill_days_list else "sat"
        backfill_time = ml_backfill_cfg.get("TIME", "02:00")
        try:
            hour, minute = map(int, backfill_time.split(':'))
            scheduler.add_job(
                run_ml_backfill,
                CronTrigger(day_of_week=backfill_days, hour=hour, minute=minute, timezone=user_tz),
                id='ml_backfill_job'
            )
            logger.info("ML Historical Backfill scheduled for %s at %s", backfill_days, backfill_time)
        except Exception as e:
            logger.error("Failed to schedule ML Backfill: %s", e)

    ml_training_cfg = scheduling.get("ML_TRAINING", {})
    if ml_training_cfg.get("ENABLED", True):
        train_days_list = ml_training_cfg.get("DAYS", ["sun"])
        train_days = ",".join(train_days_list) if train_days_list else "sun"
        train_time = ml_training_cfg.get("TIME", "04:00")
        try:
            hour, minute = map(int, train_time.split(':'))
            scheduler.add_job(
                run_ml_training,
                CronTrigger(day_of_week=train_days, hour=hour, minute=minute, timezone=user_tz),
                id='ml_training_job'
            )
            logger.info("ML Global Training scheduled for %s at %s", train_days, train_time)
        except Exception as e:
            logger.error("Failed to schedule ML Training: %s", e)

    ml_infer_cfg = scheduling.get("ML_INFERENCE", {})
    if ml_infer_cfg.get("ENABLED", True):
        infer_days_list = ml_infer_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"])
        infer_days = ",".join(infer_days_list) if infer_days_list else "mon-fri"
        infer_time = ml_infer_cfg.get("TIME", "01:30")
        try:
            hour, minute = map(int, infer_time.split(':'))
            scheduler.add_job(
                run_ml_inference,
                CronTrigger(day_of_week=infer_days, hour=hour, minute=minute, timezone=user_tz),
                id='ml_inference_job'
            )
            logger.info("Daily ML Inference scheduled for %s at %s", infer_days, infer_time)
        except Exception as e:
            logger.error("Failed to schedule ML Inference: %s", e)

    ft_cfg = scheduling.get("FREETRADE_SYNC", {})
    if ft_cfg.get("ENABLED", False):
        # Settings saved "weekends" for Weekends Only, which is not a cron day list.
        ft_days = {"weekends": "sat,sun"}.get(ft_cfg.get("FREQUENCY"), ft_cfg.get("FREQUENCY") or "mon-fri")
        ft_time = ft_cfg.get("TIME", "03:00")
        try:
            hour, minute = map(int, ft_time.split(':'))
            scheduler.add_job(
                run_freetrade_sync,
                CronTrigger(day_of_week=ft_days, hour=hour, minute=minute, timezone=user_tz),
                id='freetrade_sync_job'
            )
            logger.info("Freetrade Sync scheduled for %s at %s", ft_days, ft_time)
        except Exception as e:
            logger.error("Failed to schedule Freetrade Sync: %s", e)

    macro_cfg = scheduling.get("MACRO_ENGINE", {})
    if macro_cfg.get("ENABLED", True):
        calendar_time = macro_cfg.get("CALENDAR_TIME", "04:00")
        sunday_time = macro_cfg.get("CALENDAR_SUNDAY_TIME", "23:00")
        data_day = macro_cfg.get("DATA_DAY", "sat")
        data_time = macro_cfg.get("DATA_TIME", "05:00")
        training_time = macro_cfg.get("TRAINING_TIME", "06:00")
        try:
            cal_hour, cal_minute = map(int, calendar_time.split(':'))
            sunday_hour, sunday_minute = map(int, sunday_time.split(':'))
            scheduler.add_job(
                run_macro_calendar_update,
                OrTrigger([
                    CronTrigger(day_of_week='mon-sun', hour=cal_hour, minute=cal_minute, timezone=user_tz),
                    CronTrigger(day_of_week='sun', hour=sunday_hour, minute=sunday_minute, timezone=user_tz),
                ]),
                id='macro_calendar_job'
            )
            logger.info("Macro Calendar Update scheduled daily at %s and on Sunday at %s", calendar_time, sunday_time)

            data_hour, data_minute = map(int, data_time.split(':'))
            scheduler.add_job(
                run_macro_data_update,
                CronTrigger(day_of_week=data_day, hour=data_hour, minute=data_minute, timezone=user_tz),
                id='macro_data_job'
            )
            logger.info("Macro Data Update scheduled for %s at %s", data_day, data_time)

            training_hour, training_minute = map(int, training_time.split(':'))
            scheduler.add_job(
                run_macro_model_training_job,
                CronTrigger(day_of_week=data_day, hour=training_hour, minute=training_minute, timezone=user_tz),
                id='macro_model_training_job'
            )
            logger.info("Macro Model Training scheduled for %s at %s", data_day, training_time)

            if macro_cfg.get("ACTUALS_ENABLED", True):
                actuals_am = macro_cfg.get("ACTUALS_AM_TIME", "09:15")
                actuals_pm = macro_cfg.get("ACTUALS_PM_TIME", "11:00")
                actuals_tz = time_engine.exchange_tz("NYSE")
                scheduler.add_job(
                    run_macro_actuals_fill,
                    OrTrigger([
                        CronTrigger(day_of_week='mon-fri', hour=int(t[:2]), minute=int(t[3:]), timezone=actuals_tz)
                        for t in (actuals_am, actuals_pm)
                    ]),
                    id='macro_actuals_job'
                )
                logger.info("Macro Actuals Fill scheduled mon-fri at %s and %s ET", actuals_am, actuals_pm)
        except Exception as e:
            logger.error("Failed to schedule Macro Engine Jobs: %s", e)

    cb_nlp_cfg = scheduling.get("CB_NLP_ALERT", {})
    if cb_nlp_cfg.get("ENABLED", True):
        cb_freq = cb_nlp_cfg.get("FREQUENCY", "mon-fri")
        cb_start = cb_nlp_cfg.get("START_TIME", "12:00")
        cb_end = cb_nlp_cfg.get("END_TIME", "21:00")
        cb_interval = int(cb_nlp_cfg.get("INTERVAL_MINUTES", 30))
        try:
            cb_start_h, _ = map(int, cb_start.split(':'))
            cb_end_h, _ = map(int, cb_end.split(':'))
            scheduler.add_job(
                run_central_bank_nlp_check,
                # Starts at minute 8 — see sentiment_scan_job's offset comment above.
                CronTrigger(day_of_week=cb_freq, hour=f"{cb_start_h}-{cb_end_h}", minute=f"8-59/{cb_interval}", timezone=user_tz),
                id='cb_nlp_alert_job'
            )
            logger.info("Central Bank NLP Alert polling scheduled %s %s-%s every %dm", cb_freq, cb_start, cb_end, cb_interval)
        except Exception as e:
            logger.error("Failed to schedule Central Bank NLP Alert: %s", e)

    sync_indices_cfg = scheduling.get("SYNC_INDICES", {})
    if sync_indices_cfg.get("ENABLED", False):
        index_days_list = sync_indices_cfg.get("DAYS", ["sat"])
        index_days = ",".join(index_days_list) if index_days_list else "sat"
        index_time = sync_indices_cfg.get("TIME", "03:00")
        try:
            hour, minute = map(int, index_time.split(':'))
            scheduler.add_job(
                run_index_scraper,
                CronTrigger(day_of_week=index_days, hour=hour, minute=minute, timezone=user_tz),
                id='index_scraper_job'
            )
            logger.info("Index Scraper scheduled for %s at %s", index_days, index_time)
        except Exception as e:
            logger.error("Failed to schedule Index Scraper: %s", e)

    profiler_cfg = scheduling.get("PROFILER_ENGINE", {})
    if profiler_cfg.get("ENABLED", False):
        profiler_days_list = profiler_cfg.get("DAYS", ["sun"])
        profiler_days = ",".join(profiler_days_list) if profiler_days_list else "sun"
        profiler_time = profiler_cfg.get("TIME", "05:00")
        try:
            hour, minute = map(int, profiler_time.split(':'))
            scheduler.add_job(
                run_fundamentals_profiler,
                CronTrigger(day_of_week=profiler_days, hour=hour, minute=minute, timezone=user_tz),
                id='fundamentals_profiler_job'
            )
            logger.info("Fundamentals Profiler scheduled for %s at %s", profiler_days, profiler_time)
        except Exception as e:
            logger.error("Failed to schedule Fundamentals Profiler: %s", e)

    # Sequences fundamentals -> metadata -> technicals -> ML inference for the
    # full index universe (FTSE100 + S&P500). Required for GARP, Quality Compounders,
    # and other market-wide reports.
    uds_cfg = scheduling.get("UNIVERSE_DEEP_SYNC", {})
    if uds_cfg.get("ENABLED", False):
        uds_days_list = uds_cfg.get("DAYS", ["sun"])
        uds_days = ",".join(uds_days_list) if uds_days_list else "sun"
        uds_time = uds_cfg.get("TIME", "02:00")
        try:
            hour, minute = map(int, uds_time.split(':'))
            scheduler.add_job(
                run_universe_deep_sync_job,
                CronTrigger(day_of_week=uds_days, hour=hour, minute=minute, timezone=user_tz),
                id='universe_deep_sync_job'
            )
            logger.info("Universe Deep Sync Pipeline scheduled for %s at %s", uds_days, uds_time)
        except Exception as e:
            logger.error("Failed to schedule Universe Deep Sync Pipeline: %s", e)

    anomaly_cfg = notifications.get("ANOMALY_ALERTS", {})
    if anomaly_cfg.get("ENABLED", False):
        time_str = anomaly_cfg.get("TIME") or "18:30"
        try:
            hour, minute = map(int, time_str.split(':'))
            scheduler.add_job(
                run_anomaly_training_job,
                CronTrigger(day_of_week='mon-fri', hour=hour, minute=minute, timezone=user_tz),
                id='anomaly_training_job',
            )
            logger.info("Anomaly Training job scheduled for mon-fri at %s.", time_str)
        except Exception as e:
            logger.error("Failed to schedule Anomaly Training job: %s", e)

    ai_c_sched = scheduling.get("AI_CONTAGION", {})
    if ai_c_sched.get("ENABLED", False):
        try:
            start_h = int(ai_c_sched.get("START_TIME", "09:00").split(":")[0])
            end_h   = int(ai_c_sched.get("END_TIME",   "21:00").split(":")[0])
            mins    = int(ai_c_sched.get("INTERVAL_MINUTES", 15))
            freq    = ai_c_sched.get("FREQUENCY", "mon-fri")
            scheduler.add_job(
                run_ai_contagion_job,
                # Starts at minute 6 — see sentiment_scan_job's offset comment above.
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}", minute=f"6-59/{mins}", timezone=user_tz),
                id='ai_contagion_job',
                replace_existing=True,
                misfire_grace_time=300,
            )
            logger.info(
                "AI Contagion Monitor scheduled (%s %02d:00–%02d:00 every %dm).",
                freq, start_h, end_h, mins,
            )
        except Exception as e:
            logger.error("Failed to schedule AI Contagion Monitor: %s", e)

    trap_sched = scheduling.get("TRAP_MONITORS", {})
    if trap_sched.get("ENABLED", False):
        try:
            start_h = int(trap_sched.get("START_TIME", "08:00").split(":")[0])
            end_h   = int(trap_sched.get("END_TIME",   "21:00").split(":")[0])
            mins    = int(trap_sched.get("INTERVAL_MINUTES", 30))
            freq    = trap_sched.get("FREQUENCY", "mon-fri")
            scheduler.add_job(
                run_trap_monitor_job,
                # Starts at minute 4 — see sentiment_scan_job's offset comment above.
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}", minute=f"4-59/{mins}", timezone=user_tz),
                id='trap_monitor_job',
                replace_existing=True,
                misfire_grace_time=300,
            )
            logger.info(
                "Trap Monitor scheduled (%s %02d:00–%02d:00 every %dm).",
                freq, start_h, end_h, mins,
            )
        except Exception as e:
            logger.error("Failed to schedule Trap Monitor: %s", e)

        try:
            scheduler.add_job(
                run_trap_accuracy_fill_job,
                CronTrigger(day_of_week="mon-sun", hour="20", minute="30", timezone=user_tz),
                id="trap_accuracy_fill_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Trap accuracy fill job scheduled (daily 20:30).")
        except Exception as e:
            logger.error("Failed to schedule Trap accuracy fill job: %s", e)

    news_cfg = scheduling.get("NEWS_FEED", {})
    if news_cfg.get("ENABLED", False):
        news_freq = news_cfg.get("FREQUENCY", "mon-fri")
        news_interval_h = int(news_cfg.get("INTERVAL_HOURS", 4))
        news_start = news_cfg.get("START_TIME", "08:00")
        news_end = news_cfg.get("END_TIME", "20:00")
        try:
            start_h, _ = map(int, news_start.split(":"))
            end_h, _ = map(int, news_end.split(":"))
            scheduler.add_job(
                run_news_feed_job,
                CronTrigger(day_of_week=news_freq, hour=f"{start_h}-{end_h}/{news_interval_h}", timezone=user_tz),
                id="news_feed_job",
                replace_existing=True,
            )
            logger.info("News Feed scheduled for %s between %s-%s every %dh.", news_freq, news_start, news_end, news_interval_h)
        except Exception as e:
            logger.error("Failed to schedule News Feed job: %s", e)

    collector_cfg = scheduling.get("DATA_SOURCE_COLLECTOR", {})
    if data_source_collector_scheduled(config):
        try:
            run_h, run_m = map(int, collector_cfg.get("TIME", "23:45").split(":"))
            scheduler.add_job(
                run_data_source_collector_job,
                CronTrigger(day_of_week="mon-fri", hour=run_h, minute=run_m, timezone=user_tz),
                id="data_source_collector_job",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            logger.info("Data Source Collector scheduled for mon-fri at %02d:%02d local.", run_h, run_m)
        except Exception as e:
            logger.error("Failed to schedule Data Source Collector: %s", e)

    check_cfg = scheduling.get("DATA_SOURCE_CHECK", {})
    from data_sources.check import unavailable as data_source_check_unavailable
    check_chained = chained_parent("data_source_check_job", config) is not None
    if check_cfg.get("ENABLED", False) and not check_chained and data_source_check_unavailable() is None:
        try:
            run_h, run_m = map(int, check_cfg.get("TIME", "00:15").split(":"))
            # The check follows a Mon-Fri evening Collector run, so a time after midnight belongs to the next calendar day.
            check_days = "tue-sat" if run_h < 12 else "mon-fri"
            scheduler.add_job(
                run_data_source_check_job,
                CronTrigger(day_of_week=check_days, hour=run_h, minute=run_m, timezone=user_tz),
                id="data_source_check_job",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            logger.info("Data Source Check scheduled for %s at %02d:%02d local.", check_days, run_h, run_m)
        except Exception as e:
            logger.error("Failed to schedule Data Source Check: %s", e)

    gfetcher_cfg = scheduling.get("GFETCHER", {})
    if gfetcher_cfg.get("ENABLED", False):
        try:
            start_h = int(gfetcher_cfg.get("START_TIME", "07:00").split(":")[0])
            end_h = int(gfetcher_cfg.get("END_TIME", "22:00").split(":")[0])
            mins = int(gfetcher_cfg.get("INTERVAL_MINUTES", 30))
            freq = gfetcher_cfg.get("FREQUENCY", "mon-fri")
            scheduler.add_job(
                run_gfetcher_job,
                # Minute 11 keeps it off the other interval jobs' minutes; jitter keeps Google from seeing a fixed clock.
                # A cron minute step must be below 60, so the hourly setting is the single minute 11.
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}", minute="11" if mins >= 60 else f"11-59/{mins}",
                            timezone=user_tz, jitter=120),
                id="gfetcher_job",
                replace_existing=True,
                misfire_grace_time=300,
            )
            logger.info("Google News Fetcher scheduled (%s %02d:00-%02d:59 every %dm).", freq, start_h, end_h, mins)
        except Exception as e:
            logger.error("Failed to schedule Google News Fetcher: %s", e)

    if finviz_news_scheduled(config):
        finviz_news_cfg = scheduling["FINVIZ_NEWS"]
        try:
            start_h = int(finviz_news_cfg.get("START_TIME", "07:00").split(":")[0])
            end_h = int(finviz_news_cfg.get("END_TIME", "22:00").split(":")[0])
            hours = int(finviz_news_cfg.get("INTERVAL_HOURS", 1))
            freq = finviz_news_cfg.get("FREQUENCY", "mon-fri")
            scheduler.add_job(
                run_finviz_news_job,
                # Minute 41 keeps it off the hourly News Feed and the Google News Fetcher's minute 11.
                CronTrigger(day_of_week=freq, hour=f"{start_h}-{end_h}/{hours}", minute=41, timezone=user_tz),
                id="finviz_news_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Finviz News Fetcher scheduled (%s %02d:41-%02d:41 every %dh).", freq, start_h, end_h, hours)
        except Exception as e:
            logger.error("Failed to schedule Finviz News Fetcher: %s", e)

    if sector_performance_scheduled(config):
        try:
            mins = int(scheduling["SECTOR_PERFORMANCE"].get("INTERVAL_MINUTES", 60))
            scheduler.add_job(
                run_sector_performance_job,
                # New York time around the session; the runner itself skips a run that has nothing new to store (holiday, figures already final).
                CronTrigger(day_of_week="mon-fri", hour="9-17", minute="5" if mins >= 60 else f"5-59/{mins}", timezone=time_engine.exchange_tz("NYSE")),
                id="sector_performance_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Sector & Industry Performance scheduled for mon-fri during US market hours every %dm.", mins)
        except Exception as e:
            logger.error("Failed to schedule Sector & Industry Performance: %s", e)

    seasonality_cfg = scheduling.get("SEASONALITY", {})
    if seasonality_cfg.get("ENABLED", False):
        try:
            days = ",".join(seasonality_cfg.get("DAYS", ["sun"]))
            time_str = seasonality_cfg.get("TIME", "07:30")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_seasonality_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="seasonality_job",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            logger.info("Seasonal Windows scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Seasonal Windows: %s", e)

    bubble_cfg = scheduling.get("BUBBLE_RADAR", {})
    if bubble_cfg.get("ENABLED", False):
        try:
            days = ",".join(bubble_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
            time_str = bubble_cfg.get("TIME", "19:30")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_bubble_radar_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="bubble_radar_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Bubble Radar Scan scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Bubble Radar Scan: %s", e)

    risk_orch_cfg = scheduling.get("RISK_ORCHESTRATOR", {})
    if risk_orch_cfg.get("ENABLED", False):
        try:
            days = ",".join(risk_orch_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
            time_str = risk_orch_cfg.get("TIME", "19:15")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_risk_orchestrator_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="risk_orchestrator_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Risk Orchestrator Scan scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Risk Orchestrator Scan: %s", e)

    risk_orch_digest_cfg = scheduling.get("RISK_ORCHESTRATOR_DIGEST", {})
    if risk_orch_digest_cfg.get("ENABLED", False):
        try:
            days = ",".join(risk_orch_digest_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
            time_str = risk_orch_digest_cfg.get("TIME", "19:25")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_risk_orchestrator_digest_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="risk_orchestrator_digest_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Risk Orchestrator Digest scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Risk Orchestrator Digest: %s", e)

    pairs_spread_cfg = scheduling.get("PAIRS_SPREAD_MONITOR", {})
    if pairs_spread_cfg.get("ENABLED", False):
        try:
            days = ",".join(pairs_spread_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
            time_str = pairs_spread_cfg.get("TIME", "19:10")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_pairs_spread_monitor_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="pairs_spread_monitor_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Pairs Spread Monitor scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Pairs Spread Monitor: %s", e)

    stable_shortlist_cfg = scheduling.get("STABLE_SHORTLIST", {})
    if stable_shortlist_cfg.get("ENABLED", False):
        try:
            days = ",".join(stable_shortlist_cfg.get("DAYS", ["fri"]))
            time_str = stable_shortlist_cfg.get("TIME", "19:30")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_stable_shortlist_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="stable_shortlist_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Stable Shortlist scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Stable Shortlist: %s", e)

    pattern_detection_cfg = scheduling.get("PATTERN_DETECTION", {})
    if pattern_detection_cfg.get("ENABLED", False):
        try:
            days = ",".join(pattern_detection_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
            time_str = pattern_detection_cfg.get("TIME", "22:20")
            run_h, run_m = map(int, time_str.split(":"))
            scheduler.add_job(
                run_pattern_detection_job,
                CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
                id="pattern_detection_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Pattern Detection scheduled for %s at %s.", days, time_str)
        except Exception as e:
            logger.error("Failed to schedule Pattern Detection: %s", e)

        try:
            scheduler.add_job(
                run_pattern_detection_accuracy_fill_job,
                CronTrigger(day_of_week="mon-sun", hour="23", minute="0", timezone=user_tz),
                id="pattern_detection_accuracy_fill_job",
                replace_existing=True,
                misfire_grace_time=600,
            )
            logger.info("Pattern Detection accuracy fill job scheduled (daily 23:00).")
        except Exception as e:
            logger.error("Failed to schedule Pattern Detection accuracy fill job: %s", e)

    forensic_fetch_cfg = scheduling.get("FORENSIC_QUARTERLY_FETCH", {})
    if forensic_fetch_cfg.get("ENABLED", False):
        try:
            time_str = forensic_fetch_cfg.get("TIME", "06:00")
            run_h, run_m = map(int, time_str.split(":"))
            day_of_month = forensic_fetch_cfg.get("DAY_OF_MONTH", 1)
            scheduler.add_job(
                run_forensic_quarterly_fetch_job,
                CronTrigger(day=day_of_month, hour=run_h, minute=run_m, timezone=time_engine.get_user_tz()),
                id="forensic_quarterly_fetch_job",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            logger.info("Forensic Quarterly Data Fetch scheduled for day %s at %s local.", day_of_month, time_str)
        except Exception as e:
            logger.error("Failed to schedule Forensic Quarterly Data Fetch: %s", e)

    forensic_scores_cfg = scheduling.get("FORENSIC_SCORES", {})
    if forensic_scores_cfg.get("ENABLED", False):
        try:
            time_str = forensic_scores_cfg.get("TIME", "07:00")
            run_h, run_m = map(int, time_str.split(":"))
            day_of_month = forensic_scores_cfg.get("DAY_OF_MONTH", 1)
            scheduler.add_job(
                run_forensic_scores_job,
                CronTrigger(day=day_of_month, hour=run_h, minute=run_m, timezone=time_engine.get_user_tz()),
                id="forensic_scores_job",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            logger.info("Forensic Accounting Scores scheduled for day %s at %s local.", day_of_month, time_str)
        except Exception as e:
            logger.error("Failed to schedule Forensic Accounting Scores: %s", e)

    # Always-on: fast-exits silently if no tickers are armed
    try:
        scheduler.add_job(
            run_intraday_dip_scan,
            # Starts at minute 1, not 0 — see sentiment_scan_job's offset comment above.
            CronTrigger(day_of_week='mon-fri', hour='7-21', minute='1-59/2', timezone=timezone.utc),
            id='intraday_dip_scan_job',
            replace_existing=True,
            misfire_grace_time=60,
        )
        logger.info("Intraday Dip Radar scan scheduled mon-fri 07:00–21:59 UTC every 2 min (covers LSE 08:00–16:30 BST and NYSE 14:30–21:00 BST).")
    except Exception as e:
        logger.error("Failed to schedule Intraday Dip Radar scan: %s", e)

    # Always-on, DB-only (no Yahoo calls) — safe at a 1-minute cadence, independent of the
    # heavier Yahoo-fetching Crash/Moonshot scan's own INTERVAL_MINUTES. Window is capped at
    # NYSE's close (20:00 UTC, i.e. hour up to and including 20) rather than padded further, so
    # this job stops recomputing account_performance_cache before the 22:30 BST Quantamental Analysis Engine run
    # writes stock_signals — the previous 07:00-21:59 UTC window left a ~2h dead zone after
    # market_pulse_cache goes stale (Crash & Moonshot's own local-time END_TIME cutoff) during
    # which this job kept re-baking whatever current_price_map() resolved to, letting a stale
    # nightly write win the race purely by being newer. See accounts_engine.current_price_map()'s
    # docstring for the companion guard.
    try:
        scheduler.add_job(
            run_account_performance_refresh_job,
            CronTrigger(day_of_week='mon-fri', hour='7-20', minute='*/1', timezone=timezone.utc),
            id='account_performance_refresh_job',
            replace_existing=True,
            misfire_grace_time=60,
        )
        logger.info("Account Performance Refresh scheduled mon-fri 07:00–20:59 UTC every 1 min.")
    except Exception as e:
        logger.error("Failed to schedule Account Performance Refresh: %s", e)

    # Window spans both US extended sessions in winter and summer time; Yahoo's marketState, not the cron hour, decides which tickers refresh.
    try:
        scheduler.add_job(
            run_extended_hours_quote_refresh,
            CronTrigger(day_of_week='mon-fri', hour='8-23', minute='4-59/10', timezone=timezone.utc),
            id='extended_hours_quote_refresh_job',
            replace_existing=True,
            misfire_grace_time=60,
        )
        logger.info("Extended-Hours Quote Refresh scheduled mon-fri 08:04–23:54 UTC every 10 min.")
    except Exception as e:
        logger.error("Failed to schedule Extended-Hours Quote Refresh: %s", e)

    try:
        scheduler.add_job(
            run_memory_telemetry_job,
            IntervalTrigger(minutes=MEMORY_SAMPLE_INTERVAL_MINUTES, timezone=timezone.utc),
            id='memory_telemetry_job',
            replace_existing=True,
            misfire_grace_time=60,
            next_run_time=datetime.now(timezone.utc),
        )
        logger.info("Process Memory Telemetry scheduled every %d min.", MEMORY_SAMPLE_INTERVAL_MINUTES)
    except Exception as e:
        logger.error("Failed to schedule Process Memory Telemetry: %s", e)

    for _exch in ("LSE", "NYSE"):
        try:
            _params = time_engine.reset_cron_trigger_params(_exch)
            _info = time_engine.EXCHANGE_HOURS[_exch]
            scheduler.add_job(
                lambda e=_exch: run_intraday_dip_reset(e),
                CronTrigger(**_params),
                id=f'intraday_dip_reset_{_exch.lower()}_job',
                replace_existing=True,
            )
            logger.info(
                "Intraday Dip Radar reset for %s scheduled mon-fri at %02d:%02d %s.",
                _exch, _params["hour"], _params["minute"], _info["tz"],
            )
        except Exception as e:
            logger.error("Failed to schedule Intraday Dip Radar reset for %s: %s", _exch, e)

    # Always-on: X-ray Risk Cache. The Heat Index reads it, and it reads the daily bars the Quantamental
    # Analysis Engine writes, so its run time (SCHEDULING.XRAY_RISK_CACHE) belongs after that job.
    xray_cfg = scheduling.get("XRAY_RISK_CACHE", {})
    try:
        days = ",".join(xray_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri"]))
        time_str = xray_cfg.get("TIME", "19:00")
        run_h, run_m = map(int, time_str.split(":"))
        scheduler.add_job(
            run_xray_risk_cache_job,
            CronTrigger(day_of_week=days, hour=run_h, minute=run_m, timezone=user_tz),
            id='xray_risk_cache_job',
            replace_existing=True,
        )
        logger.info("X-ray Risk Cache job scheduled for %s at %s.", days, time_str)
    except Exception as e:
        logger.error("Failed to schedule X-ray Risk Cache job: %s", e)

    # Always-on: UK Treasury Bill Maturity Sweep — runs daily (bills mature on weekends too), so a
    # matured position never sits open corrupting cash/holdings. No config flag required.
    try:
        scheduler.add_job(
            run_treasury_bill_maturity_sweep,
            CronTrigger(day_of_week='mon-sun', hour=7, minute=0, timezone=user_tz),
            id='treasury_bill_maturity_sweep_job',
        )
        logger.info("UK Treasury Bill Maturity Sweep scheduled daily at 07:00.")
    except Exception as e:
        logger.error("Failed to schedule UK Treasury Bill Maturity Sweep job: %s", e)

    # Always-on: ETF Predictor actual-fill — runs Mon–Fri at 09:20 UTC.
    try:
        scheduler.add_job(
            run_etf_actual_fill_job,
            CronTrigger(day_of_week="mon-fri", hour=9, minute=20, timezone=timezone.utc),
            id="etf_predictor_actual_fill_job",
        )
        logger.info("ETF Predictor actual-fill job scheduled for mon-fri at 09:20 UTC.")
    except Exception as e:
        logger.error("Failed to schedule ETF Predictor actual-fill job: %s", e)

    try:
        for _etf_cfg in get_etf_predictor_configs():
            if _etf_cfg.get("auto_schedule") and _etf_cfg.get("enabled") and not _etf_cfg.get("deleted_at"):
                register_etf_predictor_jobs(_etf_cfg)
    except Exception as e:
        logger.error("Failed to register ETF predictor jobs from DB: %s", e)

    try:
        for _acc in get_accounts():
            if _acc["account_type"] in ("House", "Pension"):
                register_account_scraper_job(_acc)
    except Exception as e:
        logger.error("Failed to register account scraper jobs from DB: %s", e)

    try:
        for _acc in get_accounts():
            if _acc["account_type"] == "Trading" and _acc.get("autotopup_enabled"):
                register_account_topup_job(_acc)
    except Exception as e:
        logger.error("Failed to register account Auto Top-up jobs from DB: %s", e)

    try:
        live_account_ids = {_acc["id"] for _acc in get_accounts()}
        for _reminder in get_reminders():
            if _reminder["account_id"] in live_account_ids:
                register_account_reminder_job(_reminder)
    except Exception as e:
        logger.error("Failed to register Pension Reminders jobs from DB: %s", e)

    auction_cfg = scheduling.get("MACRO_AUCTIONS", {})
    if auction_cfg.get("ENABLED", True):
        _user_tz = time_engine.get_user_tz()
        am_time = auction_cfg.get("AM_TIME", time_engine.fmt_et_time_value("13:15"))
        pm_time = auction_cfg.get("PM_TIME", time_engine.fmt_et_time_value("15:30"))
        try:
            am_h, am_m = map(int, am_time.split(":"))
            scheduler.add_job(
                lambda: run_treasury_auction_check("am"),
                CronTrigger(day_of_week="mon-fri", hour=am_h, minute=am_m, timezone=_user_tz),
                id="macro_auction_job_am",
                replace_existing=True,
            )
            logger.info("Sovereign Debt Auction Monitor (AM) scheduled mon-fri at %s local.", am_time)
        except Exception as e:
            logger.error("Failed to schedule Sovereign Debt Auction Monitor (AM): %s", e)
        try:
            pm_h, pm_m = map(int, pm_time.split(":"))
            scheduler.add_job(
                lambda: run_treasury_auction_check("pm"),
                CronTrigger(day_of_week="mon-fri", hour=pm_h, minute=pm_m, timezone=_user_tz),
                id="macro_auction_job_pm",
                replace_existing=True,
            )
            logger.info("Sovereign Debt Auction Monitor (PM) scheduled mon-fri at %s local.", pm_time)
        except Exception as e:
            logger.error("Failed to schedule Sovereign Debt Auction Monitor (PM): %s", e)

    backup_cfg = scheduling.get("BACKUP", {})
    if backup_cfg.get("ENABLED", False):
        backup_days_list = backup_cfg.get("DAYS", ["sun"])
        backup_days = ",".join(backup_days_list) if backup_days_list else "sun"
        backup_time = backup_cfg.get("TIME", "03:30")
        try:
            hour, minute = map(int, backup_time.split(':'))
            scheduler.add_job(
                run_backup_job,
                CronTrigger(day_of_week=backup_days, hour=hour, minute=minute, timezone=user_tz),
                id='backup_job'
            )
            logger.info("Automated Backup scheduled for %s at %s", backup_days, backup_time)
        except Exception as e:
            logger.error("Failed to schedule Automated Backup: %s", e)

    sys_check_cfg = scheduling.get("SYSTEM_CHECK", {})
    if sys_check_cfg.get("ENABLED", True):
        sys_check_days_list = sys_check_cfg.get("DAYS", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
        sys_check_days = ",".join(sys_check_days_list) if sys_check_days_list else "mon-sun"
        sys_check_time = sys_check_cfg.get("TIME", "06:00")
        try:
            hour, minute = map(int, sys_check_time.split(':'))
            scheduler.add_job(
                run_system_check_job,
                CronTrigger(day_of_week=sys_check_days, hour=hour, minute=minute, timezone=user_tz),
                id='system_check_job'
            )
            logger.info("System Configuration Check scheduled for %s at %s", sys_check_days, sys_check_time)
        except Exception as e:
            logger.error("Failed to schedule System Configuration Check: %s", e)

    rearm_mcp_pairing_window_check()
    rearm_scheduled_dependency_update()


def arm_mcp_pairing_window_check(until: str) -> None:
    """One-shot check at the end of the pairing window that ends at `until` (UTC 'YYYY-MM-DD HH:MM:SS'); a window opened later replaces it."""
    run_at = time_engine.parse_stored_utc(until)
    if run_at is None:
        raise ValueError("pairing window end is not a UTC timestamp")
    scheduler.add_job(
        run_mcp_pairing_window_check,
        DateTrigger(run_date=run_at, timezone=timezone.utc),
        args=[until],
        id="mcp_pairing_window_check_job",
        replace_existing=True,
    )


def rearm_mcp_pairing_window_check() -> None:
    """reload_scheduler removes every job, so a window still open is armed again."""
    from mcp_server.oauth import pairing_window_until

    try:
        until = pairing_window_until()
        if until:
            arm_mcp_pairing_window_check(until)
    except Exception as e:
        logger.error("Failed to re-arm the MCP Pairing Window Check: %s", e)


def arm_scheduled_dependency_update(run_at: datetime) -> None:
    """One-shot Scheduled Dependency Update at `run_at` (aware UTC); a later plan replaces it."""
    scheduler.add_job(
        run_scheduled_dependency_update,
        DateTrigger(run_date=run_at, timezone=timezone.utc),
        id="scheduled_dependency_update_job",
        replace_existing=True,
        misfire_grace_time=3600,
    )


def rearm_scheduled_dependency_update() -> None:
    """reload_scheduler removes every job, so a planned update is armed again (and planned afresh if its time passed while the service was down)."""
    from ops.dependency_update import restore_on_startup

    try:
        restore_on_startup()
    except Exception as e:
        logger.error("Failed to re-arm the Scheduled Dependency Update: %s", e)


def start_scheduler():
    scheduler.add_listener(_on_job_event, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    scheduler.start()


def shutdown_scheduler():
    scheduler.shutdown(wait=False)


@_contextlib.contextmanager
def scheduler_quiesced():
    """Claims the restore slot atomically with the running-jobs check, then pauses firing; yields what blocked the claim (nothing is touched then)."""
    global _restore_in_progress
    with _active_jobs_lock:
        if _restore_in_progress:
            running = {RESTORE_ACTIVITY_NAME: ""}
        elif _pending_restarts:
            running = {RESTART_ACTIVITY_NAME: ""}
        elif _mcp_writes:
            running = {MCP_WRITE_ACTIVITY_NAME: ""}
        else:
            running = dict(_active_jobs)
            for run_job_id in _running_job_runs:
                running.setdefault(job_label(run_job_id), "")
        claimed = not running
        if claimed:
            _restore_in_progress = True
    paused = False
    try:
        if claimed and scheduler.state == STATE_RUNNING:
            scheduler.pause()
            paused = True
        yield running
    finally:
        if paused and scheduler.state == STATE_PAUSED:
            scheduler.resume()
        if claimed:
            with _active_jobs_lock:
                _restore_in_progress = False


# Sub-module re-exports — placed after all primary definitions so the sub-modules can
# import from this module at their top level without a circular-import error.
from scheduling.scheduler_manifest import (
    JOB_GRAPH, CONFIG_KEY_TO_JOB, job_label, job_id_for_label, display_name_for_config_key,
    scheduler_display_names, _DYNAMIC_ETF_RE, _resolve_manifest, chained_parent, data_source_collector_scheduled, finviz_news_scheduled, sector_performance_scheduled,
)
from scheduling.scheduler_monitor import build_schedule_timeline, build_workflow_graph, detect_workflow_conflicts, timeline_days, timeline_window_start, _job_status
from scheduling.scheduler_jobs import (
    resume_interrupted_scans,
    trigger_sentiment_report, run_intraday_orchestrator, run_maintenance_engine,
    run_earnings_alert_job, run_insider_alert_job, run_analyst_alert_job, run_update_pipeline, run_ghostfolio_sync, run_freetrade_sync,
    run_freetrade_enrichment, start_freetrade_enrichment, freetrade_enrichment_running,
    run_sentiment_scan, run_tail_risk_scan, run_overnight_quant_scan, run_weekend_earnings_scan,
    run_weekend_universe_routine, run_index_scraper, run_fundamentals_profiler,
    run_universe_deep_sync_job, run_ml_backfill, run_ml_training, run_ml_inference,
    run_macro_calendar_update, run_macro_actuals_fill, run_central_bank_nlp_check, run_macro_data_update, run_macro_model_training_job,
    run_xray_risk_cache_job, run_risk_orchestrator_job, run_risk_orchestrator_digest_job, run_anomaly_training_job, run_universe_quant_scan, run_intraday_dip_scan,
    run_intraday_dip_reset, _build_contagion_feed_text, _build_contagion_message,
    run_ai_contagion_job, run_trap_monitor_job, run_trap_accuracy_fill_job,
    run_bubble_radar_job, run_pairs_spread_monitor_job, run_pairs_spread_universe_scan,
    run_sector_relative_momentum_job, run_stable_shortlist_job, run_seasonality_job, run_gfetcher_job, run_gfetcher_probe, run_finviz_news_job, run_sector_performance_job, run_data_source_collector_job, run_data_source_check_job,
    run_pattern_detection_job, run_pattern_detection_accuracy_fill_job, run_pattern_detection_backfill_job,
    run_market_regime_hmm_job, run_universe_csv_import_scan, run_etf_predictor_job, run_etf_predictor_fill_actuals_job,
    register_etf_predictor_jobs, unregister_etf_predictor_jobs,
    run_forensic_quarterly_fetch_job, run_forensic_scores_job, run_etf_actual_fill_job,
    run_system_check_job, run_treasury_auction_check, run_account_value_snapshot,
    register_account_scraper_job, unregister_account_scraper_job, _run_account_scraper_job,
    register_account_topup_job, unregister_account_topup_job, _run_account_topup_job,
    register_account_reminder_job, unregister_account_reminder_job, _run_account_reminder_job,
    run_backup_job, run_treasury_bill_maturity_sweep, run_account_performance_refresh_job, run_mcp_pairing_window_check,
    run_memory_telemetry_job, run_extended_hours_quote_refresh, run_scheduled_dependency_update,
)


_MODEL_RETRAIN_RUNNERS.update({
    "ml_training_job": run_ml_training,
    "anomaly_training_job": run_anomaly_training_job,
    "macro_model_training_job": run_macro_model_training_job,
    "quant_analysis_job": run_update_pipeline,
})
