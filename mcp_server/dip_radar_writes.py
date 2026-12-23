import json
from datetime import date, timedelta
from typing import Optional

from mcp.server.mcpserver.exceptions import ToolError

from alerts.intraday_bottom_engine import MCP_ACTIVATED_BY, IntradayBottomEngine
from db.helpers import get_portfolio_watchlist_tickers

from . import events, writes

DIP_RADAR_SWITCH = "MCP_DIP_RADAR_ENABLED"
DIP_NO_DAYS = "Give days to start or extend a Dip Radar monitor."
DIP_NOT_FOLLOWED = "Dip Radar runs only on Portfolio and Watchlist tickers; add it with change_watchlist first."
DIP_NOT_ACTIVE = "Dip Radar is not running on that ticker."


def undo_plan(row: dict) -> tuple:
    """(expected, proposed, state, summary) of the undo of an executed Dip Radar change; writes._Refused when the restored expiry is past."""
    ticker = row["ticker"]
    expected, proposed = json.loads(row["new_state"]), json.loads(row["previous_state"])
    state = IntradayBottomEngine().monitor_state(ticker)
    summary = f"Undo the Dip Radar change on {ticker}: " + (
        f"run it until {_day_text(proposed['expire_date'])}." if proposed["active"] else "stop it."
    )
    if proposed["active"] and proposed["expire_date"] < writes._now().date().isoformat():
        raise writes._Refused("state_changed", writes.UNDO_STALE)
    return expected, proposed, state, summary


def _set_monitor(ticker: str, expected: dict, proposed: dict, resume: bool = False) -> tuple:
    engine = IntradayBottomEngine()
    state = engine.monitor_state(ticker)
    if not writes._matches(expected, state):
        raise writes._Refused("state_changed", writes.CHANGED)
    if proposed["active"]:
        if ticker not in get_portfolio_watchlist_tickers():
            raise writes._Refused("state_changed", DIP_NOT_FOLLOWED)
        engine.start_monitor(ticker, proposed["expire_date"], proposed["activated_by"], arm=not state["active"], resume=resume)
    else:
        engine.stop_monitor(ticker)
    return state, engine.monitor_state(ticker)


def _monitor_event(kind: str, ticker: str, previous: dict, new: dict) -> events.Change:
    if kind.startswith("undo_"):
        return events.Change(f"undid a Dip Radar change on {ticker}.", "Dip Radar changes undone", ticker)
    if kind == "dip_radar_stop":
        return events.Change(f"stopped Dip Radar on {ticker}.", "Dip Radar stopped", ticker)
    if previous["active"]:
        item = f"{ticker} to {_day_text(new['expire_date'])}" + ("" if new["activated_by"] == MCP_ACTIVATED_BY else " (your monitor)")
        return events.Change(f"extended Dip Radar on {item}.", "Dip Radar extended", item)
    item = f"{ticker} for {_monitor_days(new['expire_date'])} (until {_day_text(new['expire_date'])})"
    return events.Change(f"started Dip Radar on {item}.", "Dip Radar started", item)


def _day_text(iso_date: str) -> str:
    day = date.fromisoformat(iso_date)
    return f"{day:%a} {day.day} {day:%b}"


def _monitor_days(iso_date: str) -> str:
    days = (date.fromisoformat(iso_date) - writes._now().date()).days + 1
    return f"{days} day" + ("" if days == 1 else "s")


def change_dip_radar(action: str, ticker: str, days: Optional[int]) -> dict:
    who = writes._caller(DIP_RADAR_SWITCH)
    symbol = writes._subject(ticker)
    state = IntradayBottomEngine().monitor_state(symbol)
    yours = state["active"] and state["activated_by"] != MCP_ACTIVATED_BY
    if action == "stop":
        if not state["active"]:
            raise ToolError(DIP_NOT_ACTIVE)
        summary = f"Stop Dip Radar on {symbol}." + (" It is your monitor." if yours else "")
        return writes._apply(who, "dip_radar_stop", symbol, summary, state, {"active": False, "expire_date": None, "activated_by": None})
    if days is None:
        raise ToolError(DIP_NO_DAYS)
    if symbol not in get_portfolio_watchlist_tickers():
        raise ToolError(DIP_NOT_FOLLOWED)
    longest = writes._limits()["dip_radar_days"]
    if days > longest:
        raise ToolError(f"You may run a Dip Radar monitor for at most {longest} days.")
    expire = (writes._now().date() + timedelta(days=days - 1)).isoformat()
    if state["active"]:
        if expire <= state["expire_date"]:
            raise ToolError(f"Dip Radar already runs on that ticker until {_day_text(state['expire_date'])}.")
        summary = f"Extend Dip Radar on {symbol} to {_day_text(expire)}." + (" It is your monitor." if yours else "")
        proposed = {**state, "expire_date": expire}
    else:
        summary = f"Start Dip Radar on {symbol} for {_monitor_days(expire)} (until {_day_text(expire)})."
        proposed = {"active": True, "expire_date": expire, "activated_by": MCP_ACTIVATED_BY}
    return writes._apply(who, "dip_radar_start", symbol, summary, state, proposed, new_monitor=not state["active"])
