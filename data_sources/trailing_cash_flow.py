"""Yahoo's cash flow statement of the last 12 months, kept inside the company's `.info` dump under TRAILING_CASH_FLOW_KEY because the `freeCashflow` of the dump itself is an estimate that does not match the statement."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from constants import FUNDAMENTALS_MAX_AGE_DAYS, FUNDAMENTALS_REFRESH_DAYS
from data_sources.yahoo_engine import yahoo_engine
from helpers.fundamentals_helpers import FINANCIAL_SECTOR, TRAILING_CASH_FLOW_KEY
from time_engine import parse_stored_utc
from utils import load_fundamentals_dump, save_fundamentals_dump

_LINES = {
    "free_cash_flow": "Free Cash Flow", "operating_cash_flow": "Operating Cash Flow",
    "capital_expenditure": "Capital Expenditure", "stock_compensation": "Stock Based Compensation",
}


def expected(info: dict) -> bool:
    """Whether the company's free cash flow means anything: a fund has no statement, and a lender's cash flow moves with its loans and deposits."""
    return info.get("quoteType") == "EQUITY" and info.get("sector") != FINANCIAL_SECTOR


def missing(info: dict) -> bool:
    """True for a dump whose statement was never asked for, which makes the dump due whatever its age."""
    return expected(info) and TRAILING_CASH_FLOW_KEY not in info


def stored_dump(ticker: str) -> dict:
    """{} also for an unreadable dump, which must not stop the fetch that replaces it."""
    try:
        return load_fundamentals_dump(ticker) or {}
    except ValueError:
        return {}


def _age(block: dict) -> timedelta:
    return datetime.now(timezone.utc) - parse_stored_utc(block["fetched_at"])


def _reusable(block: Optional[dict], quarter) -> bool:
    return block is not None and block["quarter"] == quarter and _age(block) <= timedelta(days=FUNDAMENTALS_REFRESH_DAYS)


def _with_statement(ticker: str, info: dict, retry_rate_limit: bool) -> dict:
    stored = stored_dump(ticker).get(TRAILING_CASH_FLOW_KEY)
    quarter = info.get("mostRecentQuarter")
    if _reusable(stored, quarter):
        return {**info, TRAILING_CASH_FLOW_KEY: stored}
    answer = yahoo_engine.get_trailing_cash_flow(ticker, retry_rate_limit=retry_rate_limit)
    if not answer and stored is not None and _age(stored) <= timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS):
        return {**info, TRAILING_CASH_FLOW_KEY: stored}
    if answer is None:
        return info
    return {**info, TRAILING_CASH_FLOW_KEY: {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "quarter": quarter, "as_of": answer.get("as_of"),
        **{name: answer.get(line) for name, line in _LINES.items()},
    }}


def fetch_dump(ticker: str, *, retry_rate_limit: bool = False) -> Optional[dict]:
    """Fetches and stores the company's `.info` dump with its statement; the stored dict, or None when Yahoo gave no usable answer and the stored dump stays."""
    info = yahoo_engine.get_ticker_info(ticker, retry_rate_limit=retry_rate_limit)
    if not info or not info.get("quoteType"):
        return None
    if expected(info):
        info = _with_statement(ticker, info, retry_rate_limit)
    return info if save_fundamentals_dump(ticker, info) else None
