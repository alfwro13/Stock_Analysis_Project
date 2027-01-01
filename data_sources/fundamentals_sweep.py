# GUI name: "Weekly US Fundamentals". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
"""The weekly finviz fundamentals sweep: stored apart from every other fundamentals store, with Yahoo's figures of the same days beside each row."""
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from config import FUNDAMENTALS_DIR
from constants import FUNDAMENTALS_REFRESH_DAYS, FUNDAMENTALS_SWEEP_STATEMENT_COMPANIES, FUNDAMENTALS_SWEEP_STATEMENT_FRESH_DAYS
from data_sources import figure_gaps, finviz
from data_sources.check import DISAGREE, FINVIZ_FIELDS, verdict
from data_sources.fundamentals import yahoo_columns
from data_sources.registry import market_of
from data_sources.types import Market
from data_sources.yahoo_equivalents import FINANCIAL_SECTOR
from db.data_source_stores import newest_paired_sweep_row, newest_statement_row, save_sweep_rows, save_sweep_statement
from db.data_sources import utc_stamp
from db.helpers import get_universe_tickers
from utils import contained_ticker_path, epoch_to_iso_date, fundamentals_dump_age, listing_identity

logger = logging.getLogger(__name__)

PAIR_MAX_DUMP_AGE_DAYS = FUNDAMENTALS_REFRESH_DAYS + 2
_GAP_CHECKS = tuple(c for c in FINVIZ_FIELDS if c.field in ("debt_to_equity", "roe"))  # what statements can recalculate, with the EPS behind P/E
_EPS_CHECK = next(c for c in FINVIZ_FIELDS if c.field == "trailing_pe")
_LOG_EVERY_PAGES = 20
_LOG_EVERY_STATEMENTS = 10
_STOP_TEXTS = {
    "disabled": "Finviz is switched off",
    "cooling down": "Finviz refused requests and is cooling down",
    "finviz busy": "Finviz was busy with other requests",
    "no US tickers in the universe": "there are no US tickers in the universe",
    "page did not parse": "a Finviz page could not be read (Finviz may have changed its pages)",
    "repeated page": "Finviz sent the same page twice",
    "page not found": "Finviz did not find a page",
    "request failed (blocked)": "Finviz refused the requests",
    "request failed (refused)": "Finviz refused the requests",
}
_COLUMNS = ("trailing_pe", "price_to_book", "profit_margin", "roe", "revenue_growth", "debt_to_equity", "forward_pe", "price_to_sales",
            "market_cap", "current_ratio")
# yahoo_json key -> dump key, for the figures kept as Yahoo gives them
_DUMP_NUMBERS = {"price": "regularMarketPrice", **{key: key for key in (
    "totalDebt", "totalRevenue", "netIncomeToCommon", "bookValue", "sharesOutstanding", "trailingEps")}}
_DUMP_TEXTS = ("sector", "country", "financialCurrency")


def _number(value: Any) -> Optional[float]:
    """A finite number or None: Yahoo writes some ratios as the text "Infinity"."""
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def _yahoo_figures(ticker: str, info: dict) -> dict:
    columns = yahoo_columns(ticker, info, *listing_identity(info, ticker))
    return {
        **{name: _number(columns[name]) for name in _COLUMNS},
        **{name: _number(info.get(key)) for name, key in _DUMP_NUMBERS.items()},
        **{name: info.get(name) for name in _DUMP_TEXTS},
        **{name: epoch_to_iso_date(info.get(name)) for name in ("mostRecentQuarter", "lastFiscalYearEnd")},
    }


def _dump_sector(ticker: str) -> tuple[bool, Optional[str]]:
    """(there is a Yahoo dump of any age, its sector)."""
    path = contained_ticker_path(FUNDAMENTALS_DIR, ticker, ".json")
    if path is None or not os.path.exists(path):
        return False, None
    try:
        with open(path) as f:
            return True, json.load(f).get("sector")
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("[%s] fundamentals sweep: the Yahoo dump is unreadable (%s)", ticker, type(e).__name__)
        return False, None


def _largest_gap(row: dict) -> Optional[float]:
    """The largest relative difference in debt to equity, ROE or trailing EPS of a paired row, None when both agree or cannot be compared."""
    gaps = []
    eps_comparable = row["yahoo"].get("financialCurrency") == "USD"
    compared = [(_EPS_CHECK, row["payload"].get("EPS (ttm)"), row["yahoo"].get("trailingEps"))] if eps_comparable else []
    for check in _GAP_CHECKS:
        value = row["payload"].get(check.label)
        if check.convert is not None and value is not None:
            value = check.convert(value)
        compared.append((check, value, row["yahoo"].get(check.field)))
    for check, value, theirs in compared:
        result, relative = verdict(check, value, theirs)
        if result == DISAGREE:
            gaps.append(math.inf if relative is None else relative)
    return max(gaps, default=None)


def _statement_companies(tickers: list[str]) -> list[str]:
    """Whose statements are due: financial companies first, then by the largest gap to Yahoo, then those without a paired row."""
    financial, differing, unpaired = [], [], []
    for ticker in tickers:
        dumped, sector = _dump_sector(ticker)
        if not dumped:
            continue
        if sector == FINANCIAL_SECTOR:
            financial.append(ticker)
            continue
        row = newest_paired_sweep_row(ticker)
        if row is None:
            unpaired.append(ticker)
        elif (gap := _largest_gap(row)) is not None:
            differing.append((gap, ticker))
    ordered = financial + [ticker for _, ticker in sorted(differing, key=lambda pair: -pair[0])] + unpaired
    return [t for t in ordered if newest_statement_row(t, FUNDAMENTALS_SWEEP_STATEMENT_FRESH_DAYS - 1) is None]


def _yahoo_pair(ticker: str) -> tuple[Optional[dict], Optional[str]]:
    """(Yahoo's figures, the dump's time) of a dump at most PAIR_MAX_DUMP_AGE_DAYS old, else (None, None)."""
    path = contained_ticker_path(FUNDAMENTALS_DIR, ticker, ".json")
    if path is None or not os.path.exists(path) or fundamentals_dump_age(path) > timedelta(days=PAIR_MAX_DUMP_AGE_DAYS):
        return None, None
    try:
        with open(path) as f:
            figures = _yahoo_figures(ticker, json.load(f))
        written = os.path.getmtime(path)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError) as e:
        logger.warning("[%s] fundamentals sweep: the Yahoo dump is unreadable (%s)", ticker, type(e).__name__)
        return None, None
    return figures, utc_stamp(datetime.fromtimestamp(written, timezone.utc))


def unavailable() -> Optional[str]:
    """Why the sweep cannot run now, in plain words."""
    reason = finviz.ADAPTER.unavailable()
    return _STOP_TEXTS[reason] if reason else None


def _read_statements(tickers: list[str], swept_on: str, counts: dict) -> Optional[str]:
    """The quarterly income statement and balance sheet of each company that is due; returns why finviz stopped it, else None."""
    due = _statement_companies(tickers)
    companies = due[:FUNDAMENTALS_SWEEP_STATEMENT_COMPANIES]
    counts["statements_left_out"] = len(due) - len(companies)
    for number, ticker in enumerate(companies, 1):
        read = finviz.quarterly_statements(ticker)
        if read.stopped:
            return read.stopped
        if read.statements is None:
            counts["statements_failed"] += 1
        else:
            save_sweep_statement(ticker, swept_on, read.statements)
            counts["statements"] += 1
            if _dump_sector(ticker)[1] == FINANCIAL_SECTOR and all(q["bank_revenue"] is None for q in read.statements["income"]):
                counts["statements_no_split"] += 1
        if number % _LOG_EVERY_STATEMENTS == 0 or number == len(companies):
            logger.info("Fundamentals sweep: %d of %d companies' statements read", number, len(companies))
    return None


def run_sweep() -> dict:
    """Reads finviz's stock screener, stores the universe's US tickers page by page, then reads the quarterly statements that are due; returns {pages, stored, paired, statements, statements_no_split, statements_failed, statements_left_out, stopped, complete, gaps (figure_gaps.measure(), None when it failed)}. Job threads only: up to about 75 minutes."""
    counts = {"pages": 0, "stored": 0, "paired": 0, "statements": 0, "statements_no_split": 0, "statements_failed": 0, "statements_left_out": 0,
              "stopped": finviz.ADAPTER.unavailable(), "complete": False, "gaps": None}
    if counts["stopped"]:
        return counts
    universe = {t for t in get_universe_tickers(include_non_freetrade=True) if market_of(t) is Market.US}
    if not universe:
        counts["stopped"] = "no US tickers in the universe"
        return counts
    swept_on = datetime.now(timezone.utc).date().isoformat()
    swept: list[str] = []
    pages = 0

    def store(page: list) -> None:
        nonlocal pages
        fetched_at = utc_stamp(datetime.now(timezone.utc))
        rows = [(ticker, swept_on, fetched_at, payload, *_yahoo_pair(ticker)) for ticker, payload in page if ticker in universe]
        save_sweep_rows(rows)
        swept.extend(row[0] for row in rows)
        counts["stored"] += len(rows)
        counts["paired"] += sum(1 for row in rows if row[4] is not None)
        pages += 1
        if pages % _LOG_EVERY_PAGES == 0:
            logger.info("Fundamentals sweep: %d pages read, %d companies stored", pages, counts["stored"])

    read = finviz.fundamentals_rows(store)
    counts.update(pages=read.pages, stopped=read.stopped)
    if read.stopped is None:
        counts["stopped"] = _read_statements(swept, swept_on, counts)
    counts["complete"] = counts["stopped"] is None
    try:
        counts["gaps"] = figure_gaps.measure(swept_on)
    except Exception as e:  # the stored companies are good without it
        logger.exception("Measuring the figures' gaps failed: %s", e)
    logger.info("Fundamentals sweep: %(pages)d pages, %(stored)d stored, %(paired)d paired, %(statements)d companies' statements, stopped: %(stopped)s", counts)
    return counts


def trouble(counts: dict) -> bool:
    gaps = counts["gaps"]
    return not counts["complete"] or bool(counts["statements_failed"] and not counts["statements"]) or gaps is None or figure_gaps.trouble(gaps)


def summary(counts: dict) -> str:
    reason = counts["stopped"] and _STOP_TEXTS.get(counts["stopped"], "a request to Finviz failed")
    if reason and not counts["stored"]:
        return f"Weekly US Fundamentals stored nothing: {reason}."
    stored = (f"{counts['stored']} US companies stored ({counts['paired']} with Yahoo figures of the same days); quarterly statements read for "
              f"{counts['statements']} companies ({counts['statements_no_split']} financial ones without bank figures), "
              f"{counts['statements_failed']} not readable, {counts['statements_left_out']} left for a later run")
    gaps = figure_gaps.summary(counts["gaps"]) if counts["gaps"] else "The figures' definitions could not be checked; the log file has the details."
    if reason:
        return f"Weekly US Fundamentals stopped early: {reason}. {stored}. {gaps}"
    return f"Weekly US Fundamentals: {stored}. {gaps}"
