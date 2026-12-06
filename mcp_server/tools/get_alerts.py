import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Optional

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from alerts.alert_referee_engine import CONFLUENCE_ENGINE, TRAP_MONITOR_ENGINE, count_evaluations, get_recent_evaluations
from alerts.bull_bear_trap_engine import ALERT_PHASES, phase_label
from alerts.intraday_bottom_engine import alert_ticker
from constants import (
    MCP_ALERT_DETAIL_TEXT_MAX_CHARS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_DAYS, MCP_ALERTS_MAX_ROWS, MCP_ALERTS_REFEREE_SUMMARY_ROWS,
    MCP_ALERTS_SUMMARY_ROWS, MCP_ALERTS_TICKER_SCAN_ROWS,
)
from db.helpers import get_alert_notification, get_recent_alert_notifications, get_trap_monitor_results, parse_utc_epoch
from db.mcp_write_log import dip_radar_start
from scheduling.scheduler_engine import job_label, last_due_run_epoch, next_run_epoch
from time_engine import parse_stored_utc
from utils import clean_display_text

from ..envelope import envelope, iso_from_stored_utc, iso_utc
from ..scope import valid_ticker
from ..server import READ_ONLY, server

logger = logging.getLogger(__name__)

DaysArg = Annotated[int, Field(ge=1, le=MCP_ALERTS_MAX_DAYS)]
AlertIdArg = Annotated[Optional[int], Field(ge=1)]
NOT_FOUND_MESSAGE = "No alert with that id in the last 30 days."

TRAP_MONITOR_JOB_ID = "trap_monitor_job"
TRAP_SCAN_STALE_AFTER_SECONDS = 3600  # the Market Trap & Recovery Monitor scans every 30 minutes by default

_UNITS = {
    "days": f"size of the look-back window, 1 to {MCP_ALERTS_MAX_DAYS} (the notification log is pruned after 30 days); lists are newest or most severe first, and truncated says more matched",
    "summary": f"true when no ticker was given: notifications (unless alert_id is given) and trap_monitor hold at most {MCP_ALERTS_SUMMARY_ROWS} rows, and each referee engine gives its counts plus its {MCP_ALERTS_REFEREE_SUMMARY_ROWS} newest evaluations without features, so the answer fits the client's output limit. Pass ticker for that ticker's full rows (up to {MCP_ALERTS_MAX_ROWS} per list, with features), or alert_id for one alert in full",
    "at/last_scan_at": "UTC time, YYYY-MM-DDTHH:MM:SSZ",
    "alert_id": "an id from notifications; returns only that alert, whatever days says (the log keeps 30 days), with its text cut at a longer limit. An unknown id, or one that is not an alert, is refused. The Trap Monitor and Referee parts are still returned for the window",
    "ticker": "keeps only notifications whose text names the ticker as a whole word (case-sensitive, so AAPL does not match AAPLX), the ticker's own Trap Monitor row and its own Referee rows. Together with alert_id the alert must name the ticker too",
    "notifications": "alerts the dashboard raised, from the in-app notification log; id identifies the alert (input to alert_id); type is the alert family (Crash, Moonshot, TrapMonitor, Earnings, ...). A DipRadar alert also carries ticker and monitor: started_by is mcp (a monitor started over MCP) or you, and change_id is the change_id of the MCP start in Recent Changes (null for the operator's monitors or when no start is logged); get_dip_radar shows the monitor itself. Only registered alert families are listed; job-status and system messages are left out. status is the log's delivery flag; text is cut to a fixed length. Only alerts routed to the in-app channel appear",
    "trap_monitor": "the current phase of each ticker whose latest Market Trap & Recovery Monitor scan is inside the window and in an alert phase (ACTIVE_SELLOFF, BULL_TRAP_RISK, CAPITULATION_FORMING, BEAR_TRAP_RISK), most severe first; phase_counts counts every flagged ticker per phase, including rows past the cap. One row per ticker (the latest scan only, not a history). ema_distance_pct is the signed percent of price from the 20-day EMA; rsi is 0-100",
    "referee": "Alert Confidence Referee log per engine, newest first. fire_probability is 0-1 (calibrated confidence that the signal is worth alerting on). would_veto is true when it fell below the veto threshold: in mode 'shadow' the alert was still sent, in mode 'active' it was suppressed. phase is the trap phase (TrapMonitor) or the bullish/bearish direction (Confluence). id identifies the evaluation. features are the inputs the Referee scored, as built before missing inputs were filled with 0 for the model; null for evaluations logged before features were kept. evaluations and would_veto count every evaluation in the window, including rows past the cap. An engine whose log could not be read is null and named in missing",
}


def _limited(rows: list, cap: int = MCP_ALERTS_MAX_ROWS) -> dict:
    return {"rows": rows[:cap], "truncated": len(rows) > cap}


def _names_ticker(text: Optional[str], ticker: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9.^-]){re.escape(ticker)}(?![A-Za-z0-9^-])(?!\.[A-Za-z0-9])", text or "") is not None


def _notification_row(row: dict, max_chars: int) -> dict:
    out = {
        "id": row["id"], "at": iso_from_stored_utc(row["timestamp"]), "type": row["message_type"], "status": row["status"],
        "text": clean_display_text(row["message_text"], max_chars),
    }
    parsed = alert_ticker(row["message_text"]) if row["message_type"] == "DipRadar" else None
    if parsed:
        ticker, started_by = parsed
        out["ticker"] = ticker
        start = dip_radar_start(ticker, row["timestamp"]) if started_by == "mcp" else None
        out["monitor"] = {"started_by": started_by, "change_id": (start or {}).get("id")}
    return out


def _notifications(since: str, alert_id: Optional[int], ticker: Optional[str]) -> dict:
    if alert_id is not None:
        row = get_alert_notification(alert_id)
        if row is None or (ticker and not _names_ticker(row["message_text"], ticker)):
            raise ToolError(NOT_FOUND_MESSAGE)
        return {"rows": [_notification_row(row, MCP_ALERT_DETAIL_TEXT_MAX_CHARS)], "truncated": False}
    if ticker:
        scanned = get_recent_alert_notifications(since, MCP_ALERTS_TICKER_SCAN_ROWS, text_contains=ticker)
        rows = [_notification_row(r, MCP_ALERT_TEXT_MAX_CHARS) for r in scanned if _names_ticker(r["message_text"], ticker)]
        part = _limited(rows)
        part["truncated"] = part["truncated"] or len(scanned) >= MCP_ALERTS_TICKER_SCAN_ROWS
        return part
    rows = get_recent_alert_notifications(since, MCP_ALERTS_SUMMARY_ROWS + 1)
    return _limited([_notification_row(r, MCP_ALERT_TEXT_MAX_CHARS) for r in rows], MCP_ALERTS_SUMMARY_ROWS)


def _trap_schedule_note(since: str, last_scan: str) -> str:
    """Says the last scan was the last one the schedule made before the window, and when the next is due; empty when the schedule cannot be read or a run was missed."""
    window_start, scanned = parse_stored_utc(since), parse_utc_epoch(last_scan)
    due = last_due_run_epoch(TRAP_MONITOR_JOB_ID, now=window_start) if window_start else None
    next_run = next_run_epoch(TRAP_MONITOR_JOB_ID)
    if due is None or next_run is None or not scanned or scanned < due:
        return ""
    return f"; that was the last scheduled scan before the window, because the monitor scans only on its scheduled days and hours. The next scan is due at {iso_utc(next_run)}"


def _trap_monitor(since: str, missing: list, ticker: Optional[str]) -> tuple:
    results = get_trap_monitor_results()
    last_scan = results[0]["scan_ts"] if results else None
    if last_scan is None:
        missing.append("Market Trap & Recovery Monitor has produced no results yet")
    elif last_scan < since:
        line = f"{job_label(TRAP_MONITOR_JOB_ID)} last scanned at {iso_from_stored_utc(last_scan)}, before the requested window"
        missing.append(line + _trap_schedule_note(since, last_scan))
    flagged = sorted(
        (r for r in results if r["phase"] in ALERT_PHASES and r["scan_ts"] and r["scan_ts"] >= since and (not ticker or r["ticker"] == ticker)),
        key=lambda r: ALERT_PHASES.index(r["phase"]),
    )
    rows = [
        {
            "ticker": r["ticker"], "phase": r["phase"], "phase_label": phase_label(r["phase"]),
            "bull_trap_level": r["bull_trap_level"], "bear_trap_level": r["bear_trap_level"],
            "capitulation_level": r["cap_level"], "wyckoff_level": r["wyckoff_level"],
            "ema_distance_pct": r["ema_distance"], "rsi": r["rsi"], "at": iso_from_stored_utc(r["scan_ts"]),
        }
        for r in flagged
    ]
    phase_counts = {phase: n for phase in ALERT_PHASES if (n := sum(1 for r in flagged if r["phase"] == phase))}
    cap = MCP_ALERTS_MAX_ROWS if ticker else MCP_ALERTS_SUMMARY_ROWS
    return {"last_scan_at": iso_from_stored_utc(last_scan), "phase_counts": phase_counts, **_limited(rows, cap)}, parse_utc_epoch(last_scan) or None


def _referee(since: str, missing: list, ticker: Optional[str]) -> dict:
    parts = {}
    for engine in (TRAP_MONITOR_ENGINE, CONFLUENCE_ENGINE):
        try:
            cap = MCP_ALERTS_MAX_ROWS if ticker else MCP_ALERTS_REFEREE_SUMMARY_ROWS
            evaluations = get_recent_evaluations(engine, limit=cap + 1, since_ts=since, exact_ticker=ticker)
            counts = count_evaluations(engine, since) if not ticker else None
        except Exception as e:
            logger.error("get_alerts referee read failed for %s: %s", engine, e)
            missing.append(f"Alert Confidence Referee log for {engine} could not be read")
            parts[engine] = None
            continue
        rows = [
            {
                "id": r["id"], "ticker": r["ticker"], "phase": r["phase"] or r["direction"], "fire_probability": r["fire_probability"],
                "would_veto": bool(r["vetoed"]), "mode": r["mode"], "at": iso_from_stored_utc(r["scan_ts"]),
                **({"features": r["features"]} if ticker else {}),
            }
            for r in evaluations
        ]
        parts[engine] = {**(counts or {}), **_limited(rows, cap)}
    return parts


@server.tool(name="get_alerts", annotations=READ_ONLY)
def get_alerts(days: DaysArg = 7, alert_id: AlertIdArg = None, ticker: Optional[str] = None) -> dict[str, Any]:
    """Recent alerts: those the dashboard raised in the last `days` days (default 7, at most 30), the tickers the Market Trap & Recovery Monitor currently flags with their phase, and the Alert Confidence Referee's confidence for the engines it covers. Without `ticker` the answer is a summary (capped lists, Referee counts without features) that fits the client's output limit; pass `ticker` to keep only that ticker's alerts and full rows, or `alert_id` (from a notification's id) for one alert in full. Reading only: nothing is sent or acknowledged."""
    ticker = valid_ticker(ticker) if ticker is not None else None
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    missing: list[str] = []
    trap, last_scan_epoch = _trap_monitor(since, missing, ticker)
    return envelope(
        {"days": days, "since": iso_from_stored_utc(since), "summary": ticker is None, "notifications": _notifications(since, alert_id, ticker), "trap_monitor": trap, "referee": _referee(since, missing, ticker)},
        as_of=last_scan_epoch, units=_UNITS, missing=missing, stale_after_seconds=TRAP_SCAN_STALE_AFTER_SECONDS,
        job_id=TRAP_MONITOR_JOB_ID,
    )
