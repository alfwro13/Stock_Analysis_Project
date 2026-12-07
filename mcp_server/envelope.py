import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pydantic_core

from config import BASE_CURRENCY, load_config
from constants import MCP_DIP_RADAR_RECENT_DAYS, ML_CONFIDENCE_BASE_RATE, ML_FEATURE_MAX_AGE_TRADING_DAYS, PREDICTION_HORIZON_DAYS
from db.helpers import parse_utc_epoch
from markets.market_session_helpers import get_exchange_session_state
from time_engine import session_neighbours
from utils import sanitize_floats

from . import freshness

logger = logging.getLogger(__name__)

ENVELOPE_EXCHANGES = ("LSE", "NYSE")
STALE_AFTER_SECONDS = 900
NIGHTLY_STALE_AFTER_SECONDS = 5 * 86400  # Friday evening's run must still count as current on a Tuesday after a bank holiday
ML_CONFIDENCE_UNITS = (
    f"0-100: the calibrated model probability that the ticker's {PREDICTION_HORIZON_DAYS}-trading-day return beats the "
    f"median return of the tickers on the same exchange (.L suffix is LSE, no suffix is NYSE/US), so the base rate is {ML_CONFIDENCE_BASE_RATE:.0f} and most scores "
    "sit within a few points of it. It is a relative ranking, not an expected return: the calibration is a step function, "
    "so many tickers share one value and tickers on the same value are not ranked against each other. "
    f"Null once scored more than {ML_FEATURE_MAX_AGE_TRADING_DAYS} trading days ago"
)
FRESHNESS_UNITS = (
    "freshness.status (on the answer and on each dated part): current = includes the latest market data; "
    "market_closed = also current: the named market is shut today (weekend or holiday), so nothing newer exists until its next session; "
    "behind = older than it should be (a missed session or run): the only status to report as a problem; "
    "not_yet_available is listed in pending_features: a new or reset feature whose first data comes with the named job's next run, not a fault. "
    "stale is true exactly when freshness.status is behind. age_seconds alone is not a problem. "
    "session.markets: trading_day true means the market holds a session today, opened or not; "
    "last_session is the latest closed session; next_session is the next session after today, never today"
)
EXPECTED_UNITS = (
    "missing lists gaps that may be faults (incomplete is true exactly when it is non-empty); expected lists null values that are "
    "correct by design (a recent listing without enough history, a ticker outside a feature's scope, data that arrives with a later "
    "scheduled run): mention one when it bears on the answer, never report it as a problem"
)


class ExpectedGap(str):
    """A missing-data line that is correct by design: envelope() lists it under expected, so the problem log never stores it."""


def result_text(tool: str, payload: dict) -> str:
    """Text copy of a tool result: structuredContent carries the answer, so by default the text only points to it (MCP_TEXT_FULL_JSON restores compact JSON for clients that read only text)."""
    if load_config().get("MCP_TEXT_FULL_JSON"):
        return pydantic_core.to_json(payload, fallback=str).decode()
    status = (payload.get("freshness") or {}).get("status")
    return f"{tool}: the full answer is in structuredContent (as_of {payload.get('as_of')}, freshness {status})."


def iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_stored_utc(stored_utc: Optional[str]) -> Optional[str]:
    epoch = parse_utc_epoch(stored_utc)
    return iso_utc(epoch) if epoch else None


def date_epoch(day: Optional[str]) -> Optional[float]:
    if not day:
        return None
    return datetime.strptime(day[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def dated_part(epoch: Optional[float], payload: dict, *, as_of: Optional[str] = None, stale_after: int = NIGHTLY_STALE_AFTER_SECONDS, ages: bool = True, job_id: Optional[str] = None, behind_reason: Optional[str] = None) -> dict:
    """A tool part with its own as_of, stale and freshness; with job_id its age is judged against that job's own schedule, else against stale_after; a behind_reason marks it behind outright."""
    if as_of is None and epoch is not None:
        as_of = iso_utc(epoch)
    behind = True if behind_reason else None
    if behind is None and ages and epoch is not None and job_id:
        behind = freshness.schedule_behind(job_id, epoch, date_only=as_of is not None and len(as_of) == 10)
    if behind is None:
        behind = ages and epoch is not None and time.time() - epoch > stale_after
    reason = behind_reason or (_part_behind_reason(as_of, stale_after, job_id) if behind else None)
    verdict = _verdict(behind, _session_context(), reason, _next_update(job_id))
    return {"as_of": as_of, "stale": behind, "freshness": verdict, **payload}


def _part_behind_reason(as_of: Optional[str], stale_after: int, job_id: Optional[str]) -> str:
    if job_id:
        from scheduling.scheduler_manifest import job_label

        return f"Older than expected: the newest {job_label(job_id)} result is from {as_of}, and a later run was due."
    return f"Older than expected: the data is from {as_of}, past its {round(stale_after / 3600)}-hour limit."


def _next_update(job_id: Optional[str]) -> Optional[str]:
    if not job_id:
        return None
    from scheduling.scheduler_engine import next_run_epoch

    epoch = next_run_epoch(job_id)
    return None if epoch is None else iso_utc(epoch)


def _verdict(behind: bool, session: dict, behind_reason: Optional[str], next_update: Optional[str]) -> dict:
    if behind:
        reason = behind_reason or "Older than expected: an update that was due has not arrived."
        return {"status": "behind", "reason": reason, "next_update": next_update}
    shut = [exchange for exchange, part in session["markets"].items() if not part["trading_day"]]
    if shut:
        last = ", ".join(f"{e} {session['markets'][e]['last_session']}" for e in shut)
        upcoming = ", ".join(f"{e} {session['markets'][e]['next_session']}" for e in shut)
        reason = (
            f"{' and '.join(shut)} {'is' if len(shut) == 1 else 'are'} closed today, so data from the last session ({last}) is current; "
            f"nothing newer exists until the next session ({upcoming})."
        )
        return {"status": "market_closed", "reason": reason, "next_update": next_update}
    return {"status": "current", "reason": "Includes the latest market data.", "next_update": next_update}


def _session_context() -> dict:
    markets = {}
    for exchange in ENVELOPE_EXCHANGES:
        near = session_neighbours(exchange)
        markets[exchange] = {
            "trading_day": near["trading_day"],
            "last_session": None if near["last_session"] is None else near["last_session"].isoformat(),
            "next_session": None if near["next_session"] is None else near["next_session"].isoformat(),
        }
    shut = [exchange for exchange, part in markets.items() if not part["trading_day"]]
    note = None
    if shut:
        today = session_neighbours(shut[0])["today"]
        scoped = " ".join(
            f"{e} prices and market figures are from its last session ({markets[e]['last_session']}), not today; "
            f"{e} nightly figures change only after its next session ({markets[e]['next_session']}) closes."
            for e in shut
        )
        note = f"Today ({today.strftime('%A')} {today.isoformat()}) is not a trading day on {' or '.join(shut)}. {scoped}"
    return {"markets": markets, "note": note}


def _dip_radar_block() -> Optional[list]:
    """Dip Radar monitors started over MCP that are running or fired in the last MCP_DIP_RADAR_RECENT_DAYS days; null when they cannot be read."""
    since = (datetime.now(timezone.utc) - timedelta(days=MCP_DIP_RADAR_RECENT_DAYS)).date().isoformat()
    try:
        from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, monitor_overview

        monitors = monitor_overview(since)
    except Exception as e:
        logger.error("Envelope dip_radar block could not be read: %s", e)
        return None
    return [
        {"ticker": m["ticker"], "score": m["reversal_score"], "fired_at": iso_from_stored_utc(m["last_fired_utc"]), "expires": m["expire_date"]}
        for m in monitors
        if m["activated_by"] == MCP_ACTIVATED_BY and (m["is_active"] or (m["last_fired_utc"] or "") >= since)
    ]


def envelope(
    data: Any, *, as_of: Optional[float], units: dict, missing: list, stale_after_seconds: int = STALE_AFTER_SECONDS,
    behind: Optional[bool] = None, behind_reason: Optional[str] = None, job_id: Optional[str] = None, features: tuple = (),
) -> dict:
    """behind: the tool's own judgement; else with job_id the age is judged against that job's schedule; else stale_after_seconds while a market is open. features: FEATURES keys the answer carries, listed in pending_features while new."""
    market_state = {exchange: get_exchange_session_state(exchange) for exchange in ENVELOPE_EXCHANGES}
    age_seconds = None if as_of is None else max(0, int(time.time() - as_of))
    if behind is None and job_id:
        behind = freshness.schedule_behind(job_id, as_of)
    if behind is None:
        behind = age_seconds is not None and age_seconds > stale_after_seconds and "open" in market_state.values()
    session = _session_context()
    verdict = _verdict(behind, session, behind_reason, _next_update(job_id))
    pending = [entry for entry in (freshness.pending(key) for key in features) if entry]
    expected = [str(line) for line in missing if isinstance(line, ExpectedGap)]
    missing = [line for line in missing if not isinstance(line, ExpectedGap)]
    return sanitize_floats({
        "as_of": None if as_of is None else iso_utc(as_of),
        "age_seconds": age_seconds,
        "market_state": market_state,
        "session": session,
        "freshness": verdict,
        "pending_features": pending,
        "base_currency": BASE_CURRENCY,
        "units": {**units, "freshness": FRESHNESS_UNITS, "expected": EXPECTED_UNITS},
        "stale": verdict["status"] == "behind",
        "incomplete": bool(missing),
        "missing": missing,
        "expected": expected,
        "dip_radar": _dip_radar_block(),
        "data": data,
    })
