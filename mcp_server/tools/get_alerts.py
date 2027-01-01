import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Optional

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from alerts.bull_bear_trap_engine import ALERT_PHASES
from alerts.intraday_bottom_engine import alert_ticker
from constants import (
    MCP_ALERT_DETAIL_TEXT_MAX_CHARS, MCP_ALERT_TEXT_MAX_CHARS, MCP_ALERTS_MAX_DAYS, MCP_ALERTS_MAX_ROWS,
    MCP_ALERTS_SUMMARY_ROWS, MCP_ALERTS_TICKER_SCAN_ROWS,
)
from db.helpers import (
    count_alert_notifications_by_type, get_alert_notification, get_forensic_flags, get_industry_unknown_tickers, get_portfolio_tickers,
    get_recent_alert_notifications, get_trap_monitor_results, get_unjudged_forensic_tickers, get_watchlist_only_tickers, parse_utc_epoch,
)
from db.mcp_write_log import dip_radar_start
from scheduling.scheduler_engine import job_label, last_due_run_epoch, next_run_epoch
from time_engine import parse_stored_utc
from utils import clean_display_text

from ..envelope import ExpectedGap, envelope, iso_from_stored_utc, iso_utc, split_units
from ..scope import valid_ticker
from ..server import READ_ONLY, server

DaysArg = Annotated[int, Field(ge=1, le=MCP_ALERTS_MAX_DAYS)]
AlertIdArg = Annotated[Optional[int], Field(ge=1)]
NOT_FOUND_MESSAGE = "No alert with that id in the last 30 days."

TRAP_MONITOR_JOB_ID = "trap_monitor_job"
TRAP_SCAN_STALE_AFTER_SECONDS = 3600  # the Market Trap & Recovery Monitor scans every 30 minutes by default
TRAP_SAME_SCAN_SECONDS = 120  # one scan stamps its tickers over some seconds; an older row was not covered by the newest scan
_LOWEST_LEVELS = ("SAFE", "NONE")
_LEVEL_COLUMNS = {"bull_trap_level": "bull_trap_level", "bear_trap_level": "bear_trap_level", "capitulation_level": "cap_level", "wyckoff_level": "wyckoff_level"}

_UNITS = {
    "days": f"look-back window, 1 to {MCP_ALERTS_MAX_DAYS} (the log keeps 30 days); lists are newest first unless a key says otherwise, truncated says more matched",
    "summary": f"true when no ticker was given: notifications (unless alert_id is given) and trap_monitor hold at most {MCP_ALERTS_SUMMARY_ROWS} rows; notifications.total and type_counts still count every alert. Pass ticker for its full rows (up to {MCP_ALERTS_MAX_ROWS} per list), or alert_id for one alert in full",
    "at/last_scan_at": "UTC time, YYYY-MM-DDTHH:MM:SSZ",
    "alert_id": "an id from notifications: returns only that alert, whatever days says, with a longer text limit; an unknown or non-alert id is refused. trap_monitor then keeps last_scan_at and phase_counts but no rows (with ticker, that ticker's row)",
    "ticker": "keeps notifications naming the ticker as a whole word (case-sensitive: AAPL does not match AAPLX) and its own Trap Monitor row; with alert_id the alert must name it too",
    "notifications": f"alerts from the in-app notification log (registered alert families routed in-app only; no job-status or system messages); id is the alert_id input; type is the family (Crash, Moonshot, TrapMonitor, Earnings, ...); status is the delivery flag; text is cut to a fixed length. A DipRadar alert also has ticker and monitor: started_by mcp or operator, change_id of the MCP start in Recent Changes (null for the operator's or unlogged starts); get_dip_radar shows the monitor. Without alert_id, total and type_counts (most first) count every alert in the window; with ticker, those naming it (exact below the scan cap of {MCP_ALERTS_TICKER_SCAN_ROWS} rows)",
    "forensic_flags": "tickers the Forensic Accounting Scores flag today, by model, whenever the alert was sent: held, and watchlist for the rest; a model without tickers is left out. Signals to check, not findings; get_ticker_snapshot has the scores",
    "trap_monitor": "current phase of each ticker whose latest Market Trap & Recovery Monitor scan is in the window and in an alert phase (ACTIVE_SELLOFF, BULL_TRAP_RISK, CAPITULATION_FORMING, BEAR_TRAP_RISK), held tickers first (held true; the key is left out for the rest), each group most severe first, latest scan only; phase_counts counts every flagged ticker. Levels (bull_trap_level, bear_trap_level, capitulation_level, wyckoff_level): one left out is at its lowest (SAFE or NONE). at: only on a row over 2 minutes older than last_scan_at. ema_distance_pct: signed percent of price from the 20-day EMA; rsi 0-100",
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
        matched = [r for r in scanned if _names_ticker(r["message_text"], ticker)]
        counts = sorted(Counter(r["message_type"] for r in matched).items(), key=lambda kv: (-kv[1], kv[0]))
        part = {"total": len(matched), "type_counts": dict(counts), **_limited([_notification_row(r, MCP_ALERT_TEXT_MAX_CHARS) for r in matched])}
        part["truncated"] = part["truncated"] or len(scanned) >= MCP_ALERTS_TICKER_SCAN_ROWS
        return part
    counts = count_alert_notifications_by_type(since)
    rows = get_recent_alert_notifications(since, MCP_ALERTS_SUMMARY_ROWS + 1)
    return {"total": sum(counts.values()), "type_counts": counts, **_limited([_notification_row(r, MCP_ALERT_TEXT_MAX_CHARS) for r in rows], MCP_ALERTS_SUMMARY_ROWS)}


def _trap_schedule_note(since: str, last_scan: str) -> str:
    """Says the last scan was the last one the schedule made before the window, and when the next is due; empty when the schedule cannot be read or a run was missed."""
    window_start, scanned = parse_stored_utc(since), parse_utc_epoch(last_scan)
    due = last_due_run_epoch(TRAP_MONITOR_JOB_ID, now=window_start) if window_start else None
    next_run = next_run_epoch(TRAP_MONITOR_JOB_ID)
    if due is None or next_run is None or not scanned or scanned < due:
        return ""
    return f"; that was the last scheduled scan before the window, because the monitor scans only on its scheduled days and hours. The next scan is due at {iso_utc(next_run)}"


def _trap_monitor(since: str, missing: list, ticker: Optional[str], alert_id: Optional[int]) -> tuple:
    results = get_trap_monitor_results()
    last_scan = results[0]["scan_ts"] if results else None
    if last_scan is None:
        missing.append("Market Trap & Recovery Monitor has produced no results yet")
    elif last_scan < since:
        line = f"{job_label(TRAP_MONITOR_JOB_ID)} last scanned at {iso_from_stored_utc(last_scan)}, before the requested window"
        note = _trap_schedule_note(since, last_scan)
        missing.append(ExpectedGap(line + note) if note else line)
    held = set(get_portfolio_tickers())
    last_epoch = parse_utc_epoch(last_scan)
    flagged = sorted(
        (r for r in results if r["phase"] in ALERT_PHASES and r["scan_ts"] and r["scan_ts"] >= since and (not ticker or r["ticker"] == ticker)),
        key=lambda r: (r["ticker"] not in held, ALERT_PHASES.index(r["phase"])),
    )
    rows = [
        {
            "ticker": r["ticker"], **({"held": True} if r["ticker"] in held else {}), "phase": r["phase"],
            **{key: r[column] for key, column in _LEVEL_COLUMNS.items() if r[column] not in _LOWEST_LEVELS},
            "ema_distance_pct": r["ema_distance"], "rsi": r["rsi"],
            **({} if last_epoch - parse_utc_epoch(r["scan_ts"]) <= TRAP_SAME_SCAN_SECONDS else {"at": iso_from_stored_utc(r["scan_ts"])}),
        }
        for r in flagged
    ]
    phase_counts = {phase: n for phase in ALERT_PHASES if (n := sum(1 for r in flagged if r["phase"] == phase))}
    cap = MCP_ALERTS_MAX_ROWS if ticker else 0 if alert_id is not None else MCP_ALERTS_SUMMARY_ROWS
    return {"last_scan_at": iso_from_stored_utc(last_scan), "phase_counts": phase_counts, **_limited(rows, cap)}, last_epoch or None


def _forensic_flags(missing: list, ticker: Optional[str]) -> Optional[dict]:
    flags = get_forensic_flags()
    if flags is None:
        missing.append(ExpectedGap(f"Forensic flags are set by the next {job_label('forensic_scores_job')} run: forensic_flags is null"))
        return None
    held, watched, out = set(get_portfolio_tickers()), set(get_watchlist_only_tickers()), {}
    for group, members in (("held", held), ("watchlist", watched)):
        models: dict = {}
        for flagged, names in flags.items():
            if flagged in members and (ticker is None or flagged == ticker):
                for model in names:
                    models.setdefault(model, []).append(flagged)
        out[group] = models
    unjudged = [t for t in get_unjudged_forensic_tickers() if t in held | watched and (ticker is None or t == ticker)]
    if unjudged:
        missing.append(ExpectedGap(f"Forensic flags of {len(unjudged)} held or watched ticker(s) are set by the next {job_label('forensic_scores_job')} run: their absence from forensic_flags is not a clean result"))
    unknown = [t for t in get_industry_unknown_tickers() if t in held | watched and (ticker is None or t == ticker)]
    if unknown:
        missing.append(ExpectedGap(f"{len(unknown)} held or watched ticker(s) have no forensic flags because their industry is missing ({', '.join(unknown[:5])}{', ...' if len(unknown) > 5 else ''}): not judged, not a clean result"))
    return out


_DESCRIPTION_TEXT = "Recent alerts: those the dashboard raised in the last `days` days (default 7, at most 30), and the tickers the Market Trap & Recovery Monitor currently flags with their phase, and those with a forensic accounting flag. Without `ticker` the answer is a summary (capped lists, with the total and per-type count of every alert in the window) that fits the client's output limit; pass `ticker` to keep only that ticker's alerts and full rows, or `alert_id` (from a notification's id) for one alert in full. Reading only: nothing is sent or acknowledged."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_alerts", annotations=READ_ONLY, description=_DESCRIPTION)
def get_alerts(days: DaysArg = 7, alert_id: AlertIdArg = None, ticker: Optional[str] = None) -> dict[str, Any]:
    ticker = valid_ticker(ticker) if ticker is not None else None
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    missing: list[str] = []
    trap, last_scan_epoch = _trap_monitor(since, missing, ticker, alert_id)
    return envelope(
        {"days": days, "since": iso_from_stored_utc(since), "summary": ticker is None, "notifications": _notifications(since, alert_id, ticker), "trap_monitor": trap,
         **({} if alert_id is not None else {"forensic_flags": _forensic_flags(missing, ticker)})},
        as_of=last_scan_epoch, units=_INLINE_UNITS, missing=missing, stale_after_seconds=TRAP_SCAN_STALE_AFTER_SECONDS,
        job_id=TRAP_MONITOR_JOB_ID,
    )
