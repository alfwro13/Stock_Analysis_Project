"""Checks that a source's symbol names the same listing as the local Yahoo data (name words and recent closes); used by every adapter's symbol verification."""
import re
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd

from constants import DATA_SOURCE_REDIRECT_RETRY_DAYS
from time_engine import parse_stored_utc

VERIFY_OVERLAP_DAYS = 3
VERIFY_PRICE_TOLERANCE = 0.05
_NAME_NOISE = frozenset({"plc", "p", "l", "c", "ltd", "limited", "group", "the", "inc", "holdings", "co", "company", "and", "corp", "corporation", "sa", "nv", "se", "ag", "trust", "fund"})


def redirect_recent(redirected_at: Optional[str], now: datetime) -> bool:
    """True while a source's quote page for a ticker redirected less than DATA_SOURCE_REDIRECT_RETRY_DAYS ago: the ticker is not asked again."""
    return bool(redirected_at) and now - parse_stored_utc(redirected_at) < timedelta(days=DATA_SOURCE_REDIRECT_RETRY_DAYS)


def _name_words(name: Optional[str]) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in _NAME_NOISE}


def names_agree(vendor_name: Optional[str], local_name: Optional[str]) -> bool:
    """True when both names share a significant word, or when either is missing (the price check then decides alone)."""
    vendor, local = _name_words(vendor_name), _name_words(local_name)
    return not vendor or not local or bool(vendor & local)


def prices_agree(vendor_closes: pd.Series, local_closes: Optional[pd.Series]) -> Optional[bool]:
    """Median vendor/local close ratio on shared dates within VERIFY_PRICE_TOLERANCE; None when too few dates overlap to judge."""
    if local_closes is None or vendor_closes.empty:
        return None
    local = local_closes.copy()
    local.index = pd.DatetimeIndex(local.index).tz_localize(None).normalize()
    joined = pd.concat([vendor_closes.rename("vendor"), local.rename("local")], axis=1, join="inner").dropna()
    joined = joined[joined["local"] > 0]
    if len(joined) < VERIFY_OVERLAP_DAYS:
        return None
    return abs(float((joined["vendor"] / joined["local"]).median()) - 1.0) <= VERIFY_PRICE_TOLERANCE
