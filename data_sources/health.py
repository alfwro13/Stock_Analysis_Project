import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from constants import DATA_SOURCE_API_KEY_ENV, DATA_SOURCE_LAYOUT_FAILURES_TO_ALERT, DATA_SOURCE_LIMIT_MAX, DATA_SOURCE_LIMIT_RANGES
from db import data_sources as store

logger = logging.getLogger(__name__)

NOTIFICATION_SOURCE = "data_source_health"
COOLDOWN = "cooldown"
KEY_REFUSED = "key_refused"
LAYOUT = "layout"
SUCCESS_CLEARS = (COOLDOWN, KEY_REFUSED)

_lock = threading.Lock()
_open: Optional[set] = None
_parse_failures: dict = {}
_redirects: dict = {}


def _open_episodes() -> set:
    """Read once per process under _lock; episodes opened by another process later are caught by the INSERT OR IGNORE latch in report()."""
    global _open
    if _open is None:
        try:
            _open = set(store.health_alerts(NOTIFICATION_SOURCE))
        except Exception as e:
            logger.warning("Could not read open Data Source Health warnings: %s", e)
            return set()
    return _open


def report(source: str, kind: str, text: str) -> None:
    """Warns once per problem episode; the episode stays open until the source's next success (never closed by a day rollover)."""
    with _lock:
        episodes = _open_episodes()
        if (source, kind) in episodes:
            return
        episodes.add((source, kind))
    now = datetime.now(timezone.utc)
    try:
        if not store.latch_health_alert(NOTIFICATION_SOURCE, source, kind, store.utc_stamp(now)):
            return
    except Exception as e:
        logger.warning("Could not store the %s %s warning: %s", source, kind, e)
        return
    from notifications.notification_engine import notify
    notify(NOTIFICATION_SOURCE, "Warning", text)


def recovered(source: str, kinds: Iterable[str] = SUCCESS_CLEARS) -> None:
    """Closes the source's open episodes of these kinds; called on every successful call, so it returns at once when none is open."""
    with _lock:
        episodes = _open_episodes()
        closing = [kind for kind in kinds if (source, kind) in episodes]
        if not closing:
            return
        for kind in closing:
            episodes.discard((source, kind))
    try:
        store.clear_health_alerts(NOTIFICATION_SOURCE, source, closing)
    except Exception as e:
        logger.warning("Could not clear the %s health warnings: %s", source, e)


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
    from data_sources import registry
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
            "state": problem or "ok",
            "cooldown_until": time_engine.fmt_stored_utc(state.get("cooldown_until")) if cooling else None,
            "cooldown_reason": state.get("reason") if cooling else None,
            "last_success": time_engine.fmt_stored_utc(state.get("last_success_at")),
            "key_refused_at": time_engine.fmt_stored_utc(state.get("auth_failed_at")),
            "last_24h": last_24h.get(source, {"calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0}),
            "rows_today": store.rows_used(source, utc_today_iso()),
            "warnings": sorted(kind for episode_source, kind in episodes if episode_source == source),
        })
    return rows
