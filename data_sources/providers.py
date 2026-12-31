# GUI name: "Data Providers & Connectors" (System Diagnostics).
import json
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from xml.etree.ElementTree import ParseError

import requests

from constants import DATA_SOURCE_FAILURES_TO_ALERT, YAHOO_FAILURES_TO_ALERT
from data_sources import health
from data_sources.gate import ProviderGate
from db import data_sources as store
from helpers.outbound_fetch_helpers import FetchRefused
from time_engine import fmt_stored_utc, parse_stored_utc

logger = logging.getLogger(__name__)

DATA = "data"
CONNECTOR = "connector"
WATCHED_INTERFACE = "system"
_NO_CALLS = {"calls": 0, "ok": 0, "rate_limited": 0, "failed": 0, "rows": 0}
_WARNING_STATES = (("outage", "outage"), (health.FORMAT, "format changed"), (health.LAYOUT, "format changed"), (health.FAILING, "failing"), (health.OVERDUE, "overdue"))


def _scheduled(job: str, default: bool = True) -> Callable[[dict], Optional[str]]:
    return lambda config: None if (config.get("SCHEDULING", {}).get(job) or {}).get("ENABLED", default) else "disabled"


def _fred_off(config: dict) -> Optional[str]:
    return _scheduled("MACRO_ENGINE")(config) or (None if os.environ.get("FRED_API_KEY", "").strip() else "no API key")


def _fear_greed_off(config: dict) -> Optional[str]:
    return None if (config.get("NOTIFICATIONS", {}).get("MARKET_SENTIMENT") or {}).get("ENABLED") else "disabled"


def _talk_off(config: dict) -> Optional[str]:
    from notifications.nextcloud_talk import is_configured
    return None if is_configured(config) else "not configured"


@dataclass(frozen=True)
class Provider:
    """`max_age_days` is how long the provider may go without a success before it is overdue (None: called on demand, or another alert already covers it); `own_alerts` marks one whose own engine already warns."""
    label: str
    supplies: str
    called: str
    max_age_days: Optional[int] = None
    group: str = DATA
    off: Callable[[dict], Optional[str]] = lambda config: None
    own_alerts: bool = False
    failures_to_alert: int = DATA_SOURCE_FAILURES_TO_ALERT


ADAPTER_PROVIDERS = {
    "yahoo": Provider("Yahoo Finance", "Prices, fundamentals, news and earnings", "all day", 3, failures_to_alert=YAHOO_FAILURES_TO_ALERT),
    "yahooaccount": Provider("Yahoo Finance (signed in)", "What Yahoo gives only to a signed-in visitor, such as futures charts", "on demand", failures_to_alert=YAHOO_FAILURES_TO_ALERT),
    "lsedata": Provider("LSE Data (London Strategic Edge)", "UK prices, statements and calendars", "daily", 5),
    "finviz": Provider("Finviz", "US fundamentals, news, insider and analyst data", "daily", 5),
}
WATCHED_PROVIDERS = {
    "fred": Provider("FRED", "US economic data, Treasury yields and ICE BofA credit spreads", "weekly, and on release days", 9, off=_fred_off),
    "boe": Provider("Bank of England", "UK interest rates and gilt yields", "daily", 9),
    "ons": Provider("Office for National Statistics", "UK economic data", "weekly, and on release days", 9, off=_scheduled("MACRO_ENGINE")),
    "financial_times": Provider("Financial Times", "UK 10-year gilt yield", "during market hours", 6),
    "economic_calendar": Provider("Economic Calendar Feed", "Dates and forecasts of economic releases", "daily", 3, off=_scheduled("MACRO_ENGINE")),
    "treasury_direct": Provider("TreasuryDirect", "US Treasury auction results; a feed that goes quiet is reported by the Sovereign Debt Auction Monitor", "weekdays", off=_scheduled("MACRO_AUCTIONS")),
    "cnn_fear_greed": Provider("CNN Fear & Greed", "Fear & Greed Index", "weekdays", 5, off=_fear_greed_off),
    "wikipedia": Provider("Wikipedia", "S&P 500 and FTSE 100 members", "weekly", 9, off=_scheduled("SYNC_INDICES")),
    "nasdaq_trader": Provider("Nasdaq Trader", "List of US shares", "weekly", 9, off=_scheduled("UNIVERSE_ENGINE", False)),
    "freetrade": Provider("Freetrade", "Shares available on Freetrade", "weekdays", 5, off=_scheduled("FREETRADE_SYNC", False)),
    "nextcloud_talk": Provider("Nextcloud Talk", "Sends notifications; a failed send is reported by its own in-app warning", "on demand", group=CONNECTOR, off=_talk_off, own_alerts=True),
    "ghostfolio": Provider("Ghostfolio", "Holdings from a Ghostfolio server", "on demand", group=CONNECTOR,
                           off=lambda config: None if config.get("GHOSTFOLIO_ENABLED") else "disabled"),
    "huggingface": Provider("HuggingFace", "Download of the FinBERT news model, and the token test", "on demand", group=CONNECTOR),
}
GOOGLE = "google_news"
GOOGLE_PROVIDER = Provider("Google News", "News headlines; refusals are reported by the Google News Fetcher", "weekdays", 5, off=_scheduled("GFETCHER", False), own_alerts=True)

PROVIDERS = {**ADAPTER_PROVIDERS, GOOGLE: GOOGLE_PROVIDER, **WATCHED_PROVIDERS}
_GATES = {source: ProviderGate(source, cooldown_seconds=0.0, persist_cooldown=True) for source in WATCHED_PROVIDERS}


class WatchedCall:
    """The outcome of one call to a provider. Problem texts hold an HTTP status, an exception class or a fixed phrase, never exception text: request URLs carry keys, tokens and private hosts."""

    def __init__(self) -> None:
        self.status = "ok"
        self.problem: Optional[str] = None
        self.format_changed = False
        self._answered = False

    def failed(self, problem: str) -> None:
        self.status, self.problem = "failed", problem

    def bad_format(self, problem: str) -> None:
        self.failed(problem)
        self.format_changed = True

    def answered(self, error: requests.HTTPError, *statuses: int) -> None:
        """Marks an HTTP error with one of these statuses as an answer about the one thing asked for, not a fault of the provider."""
        self._answered = getattr(error.response, "status_code", None) in statuses

    def raised(self, error: Exception) -> None:
        if self.problem or self._answered:
            return
        http_status = getattr(getattr(error, "response", None), "status_code", None)
        name = type(error).__name__
        if isinstance(http_status, int) and http_status >= 400:
            self.failed(f"HTTP {http_status}")
            if http_status == 429:
                self.status = "rate_limited"
        elif isinstance(error, (json.JSONDecodeError, requests.exceptions.JSONDecodeError)):
            self.bad_format("the answer is not JSON")
        elif isinstance(error, (requests.RequestException, FetchRefused, OSError)):
            self.failed(name)
        elif isinstance(error, (ValueError, LookupError, TypeError, AttributeError, ParseError)):
            self.bad_format(f"the answer could not be read ({name})")
        else:
            self.failed(name)


@contextmanager
def watch(source: str, dataset: Optional[str] = None):
    """Records one call to a provider: wrap the request and the first look at the answer's shape, not the processing after it."""
    call = WatchedCall()
    try:
        yield call
    except Exception as e:
        call.raised(e)
        raise
    finally:
        _GATES[source].record_call(WATCHED_INTERFACE, call.status, dataset=dataset, problem=call.problem, format_changed=call.format_changed)


def record(source: str, problem: Optional[str]) -> None:
    """Records a call whose outcome the caller already worked out; None means it succeeded."""
    _GATES[source].record_call(WATCHED_INTERFACE, "failed" if problem else "ok", problem=problem)


def _google_facts(since: datetime) -> tuple[dict, dict]:
    from news.gfetcher import store as google
    totals = dict(_NO_CALLS)
    for row in google.request_counts_since(since):
        totals["calls"] += row["n"]
        totals["ok" if row["outcome"] == "ok" else "failed" if row["outcome"] in ("error", "unreachable") else "rate_limited"] += row["n"]
    states = google.get_states().values()
    newest = max((s.last_success_at for s in states if s.last_success_at), default=None)
    paused = [s.cooldown_until for s in states]
    # One refused route leaves the other working, so the provider pauses only while every route does.
    until = min(paused) if paused and all(paused) else None
    return totals, {"last_success_at": store.utc_stamp(newest) if newest else None, "cooldown_until": store.utc_stamp(until) if until else None}


def _state_text(off: Optional[str], cooling: bool, warnings: set, streak: int, own_alerts: bool, seen: bool) -> str:
    if off:
        return off
    if cooling:
        return "cooling down"
    for kind, text in _WARNING_STATES:
        if kind in warnings:
            return text
    if own_alerts and streak:
        return "failing"
    return "ok" if seen else "no calls yet"


def provider_status() -> list:
    """One row per external provider for System Diagnostics; never fetches."""
    from config import load_config
    from data_sources import outage
    from data_sources.registry import ADAPTERS

    config = load_config()
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    totals, states = store.totals_since(since), store.all_states()
    totals[GOOGLE], states[GOOGLE] = _google_facts(since)
    episodes = store.health_alerts(health.NOTIFICATION_SOURCE)
    rows = []
    for source, provider in PROVIDERS.items():
        state = states.get(source) or {}
        until = parse_stored_utc(state.get("cooldown_until"))
        cooling = until is not None and until > now
        warnings = {kind.split(":")[0] for episode_source, kind in episodes if episode_source == source}
        if source == outage.SOURCE and outage.current():
            warnings.add("outage")
        off = ADAPTERS[source].unavailable() if source in ADAPTERS else provider.off(config)
        seen = bool(state.get("last_success_at") or state.get("last_failure_at"))
        rows.append({
            "source": source,
            "label": provider.label,
            "group": provider.group,
            "supplies": provider.supplies,
            "called": provider.called,
            "state": _state_text(off, cooling, warnings, state.get("consecutive_failures") or 0, provider.own_alerts, seen),
            "last_success": fmt_stored_utc(state.get("last_success_at")),
            "last_24h": totals.get(source, dict(_NO_CALLS)),
            "last_problem": state.get("last_failure"),
            "last_problem_at": fmt_stored_utc(state.get("last_failure_at")),
            "cooldown_until": fmt_stored_utc(state.get("cooldown_until")) if cooling else None,
        })
    return rows


def check_overdue() -> list:
    """Warns once about each scheduled provider whose last success is older than its normal interval allows, which a count of failed calls cannot show when its job stopped calling. A provider without a first success is left out."""
    from config import load_config
    from data_sources.registry import ADAPTERS

    config = load_config()
    now = datetime.now(timezone.utc)
    states = store.all_states()
    states[GOOGLE] = _google_facts(now)[1]
    overdue = []
    for source, provider in PROVIDERS.items():
        last = parse_stored_utc((states.get(source) or {}).get("last_success_at"))
        off = ADAPTERS[source].unavailable() if source in ADAPTERS else provider.off(config)
        if provider.max_age_days is None or last is None or off:
            continue
        if now - last > timedelta(days=provider.max_age_days):
            overdue.append(source)
            health.report(source, health.OVERDUE, f"{provider.label} has not answered a call since {fmt_stored_utc(store.utc_stamp(last))}. "
                                                  f"It is normally called {provider.called}: check its job in the Workflow Monitor.")
        else:
            # A success in a child process, or one recorded outside the gate (Google News), closes the warning here.
            health.recovered(source, (health.OVERDUE,), stored=True)
    return overdue
