"""Analyst rating actions for Analyst Action Alerts, Refresh Values and the Stock Detail table: a US ticker's stored finviz actions while its quote page is current, otherwise Yahoo's, which are stored in analyst_actions beside them."""
from datetime import datetime, timezone
from typing import Optional

import pandas as pd

from data_sources import finviz, router
from data_sources.registry import ADAPTERS, ANALYST_ACTIONS_ORDER, market_of
from data_sources.types import Dataset, Market
from db import data_source_stores as stores
from db import data_sources as store

YAHOO = "yahoo"
UPGRADE = "Upgrade"
DOWNGRADE = "Downgrade"
# Yahoo's "main" (maintains) rows change no rating and are dropped.
_YAHOO_ACTIONS = {"up": UPGRADE, "down": DOWNGRADE, "init": "Initiated", "reit": "Reiterated"}


def _text(value) -> Optional[str]:
    return None if value is None or pd.isna(value) or not str(value).strip() else " ".join(str(value).split())


def _target(value) -> Optional[float]:
    number = pd.to_numeric(value, errors="coerce")
    return float(number) if not pd.isna(number) and number > 0 else None


def yahoo_rows(frame: Optional[pd.DataFrame], with_targets: bool) -> list[tuple]:
    """Yahoo's upgrades_downgrades frame as analyst_actions rows (action_date, firm, action, rating_from, rating_to, pt_from, pt_to); targets only when with_targets, since Yahoo gives a London listing its US ADR's dollar target."""
    if frame is None or frame.empty:
        return []
    frame = frame.reset_index()
    date_col = "GradeDate" if "GradeDate" in frame.columns else next((c for c in frame.columns if "date" in str(c).lower()), None)
    if date_col is None:
        return []
    rows = []
    for record in frame.to_dict("records"):
        action = _YAHOO_ACTIONS.get(str(record.get("Action") or "").strip().lower())
        firm = _text(record.get("Firm"))
        stamp = pd.to_datetime(record.get(date_col), utc=True, errors="coerce")
        if action is None or firm is None or pd.isna(stamp):
            continue
        rows.append((stamp.date().isoformat(), firm, action, _text(record.get("FromGrade")), _text(record.get("ToGrade")),
                     _target(record.get("priorPriceTarget")) if with_targets else None,
                     _target(record.get("currentPriceTarget")) if with_targets else None))
    return rows


def preferred_source(ticker: str) -> str:
    """The first source in ANALYST_ACTIONS_ORDER with current data; finviz counts only from a current stored quote page (never a fetch)."""
    for source in ANALYST_ACTIONS_ORDER[market_of(ticker)]:
        if source != finviz.SOURCE or finviz.stored_page_current(ticker):
            return source
    return YAHOO


def source_label(source: str) -> str:
    return ADAPTERS[source].label


def refresh_yahoo(ticker: str) -> Optional[int]:
    """Yahoo's actions for the ticker into analyst_actions; how many are new, or None when the call failed."""
    fetched = router.get(Dataset.ANALYST_ACTIONS, ticker, purpose="store")
    if fetched is None:
        return None
    rows = yahoo_rows(fetched.value, with_targets=market_of(ticker) is Market.US)
    return stores.save_analyst_actions(ticker, YAHOO, store.utc_stamp(datetime.now(timezone.utc)), rows)


def recent_actions(ticker: str, since_date: str) -> Optional[tuple[str, list[dict]]]:
    """(source, its actions dated on or after since_date, newest first); Yahoo is fetched first when it is the source, None when that call failed."""
    source = preferred_source(ticker)
    if source == YAHOO and refresh_yahoo(ticker) is None:
        return None
    return source, stores.analyst_actions(ticker, source, since_date)


def shown_actions(ticker: str, limit: int) -> tuple[Optional[str], list[dict]]:
    """The newest stored actions of one source (the preferred one, else the other when it holds none), so firms named differently by two sources never look like duplicates; never a fetch."""
    first = preferred_source(ticker)
    for source in (first, *(s for s in (finviz.SOURCE, YAHOO) if s != first)):
        rows = stores.analyst_actions(ticker, source, limit=limit)
        if rows:
            return source, rows
    return None, []


def rating_text(action: dict) -> str:
    """`Hold → Buy`, the new rating alone, or a dash."""
    before, after = action.get("rating_from"), action.get("rating_to")
    if before and after and before != after:
        return f"{before} → {after}"
    return after or before or "—"


def target_text(action: dict, currency: Optional[str]) -> str:
    """`$150.00 → $170.00`, the new target alone, or a dash; currency is the listing's quote currency."""
    from utils import format_currency

    before, after = action.get("pt_from"), action.get("pt_to")
    if before is not None and after is not None and before != after:
        return f"{format_currency(before, currency)} → {format_currency(after, currency)}"
    target = after if after is not None else before
    return "—" if target is None else format_currency(target, currency)
