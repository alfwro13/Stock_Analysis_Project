"""Yahoo's rating counts and quarterly EPS for the Stock Detail analyst charts, and the analyst rating actions for Analyst Action Alerts: a US ticker's stored finviz actions while its quote page is current, otherwise Yahoo's, which are stored in analyst_actions beside them."""
import math
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from constants import ANALYST_ESTIMATES_REFRESH_DAYS, FUNDAMENTALS_MAX_AGE_DAYS
from data_sources import finviz, lsedata, router
from data_sources.registry import ADAPTERS, ANALYST_ACTIONS_ORDER, market_of
from data_sources.types import Dataset, Market
from db import data_source_stores as stores
from db import data_sources as store
from helpers.cache_refresh_helpers import request_cache_refresh
from helpers.fundamentals_helpers import earnings_surprise
from time_engine import parse_stored_utc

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


def stored_actions(ticker: str, since_date: str) -> tuple[str, list[dict]]:
    """recent_actions() from the stored rows only, never a fetch."""
    source = preferred_source(ticker)
    return source, stores.analyst_actions(ticker, source, since_date)


def _raw(node) -> Optional[float]:
    value = node.get("raw") if isinstance(node, dict) else None
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def fiscal_quarter(period_end: str, year_end: Optional[str]) -> Optional[str]:
    """`Q1 26` for a quarter ending on period_end in a fiscal year named after the calendar year it ends in; None when the quarter does not fit the year end."""
    if not year_end:
        return None
    end, last_month = date.fromisoformat(period_end), date.fromisoformat(year_end).month
    if (end.month - last_month) % 3:
        return None
    quarter = ((end.month - last_month - 1) % 12) // 3 + 1
    return f"Q{quarter} {(end.year + (end.month > last_month)) % 100:02d}"


def _rating_counts(modules: dict) -> Optional[tuple]:
    trend = (modules.get("recommendationTrend") or {}).get("trend") or []
    current = next((entry for entry in trend if entry.get("period") == "0m"), {})
    counts = tuple(int(current.get(key) or 0) for key in ("strongBuy", "buy", "hold", "sell", "strongSell"))
    return counts if sum(counts) else None


def estimate_rows(modules: dict) -> tuple[Optional[tuple], list[tuple]]:
    """(rating counts or None, eps_quarters rows without the ticker) of Yahoo's modules: the reported quarters, then the estimates of later quarters in the same currency."""
    trend = {entry.get("period"): entry for entry in (modules.get("earningsTrend") or {}).get("trend") or []}
    year_end = (trend.get("0y") or {}).get("endDate")
    rows = []
    for quarter in (modules.get("earningsHistory") or {}).get("history") or []:
        end, actual = _raw(quarter.get("quarter")), _raw(quarter.get("epsActual"))
        if end is not None and actual is not None:
            period_end = datetime.fromtimestamp(end, timezone.utc).date().isoformat()
            rows.append((period_end, fiscal_quarter(period_end, year_end), _raw(quarter.get("epsEstimate")), actual, quarter.get("currency"), None, None))
    rows.sort()
    newest = rows[-1] if rows else None
    for period in ("0q", "+1q"):
        entry = trend.get(period) or {}
        period_end, eps, revenue = entry.get("endDate"), entry.get("earningsEstimate") or {}, entry.get("revenueEstimate") or {}
        estimate, currency = _raw(eps.get("avg")), eps.get("earningsCurrency")
        if not period_end or estimate is None or (newest and (period_end <= newest[0] or currency != newest[4])):
            continue
        # Yahoo sends a revenue estimate of 0 when no analyst gives one.
        rows.append((period_end, fiscal_quarter(period_end, year_end), estimate, None, currency, _raw(revenue.get("avg")) or None, revenue.get("revenueCurrency")))
    return _rating_counts(modules), rows


def refresh_estimates(ticker: str, **params) -> Optional[bool]:
    """Yahoo's rating counts and quarterly EPS for the ticker into analyst_ratings and eps_quarters; None when the call failed (the stored rows stay)."""
    fetched = router.get(Dataset.ANALYST_ESTIMATES, ticker, purpose="store", **params)
    if fetched is None:
        return None
    ratings, quarters = estimate_rows(fetched.value)
    stores.save_analyst_estimates(ticker, store.utc_stamp(datetime.now(timezone.utc)), ratings, quarters)
    return True


def page_estimates(ticker: str) -> tuple[Optional[dict], bool]:
    """(the stored estimates, None when missing or older than FUNDAMENTALS_MAX_AGE_DAYS; whether a background fetch is running), queueing that fetch when they are missing or due."""
    stored = stores.analyst_estimates(ticker)
    age = datetime.now(timezone.utc) - parse_stored_utc(stored["fetched_at"]) if stored else None
    refreshing = False
    if age is None or age > timedelta(days=ANALYST_ESTIMATES_REFRESH_DAYS):
        refreshing = request_cache_refresh("analyst_estimates:" + ticker, lambda: refresh_estimates(ticker)) is not None
    if age is not None and age > timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS):
        stored = None
    return stored, refreshing


def current_estimates(ticker: str) -> Optional[dict]:
    """The stored rating counts and quarters, None when missing or older than FUNDAMENTALS_MAX_AGE_DAYS; never a fetch."""
    stored = stores.analyst_estimates(ticker)
    if stored is None or datetime.now(timezone.utc) - parse_stored_utc(stored["fetched_at"]) > timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS):
        return None
    return stored


def other_source_reports(ticker: str, limit: int) -> tuple[Optional[str], list[dict]]:
    """(source, its newest reported quarters, newest first) of the first source after Yahoo that has any; one source only, since each has its own EPS basis."""
    for source in (finviz.SOURCE, lsedata.SOURCE):
        reports = stores.earnings_history(ticker, limit, source)
        if reports:
            return source, reports
    return None, []


def reported_eps(ticker: str, estimates: Optional[dict], limit: int) -> tuple[Optional[str], list[dict]]:
    """(source, [{quarter_end or report_date, eps_est, eps_act, surprise, currency}] newest first) in the source order of the Stock Detail EPS chart."""
    quarters = [q for q in (estimates or {}).get("quarters", ()) if q["eps_act"] is not None]
    if quarters:
        source, rows = YAHOO, [("quarter_end", q["period_end"], q) for q in reversed(quarters[-limit:])]
    else:
        source, reports = other_source_reports(ticker, limit)
        rows = [("report_date", r["report_date"], r) for r in reports]
    return source, [{key: day, "eps_est": r["eps_est"], "eps_act": r["eps_act"], "surprise": earnings_surprise(r["eps_act"], r["eps_est"]), "currency": r["currency"]}
                    for key, day, r in rows]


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
