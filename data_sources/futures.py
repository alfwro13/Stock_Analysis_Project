"""Finviz follows another contract month of some futures than Yahoo, so its price is converted onto Yahoo's contract: the ratio of the two previous closes, taken from Yahoo's last stored quote when an outage starts and kept until Yahoo answers again."""
import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

from constants import DATA_SOURCE_FUTURE_RATIO_MAX_AGE_SECONDS, DATA_SOURCE_FUTURE_RATIO_TOLERANCE
from data_sources.provenance import YAHOO

# One entry per mapped future, replaced at the next outage; after a restart the ratio is measured again from the stored, already converted quote while that is recent enough.
_ratios: dict[str, float] = {}
_measured_on: dict[str, object] = {}  # the day of the daily close behind each ratio
_ROLL_TOLERANCE = 0.03  # two contract months of an index, oil or a metal differ by less
# finviz has the dollar-settled Nikkei, Yahoo the yen one: the moves agree, but the raw price is another instrument's and is never shown.
_CONVERTED_ONLY = frozenset({"NIY=F"})


class StoredQuote(NamedTuple):
    price: float
    previous_close: float
    updated_at: float
    source: str


def _measured_ratio(price: float, previous_close: float, stored: Optional[StoredQuote]) -> Optional[float]:
    """Previous closes compare like with like only on one trading day: the prices' own ratio must agree, and the stored quote must be recent."""
    if stored is None or time.time() - stored.updated_at > DATA_SOURCE_FUTURE_RATIO_MAX_AGE_SECONDS or stored.price <= 0 or stored.previous_close <= 0:
        return None
    ratio = stored.previous_close / previous_close
    return ratio if math.isclose(ratio, stored.price / price, rel_tol=DATA_SOURCE_FUTURE_RATIO_TOLERANCE) else None


def _previous_session() -> date:
    """The last finished futures session: one runs from 18:00 New York time to 17:00 of the day it is named after. A holiday is not known here, so after one no close matches."""
    now = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    current = now.date() + timedelta(days=now.hour >= 18)
    while current.weekday() > 4:
        current += timedelta(days=1)
    previous = current - timedelta(days=1)
    while previous.weekday() > 4:
        previous -= timedelta(days=1)
    return previous


def _ratio_of_closes(price: float, previous_close: float, last_close: Optional[tuple], kept: Optional[float]) -> Optional[float]:
    """Yahoo's newest stored daily close against finviz's previous close: measures a contract roll while Yahoo gives no live quote. Both must be of the last finished session; a ratio away from the one kept, or, with none kept, too far from 1, is some other mismatch."""
    if last_close is None or last_close[1] <= 0 or last_close[0] != _previous_session():
        return None
    ratio = last_close[1] / previous_close
    return ratio if math.isclose(ratio, kept or 1.0, rel_tol=_ROLL_TOLERANCE) else None


def on_yahoo_contract(ticker: str, price: float, previous_close: float, stored: Optional[StoredQuote], last_close: Optional[tuple] = None) -> Optional[tuple[float, float]]:
    """(price, previous close) on Yahoo's contract; finviz's own figures when no ratio can be measured, None for a _CONVERTED_ONLY future. The change in percent is the same either way. `last_close` is (day, close) of Yahoo's newest stored daily bar; each new day measures the ratio again."""
    kept = _ratios.get(ticker)
    ratio = kept if stored is None or stored.source != YAHOO else None
    if ratio is None:
        ratio = _measured_ratio(price, previous_close, stored)
        if ratio is not None and last_close is not None:
            _measured_on[ticker] = last_close[0]
    if last_close is not None and _measured_on.get(ticker) != last_close[0]:
        by_close = _ratio_of_closes(price, previous_close, last_close, ratio or kept)
        if by_close is not None:
            ratio, _measured_on[ticker] = by_close, last_close[0]
    ratio = ratio or kept
    if ratio is None:
        if ticker in _CONVERTED_ONLY:
            return None
        ratio = 1.0
    _ratios[ticker] = ratio
    return price * ratio, previous_close * ratio
