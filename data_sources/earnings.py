"""Upcoming earnings dates and reported EPS/revenue: collected into earnings_events by the Data Source Collector (and by MCP research for a London ticker), read by both stock_signals writers through next_earnings()."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from constants import DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS
from data_sources import finviz, lsedata
from data_sources.registry import NEXT_EARNINGS_ORDER, market_of
from data_sources.types import Fetched
from db import data_source_stores as stores
from db import data_sources as store
from helpers.fundamentals_helpers import earnings_surprise
from time_engine import parse_stored_utc
from utils import cached_fundamentals_extra, next_earnings_iso_date, upcoming_iso_date, utc_today_iso

YAHOO = "yahoo"
TIMING_TEXT = {"BMO": "before the open", "AMC": "after the close"}


def eps_text(value: Optional[float], currency: Optional[str] = None) -> str:
    """An EPS figure as the Earnings alert and Stock Detail show it; a dash when the source has none."""
    if value is None:
        return "\u2014"
    return f"{value:,.2f} {currency}" if currency else f"{value:,.2f}"


def next_earnings(ticker: str, info: dict) -> Fetched:
    """stock_signals.next_earnings_date: the first upcoming date in NEXT_EARNINGS_ORDER from Yahoo's info dict and the stored rows (never a fetch: Refresh Values runs the writers on request); with none upcoming, Yahoo's last report date (the Post-Earnings notice reads it) or None."""
    now = datetime.now(timezone.utc)
    yahoo_date = next_earnings_iso_date(info)
    yahoo = Fetched(value=yahoo_date, source=YAHOO, fetched_at=now.timestamp())
    order = NEXT_EARNINGS_ORDER[market_of(ticker)]
    stored: dict = {}
    if any(source != YAHOO for source in order):
        seen_since = store.utc_stamp(now - timedelta(days=DATA_SOURCE_UPCOMING_EARNINGS_MAX_AGE_DAYS))
        stored = stores.upcoming_earnings(ticker, utc_today_iso(), seen_since)
    for source in order:
        if source == YAHOO:
            if upcoming_iso_date(yahoo_date):
                return yahoo
        elif source in stored:
            report_date, fetched_at = stored[source]
            seen = parse_stored_utc(fetched_at)
            return Fetched(value=report_date, source=source, fetched_at=seen.timestamp() if seen else now.timestamp())
    return yahoo


def next_earnings_is_estimate(chosen: Fetched, info: dict) -> Optional[int]:
    """stock_signals.next_earnings_is_estimate for the date next_earnings() chose: Yahoo's own flag (1 estimate, 0 not), or None when the date is another source's, is a past report or Yahoo gives no flag."""
    flag = info.get("isEarningsDateEstimate")
    if chosen.source != YAHOO or not upcoming_iso_date(chosen.value) or not isinstance(flag, bool):
        return None
    return int(flag)


def collect_finviz_calendar(now: datetime) -> Optional[int]:
    """finviz's earnings calendar for the whole US market into earnings_events; the number of dates it listed, or None when the fetch failed."""
    rows = finviz.earnings_calendar()
    if rows is None:
        return None
    stores.save_earnings_calendar(finviz.SOURCE, store.utc_stamp(now), [(r["ticker"], r["date"], r["timing"]) for r in rows])
    return len(rows)


def collect_lsedata_earnings(ticker: str, now: datetime) -> Optional[int]:
    """One ticker's LSE Data earnings events into earnings_events, in the reporting currency Yahoo names (NULL when unknown); the number of new reports, or None when the call failed."""
    events = lsedata.ADAPTER.earnings_calendar(ticker)
    if events is None:
        return None
    currency = (cached_fundamentals_extra(ticker) or {}).get("financial_currency")
    rows = [(e["date"], None, None, None, e["eps_est"], e["eps_act"], earnings_surprise(e["eps_act"], e["eps_est"]),
             e["rev_est"], e["rev_act"], currency) for e in events]
    return stores.save_earnings_events(ticker, lsedata.SOURCE, store.utc_stamp(now), rows)


def lsedata_unavailable() -> Optional[str]:
    return lsedata.ADAPTER.unavailable()


def research_uk_earnings(ticker: str) -> None:
    """MCP research of a London ticker exports its LSE Data earnings calendar first, so Refresh Values can fall back to it (one call per ticker, within the research limits); skipped while LSE Data is unavailable."""
    if ticker.upper().endswith(".L") and not lsedata_unavailable():
        collect_lsedata_earnings(ticker, datetime.now(timezone.utc))

