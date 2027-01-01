# GUI name: "Yahoo Outage". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""A declared Yahoo outage: when one starts and ends, what it says, and the repair of the account values stored meanwhile."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from constants import YAHOO_OUTAGE_AFTER_HOURS, YAHOO_OUTAGE_FAILED_CHECKS, YAHOO_OUTAGE_GOOD_CHECKS, YAHOO_OUTAGE_REPAIR_WAIT_DAYS
from data_sources.yahoo_transport import yahoo_rate_limited
from db import data_sources as store
from time_engine import fmt_stored_utc, parse_stored_utc

logger = logging.getLogger(__name__)

SOURCE = "yahoo"
NOTIFICATION_SOURCE = "yahoo_outage"
# One symbol of each group must have recent bars, so a fault of a single symbol never keeps an outage open.
_PROBE_GROUPS = (("SPY", "AAPL"), ("^FTSE", "HSBA.L"))
_PROBE_BAR_MAX_AGE_DAYS = 7

_failed_checks = 0


def current() -> Optional[dict]:
    """The open outage {source, started_at, declared_at, ...}, or None; None as well when it cannot be read, since pages and MCP answers ask."""
    try:
        return store.open_outage(SOURCE)
    except Exception as e:
        logger.warning("The Yahoo outage state could not be read: %s", e)
        return None


def too_few_prices() -> Optional[str]:
    """Why a market-wide calculation has too few current prices, as a sentence part; None outside an outage."""
    outage = current()
    return f"Yahoo Finance has not answered since {fmt_stored_utc(outage['started_at'])}, so too few stocks have current prices" if outage else None


def summary() -> Optional[dict]:
    """{since, text} of the open outage for the page strip and the MCP envelope."""
    outage = current()
    if outage is None:
        return None
    since = fmt_stored_utc(outage["started_at"])
    return {
        "since": outage["started_at"].replace(" ", "T") + "Z",
        "text": f"Yahoo Finance, the main data source, has not answered since {since}. Prices, fundamentals and the figures made from them can be old: check their dates. "
                "Prices from a backup source are used where one exists.",
    }


def _probe() -> Optional[bool]:
    """Whether Yahoo gives recent daily bars for London and New York; None while the rate-limit pause holds every call back."""
    from data_sources.yahoo_engine import yahoo_engine

    if yahoo_rate_limited():
        return None
    # force_refresh: a cached answer would count one good call as several.
    frames = yahoo_engine.get_price_history([t for group in _PROBE_GROUPS for t in group], period="5d", interval="1d", force_refresh=True)
    oldest = (datetime.now(timezone.utc) - timedelta(days=_PROBE_BAR_MAX_AGE_DAYS)).date()

    def recent(ticker: str) -> bool:
        frame = frames.get(ticker)
        closes = None if frame is None or "Close" not in frame.columns else frame["Close"].dropna()
        return closes is not None and not closes.empty and closes.index[-1].date() >= oldest

    return all(any(recent(ticker) for ticker in group) for group in _PROBE_GROUPS)


def _notify(message_type: str, text: str, level: str) -> None:
    from notifications.notification_engine import notify

    notify(NOTIFICATION_SOURCE, message_type, text, level=level)


def _check_open(outage: dict, now: datetime) -> str:
    answered = _probe()
    if answered is None:
        return "open"
    good = outage["good_checks"] + 1 if answered else 0
    if good < YAHOO_OUTAGE_GOOD_CHECKS:
        if good != outage["good_checks"]:
            store.update_outage(outage, good_checks=good)
        return "open"
    store.update_outage(outage, good_checks=good, ended_at=store.utc_stamp(now))
    _notify("Info", f"Yahoo Finance is back: the last {good} checks brought prices. The outage began {fmt_stored_utc(outage['started_at'])}. "
                    "The nightly jobs replace the old prices, then the account values of those days are calculated again.", "info")
    return "ended"


def _check_silent(now: datetime) -> str:
    global _failed_checks
    last = parse_stored_utc((store.get_state(SOURCE) or {}).get("last_success_at"))
    if last is None or now - last < timedelta(hours=YAHOO_OUTAGE_AFTER_HOURS):
        _failed_checks = 0
        return "ok"
    if (answered := _probe()) is None:
        return "silent"
    _failed_checks = 0 if answered else _failed_checks + 1
    if _failed_checks < YAHOO_OUTAGE_FAILED_CHECKS:
        return "ok" if answered else "silent"
    _failed_checks = 0
    if store.declare_outage(SOURCE, store.utc_stamp(last), store.utc_stamp(now)):
        _notify("Warning", f"Yahoo Finance, the main data source, has not answered since {fmt_stored_utc(store.utc_stamp(last))}. Prices and figures can be old until it returns; "
                           "every page says so. Prices from a backup source are used where one exists.", "warning")
    return "declared"


def _repair(now: datetime) -> None:
    """Marks the account histories for the next nightly rebuild once the holdings have their closes again: a rebuild before that would store the old prices as final."""
    from accounts.accounts_engine import rebuild_histories_since
    from data_sources import bar_fills
    from db.helpers import get_portfolio_tickers
    from markets.price_age import bars_behind

    for outage in store.unrepaired_outages(SOURCE):
        # A filled bar makes the price current, but the account values wait for Yahoo's own close.
        waiting = set(bars_behind()) | (set(get_portfolio_tickers()) & set(bar_fills.first_open_days()))
        if waiting and now - parse_stored_utc(outage["ended_at"]) < timedelta(days=YAHOO_OUTAGE_REPAIR_WAIT_DAYS):
            logger.info("Account values since the Yahoo outage of %s wait for the closes of %d holding(s).", outage["started_at"], len(waiting))
            return
        accounts = rebuild_histories_since(outage["started_at"][:10])
        store.update_outage(outage, repaired_at=store.utc_stamp(now))
        logger.info("Account values since the Yahoo outage of %s are calculated again by the next Account Value Snapshot (%d account(s)).", outage["started_at"], accounts)


def check() -> str:
    """One run of the Yahoo Outage Check. It asks Yahoo only while an outage is open or after YAHOO_OUTAGE_AFTER_HOURS without data."""
    now = datetime.now(timezone.utc)
    outage = store.open_outage(SOURCE)
    if outage is not None:
        return _check_open(outage, now)
    _repair(now)
    return _check_silent(now)
