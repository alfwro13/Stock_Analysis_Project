import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from constants import DATA_SOURCE_API_KEY_ENV, DATA_SOURCE_LAYOUT_FAILURES_TO_ALERT, DATA_SOURCE_LIMIT_MAX, DATA_SOURCE_LIMIT_RANGES
from db import data_sources as store

logger = logging.getLogger(__name__)

NOTIFICATION_SOURCE = "data_source_health"
COOLDOWN = "cooldown"
KEY_REFUSED = "key_refused"
LAYOUT = "layout"
FAILING = "failing"
FORMAT = "format"
OVERDUE = "overdue"
SUCCESS_CLEARS = (COOLDOWN, KEY_REFUSED)

_lock = threading.Lock()
_open: Optional[set] = None
_parse_failures: dict = {}
_redirects: dict = {}
# A slow Talk server holds only this thread, not a fetch or the gate's writer; one worker keeps a warning before its recovery notice.
_notices = ThreadPoolExecutor(max_workers=1, thread_name_prefix="data-source-notice")


def _load_open_episodes() -> None:
    """Read once per process, and never under _lock: while the database is locked, every other provider call would wait for this read. A child process opens and closes episodes too, so report() and recovered(stored=True) rely on the stored rows."""
    global _open
    if _open is not None:
        return
    try:
        stored = set(store.health_alerts(NOTIFICATION_SOURCE))
    except Exception as e:
        logger.warning("Could not read open Data Source Health warnings: %s", e)
        return
    with _lock:
        if _open is None:
            _open = stored


def _deliver(message_type: str, text: str, job_id: Optional[str]) -> None:
    try:
        from notifications.notification_engine import notify, set_job_source

        # The job source is per thread, and the Talk call is recorded under it.
        set_job_source(job_id)
        notify(NOTIFICATION_SOURCE, message_type, text)
    except Exception as e:
        logger.warning("Could not send a Data Source Health notice: %s", type(e).__name__)


def _send(message_type: str, text: str) -> None:
    from notifications.notification_engine import current_job_source

    job_id = current_job_source()
    try:
        _notices.submit(_deliver, message_type, text, job_id)
    except RuntimeError:
        # The pool takes no work once the interpreter is exiting, and the episode is already stored as reported.
        _deliver(message_type, text, job_id)


def _in_outage(source: str) -> bool:
    """A declared Yahoo outage has its own two notices."""
    from data_sources import outage
    return source == outage.SOURCE and outage.current() is not None


def report(source: str, kind: str, text: str) -> None:
    """Warns once per problem episode; the episode stays open until the source's next success (never closed by a day rollover)."""
    if _in_outage(source):
        return
    _load_open_episodes()
    with _lock:
        if _open is not None:
            _open.add((source, kind))
    now = datetime.now(timezone.utc)
    try:
        if not store.latch_health_alert(NOTIFICATION_SOURCE, source, kind, store.utc_stamp(now)):
            return
    except Exception as e:
        logger.warning("Could not store the %s %s warning: %s", source, kind, e)
        return
    _send("Warning", text)


def _label(source: str) -> str:
    from data_sources.providers import PROVIDERS
    return PROVIDERS[source].label if source in PROVIDERS else source


def recovered(source: str, kinds: Iterable[str] = SUCCESS_CLEARS, *, stored: bool = False, notice: bool = True, subject: Optional[str] = None) -> None:
    """Closes the source's open episodes of these kinds and says once that it answers again; called on every successful call, so it returns at once when this process knows of none. `stored` looks in the table as well, for an episode another process opened."""
    _load_open_episodes()
    with _lock:
        episodes = _open if _open is not None else set()
        closing = list(kinds) if stored else [kind for kind in kinds if (source, kind) in episodes]
        if not closing:
            return
        for kind in closing:
            episodes.discard((source, kind))
    try:
        closed = store.clear_health_alerts(NOTIFICATION_SOURCE, source, closing)
    except Exception as e:
        logger.warning("Could not clear the %s health warnings: %s", source, e)
        return
    if closed and notice and not _in_outage(source):
        _send("Info", f"{subject or _label(source)} is answering normally again.")


def call_stored(source: str, status: str, dataset: Optional[str], before: int, after: int, problem: Optional[str], format_changed: bool) -> None:
    """Runs on the gate's writer thread after each stored call, with the source's failure streak before and after it."""
    from data_sources.providers import PROVIDERS, WATCHED_PROVIDERS
    provider = PROVIDERS.get(source)
    if provider is None or provider.own_alerts:
        return
    # One episode per dataset: a provider's other datasets keep answering, and their successes must not close and reopen it on every run.
    format_kind = f"{FORMAT}:{dataset}" if dataset else FORMAT
    subject = f"{provider.label} ({dataset})" if dataset else provider.label
    if status == "ok":
        recovered(source, (FAILING, OVERDUE), stored=before > 0)
        if source in WATCHED_PROVIDERS:
            recovered(source, (format_kind,), stored=True, subject=subject)
    elif format_changed:
        report(source, format_kind, f"{subject} answered in an unexpected format: {problem}. The provider may have changed its data; this data is not updated until it answers normally or the app is adjusted. Supplies: {provider.supplies}.")
    elif problem and after >= provider.failures_to_alert:
        report(source, FAILING, f"{provider.label} failed {after} calls in a row (last problem: {problem}). Stored data is kept meanwhile. Supplies: {provider.supplies}.")


def parse_failed(source: str, label: str) -> None:
    with _lock:
        _parse_failures[source] = _parse_failures.get(source, 0) + 1
        failures = _parse_failures[source]
    if failures >= DATA_SOURCE_LAYOUT_FAILURES_TO_ALERT:
        report(source, LAYOUT, f"{label} pages failed to parse {failures} times in a row: the site may have changed its page layout, "
                               f"and {label} data fails until the parser is updated.")


def redirected(source: str, label: str) -> None:
    """One redirected page is usually a single moved or renamed listing; a run of them means the site's addresses changed."""
    with _lock:
        _redirects[source] = _redirects.get(source, 0) + 1
        redirects = _redirects[source]
    if redirects >= DATA_SOURCE_LAYOUT_FAILURES_TO_ALERT:
        report(source, LAYOUT, f"{label} redirected {redirects} requests in a row: its page addresses may have changed, and {label} data fails until the adapter is updated.")


def answered(source: str) -> None:
    with _lock:
        _redirects[source] = 0


def parse_ok(source: str) -> None:
    with _lock:
        _parse_failures[source] = 0
    recovered(source, (LAYOUT,))


def _limit_ranges(source: str, settings: dict) -> dict:
    ranges = DATA_SOURCE_LIMIT_RANGES.get(source, {})
    return {key: list(ranges.get(key, (0, DATA_SOURCE_LIMIT_MAX))) for key, value in settings.items() if key != "enabled"}


def source_status() -> list:
    """One row per source for Settings → Data Sources and System Diagnostics: switch, limits, key state (never the key), health, the last 24 hours' calls and today's rows."""
    import os

    import time_engine
    from config import load_config
    from data_sources import registry, yahoo_account
    from data_sources.yahoo_transport import GATE as YAHOO_GATE
    from utils import utc_today_iso

    settings = load_config()["DATA_SOURCES"]
    states = store.all_states()
    episodes = set(store.health_alerts(NOTIFICATION_SOURCE))
    now = datetime.now(timezone.utc)
    last_24h = store.totals_since(now - timedelta(hours=24))
    rows = []
    for source, adapter in registry.ADAPTERS.items():
        state = states.get(source) or {}
        cooldown_until = time_engine.parse_stored_utc(state.get("cooldown_until"))
        cooling = cooldown_until is not None and cooldown_until > now
        problem = adapter.unavailable() or ("cooling down" if source == "yahoo" and YAHOO_GATE.cooling else None)
        source_settings = settings.get(source)
        env_name = DATA_SOURCE_API_KEY_ENV.get(source)
        rows.append({
            "source": source,
            "label": adapter.label,
            "settings": dict(source_settings) if source_settings else None,
            "limit_ranges": _limit_ranges(source, source_settings) if source_settings else None,
            "needs_key": env_name is not None,
            "key_set": bool(os.environ.get(env_name, "").strip()) if env_name else None,
            "state": problem or ("outage" if _in_outage(source) else "ok"),
            "cooldown_until": time_engine.fmt_stored_utc(state.get("cooldown_until")) if cooling else None,
            "cooldown_reason": state.get("reason") if cooling else None,
            "last_success": time_engine.fmt_stored_utc(state.get("last_success_at")),
            "key_refused_at": time_engine.fmt_stored_utc(state.get("auth_failed_at")),
            "last_24h": last_24h.get(source, {"calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0}),
            "requests_today": yahoo_account.requests_today() if source == yahoo_account.SOURCE else None,
            "rows_today": store.rows_used(source, utc_today_iso()),
            "warnings": sorted(kind for episode_source, kind in episodes if episode_source == source),
        })
    return rows
