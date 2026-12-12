"""Finviz follows another contract month of some futures than Yahoo, so its price is converted onto Yahoo's contract: the ratio of the two previous closes, taken from Yahoo's last stored quote when an outage starts and kept until Yahoo answers again."""
import math
import time
from typing import NamedTuple, Optional

from constants import DATA_SOURCE_FUTURE_RATIO_MAX_AGE_SECONDS, DATA_SOURCE_FUTURE_RATIO_TOLERANCE
from data_sources.provenance import YAHOO

# One entry per mapped future, replaced at the next outage; after a restart the ratio is measured again from the stored, already converted quote while that is recent enough.
_ratios: dict[str, float] = {}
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


def on_yahoo_contract(ticker: str, price: float, previous_close: float, stored: Optional[StoredQuote]) -> Optional[tuple[float, float]]:
    """(price, previous close) on Yahoo's contract; finviz's own figures when no ratio can be measured, None for a _CONVERTED_ONLY future. The change in percent is the same either way."""
    ratio = _ratios.get(ticker) if stored is not None and stored.source != YAHOO else None
    if ratio is None:
        ratio = _measured_ratio(price, previous_close, stored)
        if ratio is None:
            if ticker in _CONVERTED_ONLY:
                return None
            ratio = 1.0
        _ratios[ticker] = ratio
    return price * ratio, previous_close * ratio
