"""LSE Data's daily US and UK 10-year government bond yields (percent), the stand-in when Yahoo (^TNX), the Financial Times or the Bank of England gives none: end-of-day closes, never a live quote."""
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from constants import DATA_SOURCE_YIELD_HISTORY_DAYS, DATA_SOURCE_YIELD_MAX_AGE_DAYS
from data_sources import lsedata
from data_sources.types import Fetched
from db import data_source_stores as stores
from db import data_sources as store
from time_engine import parse_stored_utc

SOURCE = lsedata.SOURCE
UK10Y, US10Y = "UK10Y", "US10Y"
SERIES = (UK10Y, US10Y)


def collect(series: str, now: Optional[datetime] = None) -> Optional[int]:
    """Fetches and stores one series' recent closes (job threads only: the call is paced); how many, or None when LSE Data is unavailable or the call failed."""
    if lsedata.ADAPTER.unavailable():
        return None
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(days=DATA_SOURCE_YIELD_HISTORY_DAYS)).date().isoformat()
    closes = lsedata.ADAPTER.bond_yields(series, start, now.date().isoformat())
    return None if closes is None else stores.save_bond_yields(series, SOURCE, store.utc_stamp(now), closes)


def recent_closes(series: str, now: Optional[datetime] = None) -> pd.Series:
    """Stored closes by date, oldest first; empty while LSE Data is off or once the newest is over DATA_SOURCE_YIELD_MAX_AGE_DAYS old. Never a fetch."""
    if not lsedata.configured():
        return pd.Series(dtype=float)
    now = now or datetime.now(timezone.utc)
    rows = stores.bond_yield_closes(series, SOURCE, (now - timedelta(days=DATA_SOURCE_YIELD_HISTORY_DAYS)).date().isoformat())
    if not rows or rows[-1]["date"] < (now - timedelta(days=DATA_SOURCE_YIELD_MAX_AGE_DAYS)).date().isoformat():
        return pd.Series(dtype=float)
    return pd.Series([r["close"] for r in rows], index=pd.DatetimeIndex([r["date"] for r in rows]))


def latest(series: str, now: Optional[datetime] = None) -> Optional[Fetched]:
    """The newest of recent_closes(), as_of its date."""
    closes = recent_closes(series, now)
    if closes.empty:
        return None
    as_of = parse_stored_utc(f"{closes.index[-1]:%Y-%m-%d} 00:00:00").timestamp()
    return Fetched(value=float(closes.iloc[-1]), source=SOURCE, fetched_at=datetime.now(timezone.utc).timestamp(), as_of=as_of)
