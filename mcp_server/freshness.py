import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from db.helpers import data_migration_applied_at, parse_utc_epoch, record_data_migration
from time_engine import exchange_had_session, get_user_tz, last_session_open_utc, parse_stored_utc, session_neighbours, trading_days_since

logger = logging.getLogger(__name__)

SCHEDULE_GRACE_SECONDS = 1800  # a scheduled run counts as missed only this long after it was due, so a run in progress is not behind
LIVE_SINCE_PREFIX = "feature_live:"
DUE_RUN_LOOKBACK_DAYS = 35  # reaches the last due run of a monthly trigger (Forensic Accounting Scores)

# A feature whose data can be empty because it is new (or was cleared by a migration): its live-since mark in data_migrations and the job that fills it.
FEATURES = {
    "reverse_dcf": {"label": "Reverse DCF", "since": LIVE_SINCE_PREFIX + "reverse_dcf", "job": "quant_analysis_job"},
    "ml_confidence": {"label": "ML Confidence", "since": "ml_confidence_rank_beta_calibration", "job": "ml_inference_job"},
    "ml_price_band": {"label": "10-Day Price Range", "since": "momentum_12_1_and_band_horizon", "job": "ml_inference_job"},
    "base_currency_risk": {"label": "Risk figures in the base currency", "since": LIVE_SINCE_PREFIX + "base_currency_risk", "job": "xray_risk_cache_job"},
    "heat_index_method": {"label": "Heat Index by recent volatility", "since": LIVE_SINCE_PREFIX + "heat_index_method", "job": "risk_orchestrator_job"},
    "seasonal_windows": {"label": "Seasonal Windows", "since": LIVE_SINCE_PREFIX + "seasonal_windows", "job": "seasonality_job"},
    "candidate_returns": {"label": "Candidate Returns", "since": LIVE_SINCE_PREFIX + "candidate_returns", "job": "candidate_returns_job"},
    "vix_percentile": {"label": "VIX Percentile", "since": LIVE_SINCE_PREFIX + "vix_percentile", "job": "quant_analysis_job"},
}


def record_live_since() -> None:
    """At startup: the first start with a registered feature's code stores its live-since time."""
    for feature in FEATURES.values():
        if feature["since"].startswith(LIVE_SINCE_PREFIX):
            try:
                record_data_migration(feature["since"])
            except Exception as e:
                logger.error("Recording live-since for %s failed: %s", feature["label"], e)


def _epoch(stored: Optional[str]) -> Optional[float]:
    parsed = parse_stored_utc(stored)
    return parsed.timestamp() if parsed else None


def _iso(epoch: Optional[float]) -> Optional[str]:
    from .envelope import iso_utc

    return None if epoch is None else iso_utc(epoch)


def _starting_job(job_id: str) -> str:
    """The job whose trigger starts job_id: its parent for a chained job, else itself."""
    from config import load_config
    from scheduling.scheduler_manifest import chained_parent

    return chained_parent(job_id, load_config()) or job_id


def _unfilled_since(key: str) -> Optional[float]:
    """When the feature went live, while its job has not succeeded since; else None."""
    from scheduling.scheduler_engine import last_success_finished_at

    since = _epoch(data_migration_applied_at(FEATURES[key]["since"]))
    if since is None:
        return None
    succeeded = _epoch(last_success_finished_at(FEATURES[key]["job"]))
    return None if succeeded is not None and succeeded >= since else since


def pending(key: str) -> Optional[dict]:
    """{feature, reason, next_update} while the feature's job has not succeeded since it went live; None once it has or a run that should have brought it was missed (empty data is then a real gap), or when no live-since time is stored. A job that is not scheduled is named as the reason."""
    from scheduling.scheduler_engine import next_run_epoch, scheduler
    from scheduling.scheduler_manifest import job_label

    feature = FEATURES[key]
    if _unfilled_since(key) is None:
        return None
    starter = _starting_job(feature["job"])
    if scheduler.running and scheduler.get_job(starter) is None:
        return {
            "feature": feature["label"],
            "reason": f"{feature['label']} has no data and none will come: the {job_label(starter)} job that brings it is not scheduled (check that it is switched on in Settings).",
            "next_update": None,
        }
    if first_run_missed(key):
        return None
    next_update = _iso(next_run_epoch(starter))
    when = f" at {next_update}" if next_update else ""
    return {
        "feature": feature["label"],
        "reason": f"{feature['label']} is new or was reset and has no data yet: its first values come with the next {job_label(feature['job'])} run{when}. Not a fault.",
        "next_update": next_update,
    }


def first_run_missed(key: str) -> bool:
    """For a pending feature: True when a run of its job was due since it went live and has not succeeded."""
    feature = FEATURES[key]
    return bool(schedule_behind(feature["job"], _epoch(data_migration_applied_at(feature["since"])), lookback_days=DUE_RUN_LOOKBACK_DAYS, started_by=_starting_job(feature["job"])))


def missed_lines(shown: dict) -> list[str]:
    """The `missing` line of each feature whose every shown value is null because it never got its first data although a run of its job was due. shown: FEATURES key to the answer's values of it."""
    from scheduling.scheduler_manifest import job_label

    return [
        f"{FEATURES[key]['label']} has no data: no {job_label(FEATURES[key]['job'])} run has succeeded since it went live, although one was due"
        for key, values in shown.items()
        if values and all(value is None for value in values) and _unfilled_since(key) is not None and pending(key) is None
    ]


def _last_session_on_or_before(day: date) -> date:
    for _ in range(14):
        if any(exchange_had_session(exchange, day) for exchange in ("LSE", "NYSE")):
            return day
        day -= timedelta(days=1)
    return day


def sessions_behind(as_of_date: date) -> int:
    """LSE/NYSE sessions that have closed since the data date: 0 when it is the latest closed session."""
    last_sessions = [near["last_session"] for near in (session_neighbours(exchange) for exchange in ("LSE", "NYSE")) if near["last_session"]]
    return trading_days_since(as_of_date, max(last_sessions), exchanges=("LSE", "NYSE")) if last_sessions else 0


def stamp_on_schedule(stamp: Optional[str], job_id: str) -> bool:
    """True when a stored UTC stamp is at or after the job's last due run, so no run the job's trigger made due has been missed since; False when the job is not scheduled."""
    return schedule_behind(job_id, parse_utc_epoch(stamp) or None, lookback_days=DUE_RUN_LOOKBACK_DAYS) is False


def last_success_on_schedule(job_ids: tuple) -> Optional[str]:
    """Newest successful finished_at (scheduled or manual) across the scheduled jobs in job_ids when none of them has missed a due run since its own latest success; None when any has, or none is scheduled."""
    from scheduling.scheduler_engine import last_success_finished_at

    newest = None
    for job_id in job_ids:
        last = last_success_finished_at(job_id)
        behind = schedule_behind(job_id, parse_utc_epoch(last) or None, lookback_days=DUE_RUN_LOOKBACK_DAYS)
        if behind is None:
            continue
        if behind:
            return None
        newest = max(newest or last, last)
    return newest


def added_after_last_run(since: Optional[str], job_id: str) -> bool:
    """True when a ticker entered the job's scope (stored UTC stamp or date) after the job's latest successful run and the job has missed no due run since, so its next run reaches the ticker."""
    last = last_success_on_schedule((job_id,))
    return bool(since and last and since > last)


def schedule_behind(job_id: str, as_of: Optional[float], *, date_only: bool = False, opened_on: Optional[str] = None, lookback_days: int = 8, started_by: Optional[str] = None) -> Optional[bool]:
    """Whether data stamped as_of misses a run the job's own trigger made due (its FREQUENCY, window and timezone); None when the job is not scheduled or nothing was due in lookback_days. While the job runs (unless that run probably hangs), or within the grace after its due time, the due run before that one counts.
    date_only: as_of is a data date (00:00 UTC), so it is behind only when older than the last LSE/NYSE session on or before the due run's local date.
    opened_on: with date_only, the exchange whose sessions date the data; the run could only bring the last session open by then.
    started_by: for a chained job, the job whose trigger starts it; a run of either is one in progress."""
    from scheduling.scheduler_engine import is_job_running, last_due_run_epoch, running_job_overdue
    trigger_job = started_by or job_id
    due = last_due_run_epoch(trigger_job, lookback_days=lookback_days)
    if due is None:
        return None
    if time.time() - due < SCHEDULE_GRACE_SECONDS or any(is_job_running(job) and not running_job_overdue(job, time.time()) for job in {trigger_job, job_id}):
        due = last_due_run_epoch(trigger_job, now=datetime.fromtimestamp(due - 1, timezone.utc), lookback_days=lookback_days)
        if due is None:
            return False
    if as_of is None:
        return True
    if date_only and opened_on:
        return datetime.fromtimestamp(as_of, timezone.utc).date() < last_session_open_utc(opened_on, datetime.fromtimestamp(due, timezone.utc)).date()
    if date_only:
        expected = _last_session_on_or_before(datetime.fromtimestamp(due, get_user_tz()).date())
        return datetime.fromtimestamp(as_of, timezone.utc).date() < expected
    return as_of < due
