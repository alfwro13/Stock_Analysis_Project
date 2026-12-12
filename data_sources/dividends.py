"""Dividend calendars Yahoo lacks: LSE Data's dividend history of UK Portfolio/Watchlist tickers (companies and ETFs), fetched only by the Data Source Collector and read by resolve_fundamentals() for a blank ex-dividend date."""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from constants import DATA_SOURCE_DIVIDENDS_MAX_AGE_DAYS, EX_DIVIDEND_STALE_DAYS
from data_sources import lsedata
from data_sources.registry import FUNDAMENTALS_ORDER, market_of
from data_sources.types import Fetched, Market
from db import data_source_stores as stores
from db import data_sources as store
from time_engine import parse_stored_utc

SOURCE = lsedata.SOURCE


def _served(ticker: str) -> bool:
    return market_of(ticker) is Market.UK and SOURCE in FUNDAMENTALS_ORDER[Market.UK]


def collect(ticker: str, now: Optional[datetime] = None) -> Optional[int]:
    """Stores one ticker's dividends (job threads only: the call is paced); how many are stored, or None when the call failed or its symbol is not verified."""
    found = lsedata.ADAPTER.corporate_actions(ticker)
    if found is None:
        return None
    now = now or datetime.now(timezone.utc)
    return stores.save_dividends(ticker, SOURCE, store.utc_stamp(now), now.date().isoformat(), [
        (d["ex_date"], d.get("amount"), found["unit"], d.get("frequency"), d.get("record_date"), d.get("payment_date"))
        for d in found["dividends"] if d.get("ex_date")
    ])


def collectable(ticker: str) -> bool:
    """A UK ticker whose LSE Data symbol the weekly check verified."""
    if not _served(ticker):
        return False
    mapped = store.get_symbol(ticker, SOURCE)
    return bool(mapped) and mapped["status"] == "verified"


def ex_dividend_date(ticker: str, today: date) -> Optional[Fetched]:
    """The next stored ex-dividend date, else the latest one, as Yahoo gives it; None while LSE Data is off, when the stored rows are over age, or when the last dividend is over EX_DIVIDEND_STALE_DAYS old."""
    if not _served(ticker) or not lsedata.limits()["enabled"]:
        return None
    seen_since = store.utc_stamp(datetime.now(timezone.utc) - timedelta(days=DATA_SOURCE_DIVIDENDS_MAX_AGE_DAYS))
    found = stores.next_or_last_dividend(ticker, SOURCE, today.isoformat(), seen_since)
    if found is None or found["ex_date"] < (today - timedelta(days=EX_DIVIDEND_STALE_DAYS)).isoformat():
        return None
    return Fetched(value=found["ex_date"], source=SOURCE, fetched_at=parse_stored_utc(found["fetched_at"]).timestamp())
