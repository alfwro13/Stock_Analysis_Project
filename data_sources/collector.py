# GUI name: "Data Source Collector". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Fetches each US Portfolio/Watchlist ticker's finviz quote page once and stores its snapshot, analyst actions, insider trades and earnings events as point-in-time rows."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from constants import DATA_SOURCE_NOT_LISTED_RECHECK_DAYS, DATA_SOURCE_VERIFY_BARS
from data_sources import finviz
from data_sources.registry import market_of
from data_sources.symbol_checks import names_agree, prices_agree
from data_sources.types import Market
from db import data_source_stores as stores
from db import data_sources as store
from helpers.fundamentals_helpers import earnings_surprise
from time_engine import parse_stored_utc

logger = logging.getLogger(__name__)

SOURCE = finviz.SOURCE
_MILLION = 1e6


def collector_tickers() -> list[str]:
    """US Portfolio and Watchlist tickers finviz can be asked for, Portfolio first."""
    from db.helpers import get_portfolio_watchlist_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    ignored = ignored_tickers_set()
    out = []
    for ticker in get_portfolio_watchlist_tickers():
        if is_excluded_from_yahoo_fetch(ticker, ignored) or market_of(ticker) is not Market.US:
            continue
        try:
            finviz.check_symbol(ticker)
        except ValueError:
            continue
        out.append(ticker)
    return out


def _recently_not_listed(ticker: str, now: datetime) -> bool:
    row = store.get_symbol(ticker, SOURCE)
    if not row or row["status"] != "not_found":
        return False
    checked = parse_stored_utc(row["checked_at"])
    return checked is not None and now - checked < timedelta(days=DATA_SOURCE_NOT_LISTED_RECHECK_DAYS)


def verify_page(ticker: str, page: finviz.QuotePage) -> str:
    """finviz uses Yahoo's US symbols as written, so its symbol check runs on the page itself: company name and recent closes against the local data."""
    from db.helpers import get_company_names
    from helpers.price_history_helpers import load_daily_close

    if not names_agree(page.snapshot.get("Company"), get_company_names([ticker]).get(ticker)):
        return "name_mismatch"
    if page.bars is None or page.bars.empty:
        return "unchecked"
    verdict = prices_agree(page.bars["Close"].dropna().tail(DATA_SOURCE_VERIFY_BARS), load_daily_close(ticker, read_only=True))
    return "verified" if verdict else ("price_mismatch" if verdict is False else "unchecked")


def _analyst_rows(page: finviz.QuotePage) -> list[tuple]:
    return [(r["date"], r["firm"], r["action"], r["rating_from"], r["rating_to"], r["target_from"], r["target_to"])
            for r in page.ratings if r["date"] and r["firm"] and r["action"]]


def _filed_at(epoch: Optional[float]) -> Optional[str]:
    return store.utc_stamp(datetime.fromtimestamp(epoch, timezone.utc)) if epoch is not None else None


def _insider_rows(page: finviz.QuotePage) -> list[tuple]:
    return [(r["date"], r["insider"], r["transaction"], r["shares"], r["relationship"], r["cost"], r["value"],
             r["shares_total"], _filed_at(r["filed_at"]), r["filing_url"])
            for r in page.insider if r["date"] and r["insider"] and r["transaction"] and r["shares"] is not None]


def _millions(value: Optional[float]) -> Optional[float]:
    return value * _MILLION if value is not None else None


def _earnings_rows(page: finviz.QuotePage) -> list[tuple]:
    """finviz prints the BMO/AMC tag only for the report its snapshot names; sales come in USD millions (ADRs converted to USD)."""
    timed_date, timing = page.snapshot.get("Earnings"), page.snapshot.get("Earnings Timing")
    return [(e["date"], timing if e["date"] == timed_date else None, e["fiscal_period"], e["fiscal_end_date"],
             e["eps_estimate"], e["eps_actual"], earnings_surprise(e["eps_actual"], e["eps_estimate"]),
             _millions(e["sales_estimate"]), _millions(e["sales_actual"]), "USD")
            for e in page.earnings]


def _as_of_date(page: finviz.QuotePage) -> str:
    """The session the page describes: its newest daily bar."""
    if page.bars is not None and not page.bars.empty:
        return page.bars.index[-1].date().isoformat()
    return datetime.fromtimestamp(page.fetched_at, timezone.utc).date().isoformat()


def _empty_counts() -> dict:
    return {"tickers": 0, "stored": 0, "not_listed": 0, "skipped_not_listed": 0, "unverified": 0, "failed": 0,
            "snapshots": 0, "analyst_actions": 0, "insider_transactions": 0, "earnings_events": 0, "stopped": None}


def collect_ticker(ticker: str, counts: dict, now: datetime) -> None:
    page = finviz.quote_page(ticker)
    stamp = store.utc_stamp(now)
    if page is None:
        counts["failed"] += 1
        return
    if not page.found:
        store.save_symbol(ticker, SOURCE, None, None, "not_found", stamp)
        counts["not_listed"] += 1
        return
    status = verify_page(ticker, page)
    store.save_symbol(ticker, SOURCE, page.ticker, "USD", status, stamp)
    if status != "verified":
        counts["unverified"] += 1
        logger.info("Data Source Collector: finviz page for %s not stored (%s)", ticker, status)
        return
    new = stores.save_page(ticker, SOURCE, _as_of_date(page), stamp, page.snapshot,
                           _analyst_rows(page), _insider_rows(page), _earnings_rows(page))
    counts["stored"] += 1
    counts["snapshots"] += int(new["snapshot"])
    for key in ("analyst_actions", "insider_transactions", "earnings_events"):
        counts[key] += new[key]


_UNAVAILABLE_TEXT = {
    "disabled": "Finviz is switched off in Settings → Data Sources",
    "cooling down": "Finviz refused requests and is cooling down",
}


def unavailable() -> Optional[str]:
    """Why the collector cannot fetch now (finviz switched off or cooling down), as a fixed sentence; None when it can."""
    reason = finviz.ADAPTER.unavailable()
    return _UNAVAILABLE_TEXT.get(reason, reason) if reason else None


def run_collector(tickers: Optional[list[str]] = None) -> dict:
    """One pass over the US Portfolio/Watchlist on a job thread (finviz pacing is several seconds per page); stops when finviz is off or starts a cooldown."""
    counts = _empty_counts()
    reason = unavailable()
    if reason:
        counts["stopped"] = reason
        return counts
    tickers = collector_tickers() if tickers is None else tickers
    counts["tickers"] = len(tickers)
    for ticker in tickers:
        now = datetime.now(timezone.utc)
        if _recently_not_listed(ticker, now):
            counts["skipped_not_listed"] += 1
            continue
        reason = unavailable()
        if reason:
            counts["stopped"] = reason
            break
        collect_ticker(ticker, counts, now)
    return counts


def summary(counts: dict) -> str:
    if counts["tickers"] == 0 and counts["stopped"]:
        return f"Data Source Collector did not run: {counts['stopped']}."
    text = (f"Data Source Collector: {counts['stored']} of {counts['tickers']} finviz pages stored "
            f"({counts['snapshots']} new snapshots, {counts['analyst_actions']} analyst actions, "
            f"{counts['insider_transactions']} insider trades, {counts['earnings_events']} earnings events)")
    extras = [f"{counts[k]} {label}" for k, label in (
        ("not_listed", "not listed on finviz"), ("skipped_not_listed", "skipped (not listed, re-checked weekly)"),
        ("unverified", "not matching the local name or prices"), ("failed", "failed")) if counts[k]]
    if extras:
        text += "; " + ", ".join(extras)
    if counts["stopped"]:
        text += f"; stopped early: {counts['stopped']}"
    return text + "."
