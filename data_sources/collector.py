# GUI name: "Data Source Collector". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""Fetches each US Portfolio/Watchlist ticker's finviz quote page once and stores its snapshot, analyst actions, insider trades and earnings events as point-in-time rows; then finviz's market-wide earnings calendar and insider lists (the kinds FINVIZ_INSIDER_FEED switches on), the LSE Data symbols of UK Portfolio/Watchlist tickers (verified weekly) and each UK and US Portfolio/Watchlist ticker's LSE Data earnings events, the UK ones' dividends and, monthly, annual statements. Sessions Yahoo has no daily bar for are filled from the page (US) or from LSE Data's candles (UK). Last, Yahoo's rating counts and quarterly EPS of every Portfolio/Watchlist share."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from config import load_config
from constants import DATA_SOURCE_BAR_OVERLAP_DAYS, DATA_SOURCE_BAR_SETTLE_MINUTES, DATA_SOURCE_NOT_LISTED_RECHECK_DAYS, DATA_SOURCE_SYMBOL_RECHECK_DAYS, DATA_SOURCE_VERIFY_BARS
from data_sources import analyst, bar_fills, dividends, earnings, finviz, lsedata, outage, outage_fill, statements, yields
from data_sources.registry import DAILY_BARS_ORDER, market_of
from data_sources.splice import iso_days, yahoo_bars
from data_sources.symbol_checks import names_agree, prices_agree, redirect_recent
from data_sources.types import Dataset, Market
from db import data_source_stores as stores
from db import data_sources as store
from helpers.fundamentals_helpers import earnings_surprise
from time_engine import last_settled_session_close_utc, parse_stored_utc, session_close_utc

logger = logging.getLogger(__name__)

SOURCE = finviz.SOURCE
_MILLION = 1e6


def _portfolio_watchlist(markets: tuple) -> list[str]:
    from db.helpers import get_portfolio_watchlist_tickers
    from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

    ignored = ignored_tickers_set()
    return [t for t in get_portfolio_watchlist_tickers() if not is_excluded_from_yahoo_fetch(t, ignored) and market_of(t) in markets]


def lsedata_tickers() -> list[str]:
    """UK and US Portfolio and Watchlist tickers, Portfolio first; LSE Data's reference collections take Yahoo's spellings."""
    return _portfolio_watchlist((Market.UK, Market.US))


def collector_tickers() -> list[str]:
    """US Portfolio and Watchlist tickers finviz can be asked for, Portfolio first."""
    out = []
    for ticker in _portfolio_watchlist((Market.US,)):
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


def _stored_history(ticker: str) -> Optional[pd.DataFrame]:
    from data_engine import load_or_fetch_daily_history

    history = load_or_fetch_daily_history(ticker, read_only=True)
    return None if history is None or history.empty else history


def verify_page(ticker: str, page: finviz.QuotePage) -> str:
    """finviz uses Yahoo's US symbols as written, so its symbol check runs on the page itself: company name and recent closes against the bars Yahoo supplied (never against the source's own fills)."""
    from db.helpers import get_company_names

    if not names_agree(page.snapshot.get("Company"), get_company_names([ticker]).get(ticker)):
        return "name_mismatch"
    if page.bars is None or page.bars.empty:
        return "unchecked"
    stored = _stored_history(ticker)
    yahoo = yahoo_bars(stored, bar_fills.open_fills(ticker))["Close"].dropna() if stored is not None else None
    closes = page.bars["Close"].dropna()
    if yahoo is not None and not yahoo.empty:
        closes = closes[iso_days(closes.to_frame()) <= iso_days(yahoo.to_frame())[-1]]
    verdict = prices_agree(closes.tail(DATA_SOURCE_VERIFY_BARS), yahoo)
    return "verified" if verdict else ("price_mismatch" if verdict is False else "unchecked")


def _analyst_rows(page: finviz.QuotePage) -> list[tuple]:
    return [(r["date"], r["firm"], r["action"], r["rating_from"], r["rating_to"], r["target_from"], r["target_to"])
            for r in page.ratings if r["date"] and r["firm"] and r["action"]]


def _filed_at(epoch: Optional[float]) -> Optional[str]:
    return store.utc_stamp(datetime.fromtimestamp(epoch, timezone.utc)) if epoch is not None else None


def _insider_row(r: dict) -> tuple:
    return (r["date"], r["insider"], r["transaction"], r["shares"], r["relationship"], r["cost"], r["value"],
            r["shares_total"], _filed_at(r["filed_at"]), r["filing_url"])


def _insider_rows(page: finviz.QuotePage) -> list[tuple]:
    return [_insider_row(r) for r in page.insider if r["date"] and r["insider"] and r["transaction"] and r["shares"] is not None]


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


def empty_counts() -> dict:
    return {"tickers": 0, "stored": 0, "not_listed": 0, "skipped_not_listed": 0, "skipped_redirected": 0, "unverified": 0, "failed": 0,
            "snapshots": 0, "analyst_actions": 0, "insider_transactions": 0, "earnings_events": 0, "stopped": None,
            "bar_gaps": 0, "bars_filled": 0, "bar_tickers_filled": 0, "bar_gaps_left": 0, "finviz_off": None, "calendar_dates": None, "calendar_failed": False,
            "insider_feed_rows": None, "insider_feed_new": 0, "insider_feed_failed": 0,
            "ran": False, "symbols_checked": 0, "symbols_verified": 0, "symbols_failed": 0, "lsedata_tickers": 0, "lsedata_stored": 0, "lsedata_events": 0, "lsedata_failed": 0, "lsedata_off": None, "lsedata_stopped": None,
            "statements_stored": 0, "statements_failed": 0, "dividends_stored": 0, "dividends_failed": 0, "uk_bars_filled": 0, "uk_bar_tickers_filled": 0, "uk_bar_gaps_left": 0, "uk_bar_gaps_waiting": 0, "uk_bars_failed": 0, "yields_stored": 0, "yields_failed": 0,
            "estimates_stored": 0, "estimates_failed": 0, "outage_tickers": 0, "outage_pages": 0, "outage_filled": 0, "outage_stopped": None, "benchmark_filled": 0, "benchmark_held": None, "hmm": None}


def settled_bars(bars: pd.DataFrame, exchange: str, fetched_at: float) -> pd.DataFrame:
    """A source's bars without a session that was still trading (or only just closed) when they were fetched."""
    while not bars.empty:
        close = session_close_utc(exchange, bars.index[-1].date()) + timedelta(minutes=DATA_SOURCE_BAR_SETTLE_MINUTES)
        if fetched_at >= close.timestamp():
            break
        bars = bars.iloc[:-1]
    return bars


def _lacks_newest_bar(ticker: str, bars: pd.DataFrame) -> bool:
    stored = _stored_history(ticker)
    return stored is not None and not bars.empty and iso_days(bars)[-1] > iso_days(stored)[-1]


def _score_in_outage(tickers: list[str]) -> None:
    """On other nights the next evening's run scores a fill, by then usually Yahoo's own bar."""
    if tickers and outage.current() is not None:
        outage_fill.score(tickers)


def fill_from_page(page: finviz.QuotePage, counts: dict) -> int:
    from daily_history_writer import persist_fallback_bars

    bars = settled_bars(page.bars, finviz.EXCHANGE, page.fetched_at)
    if not _lacks_newest_bar(page.ticker, bars):
        return 0
    try:
        filled = persist_fallback_bars(page.ticker, SOURCE, bars, page.dividends, page.fetched_at)
    except Exception:
        logger.exception("Daily bars of %s could not be filled", page.ticker)
        filled = 0
    counts["bars_filled"] += filled
    counts["bar_tickers_filled"] += bool(filled)
    counts["bar_gaps_left"] += not filled
    return filled


def _fill_daily_bars(pages: list, counts: dict) -> None:
    """Yahoo is asked again first: its nightly download may have run before the US close, and its own bar always wins."""
    from data_engine import DataEngine

    counts["bar_gaps"] = len(pages)
    if not pages:
        return
    DataEngine.__new__(DataEngine).bulk_download_historical([page.ticker for page in pages])
    _score_in_outage([page.ticker for page in pages if fill_from_page(page, counts)])


def _uk_bar_gaps(tickers: list[str]) -> list[str]:
    """Tickers with a verified LSE Data symbol whose stored history ends before London's last settled session."""
    newest_session = last_settled_session_close_utc(lsedata.EXCHANGE).date().isoformat()
    gaps = []
    for ticker in tickers:
        if market_of(ticker) is not Market.UK or lsedata.SOURCE not in DAILY_BARS_ORDER[Market.UK]:
            continue
        mapped = store.get_symbol(ticker, lsedata.SOURCE)
        if not mapped or mapped["status"] != "verified":
            continue
        stored = _stored_history(ticker)
        if stored is not None and iso_days(stored)[-1] < newest_session:
            gaps.append(ticker)
    return gaps


def _fill_uk_ticker(ticker: str) -> tuple[str, int]:
    """(counts key of the outcome, bars filled). LSE Data serves London sessions one or more days late, so a session it has not published yet, or only with an unreliable bar, is waited for, not a fault."""
    from daily_history_writer import persist_fallback_bars

    yahoo = yahoo_bars(_stored_history(ticker), bar_fills.open_fills(ticker))
    if yahoo.empty:
        return "uk_bar_gaps_left", 0
    start = yahoo.index[-1].date() - timedelta(days=DATA_SOURCE_BAR_OVERLAP_DAYS)
    fetched = lsedata.ADAPTER.fetch(Dataset.DAILY_BARS, ticker, start=start.isoformat())
    if fetched is None:
        return "uk_bars_failed", 0
    bars = lsedata.reliable_bars(settled_bars(fetched.value, lsedata.EXCHANGE, fetched.fetched_at))
    if not _lacks_newest_bar(ticker, bars):
        return "uk_bar_gaps_waiting", 0
    actions = lsedata.ADAPTER.corporate_actions(ticker)
    if actions is None:
        return "uk_bars_failed", 0
    dividends_due = lsedata.gap_dividends(actions, fetched.currency, iso_days(yahoo)[-1], iso_days(bars)[-1])
    if dividends_due is None:
        return "uk_bar_gaps_left", 0
    filled = persist_fallback_bars(ticker, lsedata.SOURCE, bars, dividends_due, fetched.fetched_at)
    return ("uk_bar_tickers_filled" if filled else "uk_bar_gaps_left"), filled


def _fill_uk_daily_bars(tickers: list[str], counts: dict) -> bool:
    """Yahoo is asked again first, as for the US; False when LSE Data became unavailable."""
    from data_engine import DataEngine

    gaps = _uk_bar_gaps(tickers)
    if not gaps:
        return True
    DataEngine.__new__(DataEngine).bulk_download_historical(gaps)
    filled_tickers = []
    for ticker in _uk_bar_gaps(gaps):
        reason = lsedata_unavailable()
        if reason:
            counts["lsedata_stopped"] = reason
            _score_in_outage(filled_tickers)
            return False
        try:
            outcome, filled = _fill_uk_ticker(ticker)
        except Exception:
            logger.exception("Daily bars of %s could not be filled", ticker)
            outcome, filled = "uk_bar_gaps_left", 0
        counts[outcome] += 1
        counts["uk_bars_filled"] += filled
        if filled:
            filled_tickers.append(ticker)
    _score_in_outage(filled_tickers)
    return True


def collect_ticker(ticker: str, counts: dict, now: datetime, events: bool = True) -> Optional[finviz.QuotePage]:
    """The page when it was verified and stored, else None. events=False leaves out its analyst and insider rows."""
    page = finviz.quote_page(ticker)
    stamp = store.utc_stamp(now)
    if page is None:
        counts["failed"] += 1
        return None
    if not page.found:
        store.save_symbol(ticker, SOURCE, None, None, "not_found", stamp)
        counts["not_listed"] += 1
        return None
    status = verify_page(ticker, page)
    store.save_symbol(ticker, SOURCE, page.ticker, "USD", status, stamp)
    if status != "verified":
        counts["unverified"] += 1
        logger.info("Data Source Collector: finviz page for %s not stored (%s)", ticker, status)
        return None
    new = stores.save_page(ticker, SOURCE, _as_of_date(page), stamp, page.snapshot,
                           _analyst_rows(page) if events else [], _insider_rows(page) if events else [], _earnings_rows(page), events_stored=events)
    counts["stored"] += 1
    counts["snapshots"] += int(new["snapshot"])
    for key in ("analyst_actions", "insider_transactions", "earnings_events"):
        counts[key] += new[key]
    return page


_FINVIZ_TEXT = {"disabled": "Finviz is switched off in Settings → Data Sources", "cooling down": "Finviz refused requests and is cooling down"}
_LSEDATA_TEXT = {
    "disabled": "LSE Data is switched off in Settings → Data Sources", "cooling down": "LSE Data refused requests and is cooling down",
    "no API key": "LSE Data has no API key", "API key refused": "LSE Data refused its API key",
}


def finviz_unavailable() -> Optional[str]:
    reason = finviz.ADAPTER.unavailable()
    return _FINVIZ_TEXT.get(reason, reason) if reason else None


def lsedata_unavailable() -> Optional[str]:
    reason = earnings.lsedata_unavailable()
    return _LSEDATA_TEXT.get(reason, reason) if reason else None


def unavailable() -> Optional[str]:
    """Why the collector cannot fetch now (finviz and LSE Data both switched off or unusable), as a fixed sentence; None when either can."""
    finviz_reason, lsedata_reason = finviz_unavailable(), lsedata_unavailable()
    return f"{finviz_reason}, and {lsedata_reason}" if finviz_reason and lsedata_reason else None


def skip_reason(ticker: str, redirected: dict, now: datetime) -> Optional[str]:
    """The counts key of why finviz is not asked for the ticker again yet, or None."""
    if _recently_not_listed(ticker, now):
        return "skipped_not_listed"
    return "skipped_redirected" if redirect_recent(redirected.get(ticker), now) else None


def _collect_pages(tickers: list[str], counts: dict) -> list:
    """Stores every ticker's page; returns the pages whose newest settled session is missing from data/historical."""
    lacking = []
    redirected = store.redirected_symbols(SOURCE, tickers)
    for ticker in tickers:
        now = datetime.now(timezone.utc)
        if skipped := skip_reason(ticker, redirected, now):
            counts[skipped] += 1
            continue
        reason = finviz_unavailable()
        if reason:
            counts["stopped"] = reason
            break
        page = collect_ticker(ticker, counts, now)
        if page is None or ticker == bar_fills.BENCHMARK or SOURCE not in DAILY_BARS_ORDER[market_of(ticker)]:
            continue
        if _lacks_newest_bar(ticker, settled_bars(page.bars, finviz.EXCHANGE, page.fetched_at)):
            lacking.append(page)
    return lacking


def _collect_finviz(tickers: list[str], counts: dict) -> None:
    counts["tickers"] = len(tickers)
    _fill_daily_bars(_collect_pages(tickers, counts), counts)
    if counts["stopped"]:
        return
    reason = finviz_unavailable()
    if reason:
        counts["stopped"] = reason
        return
    listed = earnings.collect_finviz_calendar(datetime.now(timezone.utc))
    counts["calendar_dates"] = listed
    counts["calendar_failed"] = listed is None
    _collect_insider_feed(counts)


def _collect_insider_feed(counts: dict) -> None:
    """The market-wide insider lists the FINVIZ_INSIDER_FEED switches ask for, into insider_transactions beside the quote pages' trades; nothing is fetched while every switch is off."""
    switches = load_config()["FINVIZ_INSIDER_FEED"]
    if not finviz.insider_lists(switches) or finviz_unavailable():
        return
    feed = finviz.insider_feed(switches)
    counts["insider_feed_failed"] = feed.failed
    if feed.rows:
        counts["insider_feed_new"] = stores.save_insider_feed(SOURCE, store.utc_stamp(datetime.now(timezone.utc)),
                                                              [(r["ticker"], *_insider_row(r)) for r in feed.rows])
    counts["insider_feed_rows"] = len(feed.rows)


def symbol_check_due(ticker: str, now: datetime) -> bool:
    """A UK ticker whose LSE Data symbol was never checked, or last checked DATA_SOURCE_SYMBOL_RECHECK_DAYS ago (a listing can be renamed or delisted)."""
    row = store.get_symbol(ticker, lsedata.SOURCE)
    checked = parse_stored_utc(row["checked_at"]) if row else None
    return checked is None or now - checked >= timedelta(days=DATA_SOURCE_SYMBOL_RECHECK_DAYS)


def _verify_lsedata_symbols(tickers: list[str], counts: dict) -> bool:
    """Verifies the due UK symbols, which the Data Source Check needs before it compares LSE Data closes; False when LSE Data became unavailable."""
    for ticker in tickers:
        if market_of(ticker) is not Market.UK or not symbol_check_due(ticker, datetime.now(timezone.utc)):
            continue
        reason = lsedata_unavailable()
        if reason:
            counts["lsedata_stopped"] = reason
            return False
        status = lsedata.verify_symbol(ticker)
        counts["symbols_checked"] += 1
        counts["symbols_verified"] += status == "verified"
        counts["symbols_failed"] += status == "failed"
    return True


def _collect_lsedata(tickers: list[str], counts: dict) -> None:
    if not _verify_lsedata_symbols(tickers, counts) or not _fill_uk_daily_bars(tickers, counts):
        return
    counts["lsedata_tickers"] = len(tickers)
    for ticker in tickers:
        reason = lsedata_unavailable()
        if reason:
            counts["lsedata_stopped"] = reason
            return
        new = earnings.collect_lsedata_earnings(ticker, datetime.now(timezone.utc))
        if new is None:
            counts["lsedata_failed"] += 1
        else:
            counts["lsedata_stored"] += 1
            counts["lsedata_events"] += new
    _collect_dividends(tickers, counts)
    _collect_statements(tickers, counts)


def _collect_yields(counts: dict) -> None:
    for series in yields.SERIES:
        counts["yields_failed" if yields.collect(series) is None else "yields_stored"] += 1


def _collect_dividends(tickers: list[str], counts: dict) -> None:
    for ticker in tickers:
        if not dividends.collectable(ticker):
            continue
        reason = lsedata_unavailable()
        if reason:
            counts["lsedata_stopped"] = reason
            return
        stored = dividends.collect(ticker)
        counts["dividends_failed" if stored is None else "dividends_stored"] += 1


def _collect_statements(tickers: list[str], counts: dict) -> None:
    """The due annual statements; a company Yahoo has none for gets its Forensic scores from them at once, without the alert the monthly job sends."""
    from universe import forensic_engine

    non_equity = forensic_engine.non_equity_tickers()
    for ticker in tickers:
        now = datetime.now(timezone.utc)
        if ticker in non_equity or not statements.collection_due(ticker, now):
            continue
        reason = lsedata_unavailable()
        if reason:
            counts["lsedata_stopped"] = reason
            return
        try:
            years = statements.collect(ticker, now)
        except Exception as e:
            logger.error("Storing LSE Data statements of %s failed: %s", ticker, e)
            years = None
        if years is None:
            counts["statements_failed"] += 1
            continue
        counts["statements_stored"] += 1
        if years and not forensic_engine.has_yahoo_statements(ticker):
            try:
                forensic_engine.score_ticker(ticker, store.utc_stamp(now))
            except Exception as e:
                logger.error("Forensic scoring of %s from LSE Data statements failed: %s", ticker, e)


def _collect_analyst_estimates(tickers: list[str], counts: dict) -> None:
    from db.helpers import filter_equity_tickers

    for ticker in filter_equity_tickers(tickers):
        try:
            stored = analyst.refresh_estimates(ticker, retry_rate_limit=True)
        except Exception:
            logger.exception("Analyst estimates of %s could not be stored", ticker)
            stored = None
        counts["estimates_stored" if stored else "estimates_failed"] += 1


def run_collector(tickers: Optional[list[str]] = None) -> dict:
    """One pass on a job thread (finviz pacing is several seconds per request): finviz quote pages for the US Portfolio/Watchlist, its earnings calendar and its market-wide insider lists, then LSE Data earnings events for the UK and US Portfolio/Watchlist, then, while a Yahoo outage is open, the extra pages of data_sources.outage_fill, else Yahoo's analyst estimates for all of it; finviz's and LSE Data's parts are skipped while switched off and stop when a cooldown starts."""
    counts = empty_counts()
    reason = unavailable()
    if reason:
        counts["stopped"] = reason
        return counts
    counts["ran"] = True
    if tickers is None:
        try:
            outage_fill.fill_benchmark(counts)
        except Exception:
            logger.exception("SPY could not be filled")
            counts["benchmark_held"] = "the fill failed, see the log"
    finviz_reason = finviz_unavailable()
    if finviz_reason:
        counts["finviz_off"] = finviz_reason
    else:
        _collect_finviz(collector_tickers() if tickers is None else [t for t in tickers if market_of(t) is Market.US], counts)
    lsedata_reason = lsedata_unavailable()
    if lsedata_reason:
        counts["lsedata_off"] = lsedata_reason
    else:
        if tickers is None:
            _collect_yields(counts)
        _collect_lsedata(lsedata_tickers() if tickers is None else tickers, counts)
    if tickers is None and not finviz_reason:
        outage_fill.collect(set(collector_tickers()), counts)
    if outage.current() is None:
        _collect_analyst_estimates(_portfolio_watchlist(tuple(Market)) if tickers is None else tickers, counts)
    return counts


def trouble(counts: dict) -> bool:
    return bool(counts["failed"] or counts["unverified"] or counts["stopped"] or counts["calendar_failed"] or counts["insider_feed_failed"] or counts["bar_gaps_left"]
                or counts["symbols_failed"] or counts["lsedata_failed"] or counts["statements_failed"] or counts["dividends_failed"] or counts["uk_bar_gaps_left"] or counts["uk_bars_failed"] or counts["yields_failed"] or counts["lsedata_stopped"]
                or (counts["estimates_failed"] and not counts["estimates_stored"]))


def summary(counts: dict) -> str:
    if not counts["ran"]:
        return f"Data Source Collector did not run: {counts['stopped']}."
    if counts["finviz_off"]:
        parts = [f"finviz skipped ({counts['finviz_off']})"]
    else:
        text = (f"{counts['stored']} of {counts['tickers']} finviz pages stored "
                f"({counts['snapshots']} new snapshots, {counts['analyst_actions']} analyst actions, "
                f"{counts['insider_transactions']} insider trades, {counts['earnings_events']} earnings events)")
        extras = [f"{counts[k]} {label}" for k, label in (
            ("not_listed", "not listed on finviz"), ("skipped_not_listed", "skipped (not listed, re-checked weekly)"),
            ("skipped_redirected", "skipped (page redirected, re-checked weekly)"),
            ("unverified", "not matching the local name or prices"), ("failed", "failed")) if counts[k]]
        if extras:
            text += ", " + ", ".join(extras)
        if counts["bars_filled"]:
            text += f", {counts['bars_filled']} daily bar(s) Yahoo lacks filled for {counts['bar_tickers_filled']} ticker(s)"
        if counts["bar_gaps_left"]:
            text += f", {counts['bar_gaps_left']} ticker(s) still without the newest daily bar"
        if counts["stopped"]:
            text += f", stopped early: {counts['stopped']}"
        elif counts["calendar_failed"]:
            text += ", finviz earnings calendar failed"
        elif counts["calendar_dates"] is not None:
            text += f", finviz earnings calendar: {counts['calendar_dates']} upcoming dates"
        if counts["insider_feed_rows"] is not None:
            text += f", finviz market-wide insider trades: {counts['insider_feed_rows']} read ({counts['insider_feed_new']} new)"
            if counts["insider_feed_failed"]:
                text += f", {counts['insider_feed_failed']} insider list(s) failed"
        parts = [text]
    if counts["lsedata_off"]:
        parts.append(f"LSE Data skipped ({counts['lsedata_off']})")
    else:
        text = (f"LSE Data earnings events for {counts['lsedata_stored']} of {counts['lsedata_tickers']} tickers "
                f"({counts['lsedata_events']} new reports)")
        if counts["symbols_checked"]:
            text = (f"LSE Data symbols checked for {counts['symbols_checked']} UK tickers ({counts['symbols_verified']} verified"
                    + (f", {counts['symbols_failed']} lookups failed" if counts["symbols_failed"] else "") + "), " + text)
        if counts["lsedata_failed"]:
            text += f", {counts['lsedata_failed']} failed"
        if counts["uk_bars_filled"]:
            text += f", {counts['uk_bars_filled']} UK daily bar(s) Yahoo lacks filled for {counts['uk_bar_tickers_filled']} ticker(s)"
        text += "".join(f", {counts[k]} UK ticker(s) {label}" for k, label in (
            ("uk_bar_gaps_waiting", "waiting for a usable newest daily bar from LSE Data"), ("uk_bar_gaps_left", "still without the newest daily bar"),
            ("uk_bars_failed", "whose daily bars could not be fetched")) if counts[k])
        if counts["dividends_stored"] or counts["dividends_failed"]:
            text += f", dividends for {counts['dividends_stored']} UK tickers"
            if counts["dividends_failed"]:
                text += f" ({counts['dividends_failed']} failed)"
        if counts["statements_stored"] or counts["statements_failed"]:
            text += f", annual statements for {counts['statements_stored']} tickers"
            if counts["statements_failed"]:
                text += f" ({counts['statements_failed']} failed)"
        if counts["yields_failed"]:
            text += f", {counts['yields_failed']} bond yield series failed"
        if counts["lsedata_stopped"]:
            text += f", stopped early: {counts['lsedata_stopped']}"
        parts.append(text)
    if counts["outage_tickers"]:
        parts.append(f"Yahoo outage: {counts['outage_pages']} of {counts['outage_tickers']} extra finviz pages stored, newest daily bars filled for {counts['outage_filled']} of the most traded US tickers"
                     + (f", stopped early: {counts['outage_stopped']}" if counts["outage_stopped"] else ""))
    if counts["benchmark_filled"] or counts["benchmark_held"]:
        parts.append(f"SPY: {counts['benchmark_filled']} daily bar(s) filled from Finviz after a check against LSE Data"
                     + (f", others left out ({counts['benchmark_held']})" if counts["benchmark_held"] else ""))
    if counts["estimates_stored"] or counts["estimates_failed"]:
        parts.append(f"Yahoo analyst estimates for {counts['estimates_stored']} tickers"
                     + (f" ({counts['estimates_failed']} without an answer)" if counts["estimates_failed"] else ""))
    return "Data Source Collector: " + "; ".join(parts) + "."
