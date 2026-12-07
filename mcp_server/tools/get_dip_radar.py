import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import time_engine
from accounts.accounts_engine import native_currencies
from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, monitor_overview, scan_epoch
from config import load_config
from constants import MCP_DIP_RADAR_RECENT_DAYS, MCP_DIP_RADAR_SCAN_STALE_SECONDS
from db.mcp_write_log import dip_radar_start
from markets.market_session_helpers import is_exchange_open, is_quote_settled

from ..envelope import envelope, iso_from_stored_utc, iso_utc, split_units
from ..server import READ_ONLY, server

_UNITS = {
    "monitors": "Dip Radar monitors running now, the operator's and those started over MCP; started_by is mcp or you. change_id is the change_id of the MCP start in Recent Changes (null for the operator's monitors). started and expires are dates (UTC); the monitor runs through the expires day. alert_armed is true while the next bottom signal will send an alert; last_fired_at is the UTC time of the last alert (null if none). currency is the quote currency of the ticker (GBp = pence)",
    "ended": f"MCP-started monitors that stopped or expired, or fired an alert, in the last {MCP_DIP_RADAR_RECENT_DAYS} days; the same fields as monitors",
    "scan": "the latest scan of the ticker (one row per ticker, not a history); null when it has never been scanned. at is the UTC time of the scanned 1-minute bar (null when it cannot be read); a monitor whose market is shut keeps the scan of its last session. score is 0-100 (the intraday capitulation-bottom score; 65 or more is a bottom and sends the alert), bottoming is true at 65 or more, reasons is the app's own text for each condition met. price, bb_lower, vwap and vwap_lower are in the quote currency (GBp = pence); vwap_deviation is price minus VWAP in the quote currency (negative = below the day's average price); rsi is 0-100; vol_climax is true on a panic-selling volume spike",
    "limits": "mcp_may_start is true while Settings lets MCP start Dip Radar monitors; mcp_monitors_running counts the running MCP-started monitors against mcp_monitors_max, and days_max is the longest start or extension in days",
    "alerts": "an alert fires at most once per arming: the operator's monitors fire once, MCP-started monitors are re-armed at the end of each session and can fire again every session until they expire",
    "as_of": "UTC time of the newest scan listed",
}


def _now() -> float:
    return time.time()


def _row(m: dict, currency: str, now_stored: str) -> dict:
    mcp = m["activated_by"] == MCP_ACTIVATED_BY
    scan = None
    if m["scan_ts"] is not None:
        epoch = scan_epoch(m["ticker"], currency, m["scan_ts"])
        scan = {
            "at": None if epoch is None else iso_utc(epoch), "price": m["current_price"], "score": m["reversal_score"],
            "bottoming": m["is_bottoming"], "reasons": m["reasons"], "rsi": m["rsi"], "bb_lower": m["bb_lower"], "vwap": m["vwap"],
            "vwap_lower": m["vwap_lower"], "vwap_deviation": m["vwap_deviation"], "vol_climax": m["vol_climax"],
        }
    return {
        "ticker": m["ticker"], "started_by": "mcp" if mcp else "you",
        "change_id": (dip_radar_start(m["ticker"], now_stored) or {}).get("id") if mcp else None,
        "started": m["date_added"], "expires": m["expire_date"], "alert_armed": bool(m["armed"]),
        "last_fired_at": iso_from_stored_utc(m["last_fired_utc"]), "currency": currency, "scan": scan,
    }


def _market_open(ticker: str, currency: str) -> bool:
    exchange = time_engine.ticker_exchange(ticker, currency)
    return is_exchange_open(exchange) and is_quote_settled(exchange)


def _last_session(ticker: str, currency: str) -> Optional[tuple[str, float]]:
    """The market's latest closed session (local YYYY-MM-DD) and the UTC epoch of its last scannable bar: the close less the feed's quote delay, since scanning stops at the close."""
    exchange = time_engine.ticker_exchange(ticker, currency)
    day = time_engine.session_neighbours(exchange)["last_session"]
    if day is None:
        return None
    delay = time_engine.EXCHANGE_HOURS.get(exchange, {}).get("quote_delay_minutes", 0) * 60
    return day.isoformat(), time_engine.session_close_utc(exchange, day).timestamp() - delay


_DESCRIPTION_TEXT = "Dip Radar watches a ticker intraday for a capitulation bottom and scores it 0-100 (an alert fires at 65 or more). Lists every running monitor, the operator's and those you started over MCP, with its latest score, the reasons behind it and the RSI, Bollinger and VWAP figures, plus the MCP-started monitors that ended or fired in the last 2 days. Call it to follow up on the monitors you started over MCP: report each one's score, whether it shows a bottom and what the reasons say, then check the ticker with get_ticker_snapshot. Reading only: use change_dip_radar to start, extend or stop a monitor."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="get_dip_radar", annotations=READ_ONLY, description=_DESCRIPTION)
def get_dip_radar() -> dict[str, Any]:
    now = _now()
    now_stored = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    since = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=MCP_DIP_RADAR_RECENT_DAYS)).date().isoformat()
    overview = monitor_overview(since)
    currencies = native_currencies([m["ticker"] for m in overview])
    monitors, ended, missing, late, short, newest = [], [], [], [], [], None
    for m in overview:
        currency = currencies.get(m["ticker"], "")
        row = _row(m, currency, now_stored)
        (monitors if m["is_active"] else ended).append(row)
        epoch = None if row["scan"] is None else scan_epoch(m["ticker"], currency, m["scan_ts"])
        if epoch is not None and (newest is None or epoch > newest):
            newest = epoch
        if not m["is_active"]:
            continue
        if _market_open(m["ticker"], currency):
            if row["scan"] is None:
                missing.append(f"{m['ticker']} has no Dip Radar scan yet although its market is open")
            elif epoch is not None and now - epoch > MCP_DIP_RADAR_SCAN_STALE_SECONDS:
                late.append(m["ticker"])
            continue
        session = _last_session(m["ticker"], currency)
        if session is None:
            continue
        day, last_bar = session
        ran_all_session = m["date_added"] < day
        if row["scan"] is None:
            if ran_all_session:
                missing.append(f"{m['ticker']} has no Dip Radar scan from its last session ({day}) although its monitor was running")
        elif epoch is not None and (ran_all_session or m["scan_ts"][:10] == day) and last_bar - epoch > MCP_DIP_RADAR_SCAN_STALE_SECONDS:
            short.append(m["ticker"])
    config = load_config()
    limits = config["MCP_WRITE_LIMITS"]
    data = {
        "monitors": monitors, "ended": ended,
        "limits": {
            "mcp_may_start": bool(config["MCP_DIP_RADAR_ENABLED"]), "mcp_monitors_max": limits["dip_radar_monitors"],
            "mcp_monitors_running": sum(1 for r in monitors if r["started_by"] == "mcp"), "days_max": limits["dip_radar_days"],
        },
    }
    minutes = MCP_DIP_RADAR_SCAN_STALE_SECONDS // 60
    reasons = []
    if late:
        reasons.append(f"the latest Dip Radar scan of {', '.join(late)} is more than {minutes} minutes old while its market is open")
    if short:
        reasons.append(f"the latest Dip Radar scan of {', '.join(short)} is from more than {minutes} minutes before its market's last close, so the end of that session was not scanned")
    reason = f"Older than expected: {'; '.join(reasons)}." if reasons else None
    return envelope(data, as_of=newest, units=_INLINE_UNITS, missing=missing, behind=bool(reasons), behind_reason=reason)
