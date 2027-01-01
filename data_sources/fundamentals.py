"""The fundamental columns of stock_signals: both writers (Quantamental Analysis Engine and Universe Deep Sync) read them through resolve_fundamentals()."""
from datetime import datetime, timedelta, timezone
import os
from typing import Any, Dict, Optional

import pandas as pd

from config import FUNDAMENTALS_DIR, HISTORICAL_DIR
from constants import EX_DIVIDEND_STALE_DAYS, FUNDAMENTALS_SWEEP_MAX_AGE_DAYS, FUNDAMENTALS_SWEEP_PAIRS_READ
from data_sources import dividends, finviz
from data_sources.registry import FUNDAMENTALS_ORDER, market_of
from data_sources.types import Fetched, Market
from data_sources.yahoo_equivalents import to_yahoo_definitions
from db.data_source_checks import newest_snapshot
from db.data_source_stores import newest_statement_row, newest_sweep_row, paired_sweep_rows
from db.helpers import get_portfolio_watchlist_tickers
from helpers.fundamentals_helpers import (
    analyst_rating_from_mean, calculate_peter_lynch_peg, currency_safe_price_ratios, debt_to_equity_percent_scale, dividend_yield_fraction,
    fund_expense_ratio_fraction, trailing_free_cash_flow,
)
from time_engine import parse_stored_utc
from utils import contained_ticker_path, ex_dividend_iso_date

YAHOO = "yahoo"
NO_RATING = "NONE"
_FUND_TYPES = ("ETF", "MUTUALFUND")

# Filled whenever Yahoo leaves them blank.
GAP_FIELDS = ("beta", "ex_dividend_date", "analyst_rating", "short_interest", "expense_ratio")
# Filled only when Yahoo gives no figure at all (dump missing or over age): a single blank among current figures is usually Yahoo's own
# judgement that the ratio means nothing (a tiny equity base, a bank's leverage), and another source's number would distort reports.
WHOLE_DUMP_FIELDS = (
    "trailing_pe", "forward_pe", "price_to_book", "price_to_sales", "market_cap", "profit_margin", "roe", "revenue_growth", "current_ratio",
    "debt_to_equity", "target_price", "dividend_yield", "institutional_ownership", "fifty_two_week_high", "fifty_two_week_low",
)

# Yahoo's own figures sit within a few percent of the dividend-adjusted bars; a range this much wider holds a corrupt bar or an unadjusted split.
RANGE_MISMATCH_RATIO = 1.5
RANGE_MAX_BAR_AGE_DAYS = 7


def _checked_range(ticker: str, low: Optional[float], high: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    """Yahoo's 52-week low and high, each replaced by the cleaned daily bars' figure when it lies RANGE_MISMATCH_RATIO or more outside them; only a current history that covers the whole year can overrule Yahoo. When that leaves the low above the high, both come from the bars. A 0 is a missing figure."""
    low, high = low or None, high or None
    path = contained_ticker_path(HISTORICAL_DIR, ticker, ".parquet")
    if path is None or (low is None and high is None):
        return low, high
    try:
        bars = pd.read_parquet(path, columns=["Low", "High"])
    except (OSError, ValueError):
        return low, high
    if bars.empty or (datetime.now(timezone.utc).date() - bars.index[-1].date()).days > RANGE_MAX_BAR_AGE_DAYS:
        return low, high
    year_start = bars.index[-1] - pd.DateOffset(years=1)
    if bars.index[0] > year_start:
        return low, high
    year = bars[bars.index >= year_start]
    bar_low, bar_high = float(year["Low"][year["Low"] > 0].min()), float(year["High"].max())
    if low is not None and low * RANGE_MISMATCH_RATIO <= bar_low:
        low = bar_low
    if high is not None and high >= bar_high * RANGE_MISMATCH_RATIO:
        high = bar_high
    if low is not None and high is not None and low > high:
        return bar_low, bar_high
    return low, high


def _yahoo_columns(ticker: str, info: dict, quote_type: Optional[str], currency: Optional[str]) -> Dict[str, Any]:
    year_low, year_high = _checked_range(ticker, info.get("fiftyTwoWeekLow"), info.get("fiftyTwoWeekHigh"))
    return {"fifty_two_week_low": year_low, "fifty_two_week_high": year_high, **yahoo_columns(ticker, info, quote_type, currency)}


def yahoo_columns(ticker: str, info: dict, quote_type: Optional[str], currency: Optional[str]) -> Dict[str, Any]:
    """Yahoo's info dict in stock_signals units, without the 52-week range, which is checked against the daily bars."""
    price_to_book, price_to_sales = currency_safe_price_ratios(info, currency, ticker)
    return {
        "trailing_pe": None if quote_type in _FUND_TYPES else info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
        "price_to_book": price_to_book,
        "price_to_sales": price_to_sales,
        "free_cash_flow": trailing_free_cash_flow(info),
        "market_cap": info.get("marketCap"),
        "profit_margin": info.get("profitMargins"),
        "roe": info.get("returnOnEquity"),
        "revenue_growth": info.get("revenueGrowth"),
        "debt_to_equity": info.get("debtToEquity"),
        "current_ratio": info.get("currentRatio"),
        "operating_cash_flow": info.get("operatingCashflow"),
        "expense_ratio": fund_expense_ratio_fraction(info),
        "dividend_yield": dividend_yield_fraction(info),
        "ex_dividend_date": ex_dividend_iso_date(info),
        "target_price": info.get("targetMeanPrice"),
        "analyst_rating": (info.get("recommendationKey") or NO_RATING).upper(),
        "short_interest": info.get("shortPercentOfFloat"),
        "institutional_ownership": info.get("heldPercentInstitutions"),
        "beta": info.get("beta"),
    }


def _finviz_columns(ticker: str, payload: dict, info: dict, quote_type: Optional[str], currency: Optional[str], today) -> Dict[str, Any]:
    """The stored quote page in stock_signals units; never ROA, insider ownership, PEG, free cash flow or fund assets, which finviz defines differently from Yahoo."""
    price_to_book, price_to_sales = currency_safe_price_ratios({
        "financialCurrency": info.get("financialCurrency"), "priceToBook": payload.get("P/B"), "priceToSalesTrailing12Months": payload.get("P/S"),
        "trailingPE": payload.get("P/E"), "returnOnEquity": payload.get("ROE"), "profitMargins": payload.get("Profit Margin"),
    }, currency, ticker)
    ex_dividend_date = payload.get("Dividend Ex-Date")
    if ex_dividend_date and ex_dividend_date < (today - timedelta(days=EX_DIVIDEND_STALE_DAYS)).isoformat():
        ex_dividend_date = None
    return {
        "fifty_two_week_low": payload.get("52W Low"),
        "fifty_two_week_high": payload.get("52W High"),
        "trailing_pe": None if quote_type in _FUND_TYPES else payload.get("P/E"),
        "forward_pe": payload.get("Forward P/E"),
        "price_to_book": price_to_book,
        "price_to_sales": price_to_sales,
        "market_cap": payload.get("Market Cap"),
        "profit_margin": payload.get("Profit Margin"),
        "roe": payload.get("ROE"),
        "revenue_growth": payload.get("Sales Q/Q"),
        "debt_to_equity": debt_to_equity_percent_scale(payload.get("Debt/Eq")),
        "current_ratio": payload.get("Current Ratio"),
        "expense_ratio": payload.get("Expense"),
        "dividend_yield": payload.get("Dividend Est. Yield"),
        "ex_dividend_date": ex_dividend_date or None,
        "target_price": payload.get("Target Price"),
        "analyst_rating": analyst_rating_from_mean(payload.get("Recom")),
        "short_interest": payload.get("Short Float"),
        "institutional_ownership": payload.get("Inst Own"),
        "beta": payload.get("Beta"),
    }


def _blank(field: str, value: Any) -> bool:
    return value is None or (field == "analyst_rating" and value == NO_RATING)


def _asked_of_yahoo(ticker: str) -> bool:
    """A stock Yahoo is not asked for stays without fundamentals, whatever other sources store; told by the dump file, since an over-age dump and a missing one both read as blank."""
    path = contained_ticker_path(FUNDAMENTALS_DIR, ticker, ".json")
    if path is not None and os.path.exists(path):
        return True
    return finviz.stored_page_current(ticker, events=False) and ticker in get_portfolio_watchlist_tickers()


def _stored_payload(ticker: str, whole_dump: bool) -> Optional[tuple[dict, str]]:
    """(finviz payload, its time): the quote page while current, else for a whole missing dump the newest weekly row."""
    if finviz.SOURCE not in FUNDAMENTALS_ORDER[market_of(ticker)]:
        return None
    if finviz.stored_page_current(ticker, events=False):
        snapshot = newest_snapshot(ticker, finviz.SOURCE)
        return snapshot["payload"], snapshot["last_seen_at"]
    if not whole_dump or market_of(ticker) is not Market.US or not finviz.limits()["enabled"]:
        return None
    row = newest_sweep_row(ticker, FUNDAMENTALS_SWEEP_MAX_AGE_DAYS)
    return (row["payload"], row["fetched_at"]) if row else None


def replacement_ready(ticker: str) -> bool:
    """Whether another source's figures can stand in for the ticker's whole missing or over-age Yahoo dump."""
    return _asked_of_yahoo(ticker) and _stored_payload(ticker, True) is not None


def _converted(ticker: str, payload: dict, sector: Optional[str]) -> dict:
    statement = newest_statement_row(ticker, FUNDAMENTALS_SWEEP_MAX_AGE_DAYS)
    return to_yahoo_definitions(payload, statement and statement["statement"], paired_sweep_rows(ticker, FUNDAMENTALS_SWEEP_PAIRS_READ), sector)


def resolve_fundamentals(ticker: str, info: dict, quote_type: Optional[str], currency: Optional[str]) -> Dict[str, Fetched]:
    """{stock_signals column: value with its source}: Yahoo's info dict first, then a US ticker's stored finviz figures (never a fetch) for what GAP_FIELDS and WHOLE_DUMP_FIELDS allow, the latter recalculated to Yahoo's definitions, and for Yahoo's 0 profit margin, and the stored LSE Data dividends for a UK ticker's blank ex-dividend date. Every column is returned, so provenance.record() clears the source of one that is Yahoo's again."""
    now = datetime.now(timezone.utc)
    values = _yahoo_columns(ticker, info, quote_type, currency)
    resolved = {field: Fetched(value=value, source=YAHOO, fetched_at=now.timestamp()) for field, value in values.items()}
    fillable = [field for field in GAP_FIELDS if _blank(field, values[field])]
    if values["profit_margin"] == 0:
        fillable.append("profit_margin")  # Yahoo's 0 stands for a margin it does not publish (losses many times revenue), not a real 0
    whole_dump = all(_blank(field, value) for field, value in values.items()) and _asked_of_yahoo(ticker)
    if whole_dump:
        fillable += WHOLE_DUMP_FIELDS
    found = _stored_payload(ticker, whole_dump) if fillable else None
    if found:
        payload, seen_at = found
        if whole_dump:
            payload = _converted(ticker, payload, info.get("sector"))
        stored = _finviz_columns(ticker, payload, info, quote_type, currency, now.date())
        fetched_at = parse_stored_utc(seen_at).timestamp()
        resolved.update({
            field: Fetched(value=stored[field], source=finviz.SOURCE, fetched_at=fetched_at) for field in fillable if stored[field] is not None
        })
    if resolved["ex_dividend_date"].value is None:
        resolved["ex_dividend_date"] = dividends.ex_dividend_date(ticker, now.date()) or resolved["ex_dividend_date"]
    resolved["peter_lynch_peg"] = Fetched(
        value=calculate_peter_lynch_peg(resolved["forward_pe"].value, resolved["trailing_pe"].value, info.get("earningsGrowth"), resolved["dividend_yield"].value),
        source=YAHOO, fetched_at=now.timestamp(),
    )
    return resolved
