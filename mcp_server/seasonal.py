# Seasonal Windows rows shared by get_calendar (open and upcoming) and get_market_regime (open now).

from typing import Optional

from db.helpers import parse_utc_epoch
from markets.seasonality_engine import BADGE_FEW_YEARS, WINDOWS_BY_ID
from markets.seasonality_reads import index_exchange, radar, stored_stats

from . import freshness
from .envelope import FRACTION_PLACES, PROBABILITY_PLACES, dated_part, rounded, without_nulls

FEATURE = "seasonal_windows"
JOB_ID = "seasonality_job"
_MISSING_STATS = "Seasonal window statistics have not been computed yet"


def _figures(stat: Optional[dict]) -> dict:
    if stat is None:
        return {}
    if stat["badge"] == BADGE_FEW_YEARS:
        return {"years": stat["years"], "badge": stat["badge"]}
    return {
        "hit_rate": rounded(stat["hit_rate"], PROBABILITY_PLACES), "recent_hit_rate": rounded(stat["recent_hit_rate"], PROBABILITY_PLACES),
        "median_return": rounded(stat["median_return"], FRACTION_PLACES), "years": stat["years"], "badge": stat["badge"],
    }


def _uk_index(window_id: str, primary: str) -> Optional[str]:
    return next((i for i in WINDOWS_BY_ID[window_id].indices if i != primary and index_exchange(i) == "LSE"), None)


def _row(card: dict, stats: dict) -> dict:
    state = card["state"]
    active = state["status"] == "active"
    span = state if active else state["next"]
    row = {
        "name": card["name"], "kind": card["kind"], "index": card["index"], "status": state["status"],
        "start": span["start"], "end": span["end"],
        "day": state.get("day") if active else None, "sessions": span["sessions"],
        "sessions_until": None if active else span["sessions_until"],
        "so_far": rounded((card.get("current") or {}).get("return"), FRACTION_PLACES) if active else None,
        "pooled": card["pooled"] or None, "context_only": card["info_only"] or None,
        **_figures(card["stats"]),
    }
    uk = _uk_index(card["window_id"], card["index"]) if index_exchange(card["index"]) != "LSE" else None
    if uk and (uk_stat := stats.get((card["window_id"], uk))):
        row["uk"] = {"index": uk, **_figures(uk_stat)}
    return without_nulls(row)


def seasonal_part(missing: list, until_days: int, active_only: bool = False) -> dict:
    """Dated part (as_of = when the weekly statistics were computed) with rows for windows open today or opening within until_days calendar days."""
    data = radar(until_days=until_days)
    stats = stored_stats() if data["computed_at"] else {}
    cards = [c for c in data["cards"] if not active_only or c["state"]["status"] == "active"]
    epoch = parse_utc_epoch(data["computed_at"]) or None
    if epoch is None and not freshness.pending(FEATURE):
        missing.append(_MISSING_STATS)
    return dated_part(epoch, {"rows": [_row(c, stats) for c in cards]}, job_id=JOB_ID)
