import json
import logging
import math
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from mcp.server.mcpserver.exceptions import ToolError

from config import load_config
from constants import (
    MCP_RESEARCH_REUSE_SECONDS, MCP_RESEARCH_RUN_TTL_SECONDS, MCP_RESEARCH_TICKER_PAUSE_SECONDS,
)
from db import mcp_write_log as log
from utils import ignored_tickers_set, is_excluded_from_yahoo_fetch

from . import caller as caller_context, keys, oauth, writes
from .envelope import iso_from_stored_utc
from .scope import valid_ticker

logger = logging.getLogger(__name__)

KIND = "research_ticker"
RESEARCH_NOT_ENABLED = "Research is not enabled for this connection (Settings → MCP Server → MCP Research)."
RESEARCH_OFF = "Research is turned off (a limit is 0) in Settings → MCP Server → MCP Research."
NO_TICKERS = "Give at least one ticker."
SECONDS_PER_TICKER = 60

_FINAL = ("done", "failed", "cancelled", "skipped")
_lock = threading.Lock()
_runs: dict = {}
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-research")
_last_end = 0.0


@dataclass
class Item:
    ticker: str
    status: str
    reason: Optional[str] = None
    change_id: Optional[str] = None
    steps: list = field(default_factory=list)


@dataclass
class Run:
    id: str
    who: caller_context.Caller
    items: list
    created: float
    updated: float
    cancel: threading.Event = field(default_factory=threading.Event)


def _allowed(who: caller_context.Caller) -> bool:
    """The switch and the connection's own flag, read live: a deleted key or revoked grant is not allowed."""
    if not load_config().get("MCP_RESEARCH_ENABLED"):
        return False
    return keys.research_allowed(who.credential_id) if who.kind == "key" else oauth.grant_research_allowed(who.credential_id)


def _caller() -> caller_context.Caller:
    who = caller_context.current.get()
    if who is None or not _allowed(who):
        raise ToolError(RESEARCH_NOT_ENABLED)
    return who


def _excluded_text(ticker: str) -> str:
    return f"{ticker} cannot be researched: it has no Yahoo Finance listing or is on the Ignored Tickers list."


def _check_caps(who: caller_context.Caller, asked: int, new: int, now: datetime) -> None:
    limits = load_config()["MCP_RESEARCH_LIMITS"]
    if 0 in limits.values():
        raise ToolError(RESEARCH_OFF)
    if asked > limits["tickers_per_call"]:
        raise ToolError(f"Too many tickers: at most {limits['tickers_per_call']} per call (Settings → MCP Server → MCP Research).")
    hour_used = log.research_count(writes._stamp(now - timedelta(hours=1)), (who.kind, who.credential_id))
    if hour_used + new > limits["tickers_per_hour"]:
        raise ToolError(
            f"Research limit reached: {limits['tickers_per_hour']} tickers per connection per rolling hour, "
            f"{max(0, limits['tickers_per_hour'] - hour_used)} left (Settings → MCP Server → MCP Research)."
        )
    day_used = log.research_count(writes._day_start(now))
    if day_used + new > limits["tickers_per_day"]:
        raise ToolError(
            f"Research limit reached: {limits['tickers_per_day']} tickers per UTC day across all connections, "
            f"{max(0, limits['tickers_per_day'] - day_used)} left (Settings → MCP Server → MCP Research)."
        )


def _prune(now: float) -> None:
    for run_id in [r.id for r in _runs.values() if run_state(r) != "working" and now - r.updated > MCP_RESEARCH_RUN_TTL_SECONDS]:
        del _runs[run_id]


def _in_flight() -> dict:
    return {i.ticker: i for r in _runs.values() for i in r.items if i.status in ("queued", "running")}


def start(tickers: list) -> Run:
    """Queues the tickers for one-at-a-time research on the research thread; the tool call returns at once."""
    from scheduling.scheduler_engine import mcp_write_claim, restore_in_progress

    who = _caller()
    wanted = list(dict.fromkeys(valid_ticker(t).upper() for t in tickers))
    if not wanted:
        raise ToolError(NO_TICKERS)
    ignored = ignored_tickers_set()
    for ticker in wanted:
        if is_excluded_from_yahoo_fetch(ticker, ignored):
            raise ToolError(_excluded_text(ticker))
    if restore_in_progress():
        raise ToolError(writes.RESTORING)
    now = writes._now()
    reuse_since = writes._stamp(now - timedelta(seconds=MCP_RESEARCH_REUSE_SECONDS))
    with _lock, mcp_write_claim() as claimed:
        if not claimed:
            raise ToolError(writes.RESTORING)
        _prune(time.time())
        in_flight = _in_flight()
        items = []
        for ticker in wanted:
            recent = log.latest_research(ticker)
            if ticker in in_flight:
                items.append(Item(ticker, "skipped", "already being researched for another request"))
            elif recent and recent["status"] == "executed" and recent["created_at"] >= reuse_since:
                items.append(Item(ticker, "skipped", f"researched at {iso_from_stored_utc(recent['created_at'])}; that result is current"))
            else:
                items.append(Item(ticker, "queued"))
        fresh = [i for i in items if i.status == "queued"]
        _check_caps(who, len(wanted), len(fresh), now)
        stamp = writes._stamp(now)
        for item in fresh:
            item.change_id = writes._new_id()
            log.insert({
                "id": item.change_id, "kind": KIND, "credential_kind": who.kind, "credential_id": who.credential_id,
                "ticker": item.ticker, "expected": "{}", "proposed": "{}", "summary": f"Research {item.ticker}",
                "status": "executing", "created_at": stamp, "expires_at": stamp,
            })
        moment = time.time()
        run = Run(secrets.token_urlsafe(24), who, items, moment, moment)
        _runs[run.id] = run
    if fresh:
        _executor.submit(_work, run)
    return run


def _work(run: Run) -> None:
    for item in run.items:
        if item.status != "queued":
            continue
        try:
            _research_one(run, item)
        except Exception as e:
            logger.error("MCP research run lost %s: %s", item.ticker, type(e).__name__)
            with _lock:
                if item.status not in _FINAL:
                    item.status, item.reason = "failed", "an error stopped it"
                run.updated = time.time()


def _research_one(run: Run, item: Item) -> None:
    global _last_end
    from data_engine import refresh_single_ticker
    from data_sources.earnings import research_uk_earnings
    from scheduling.scheduler_engine import mcp_write_claim

    run.cancel.wait(max(0.0, _last_end + MCP_RESEARCH_TICKER_PAUSE_SECONDS - time.monotonic()))
    if not _allowed(run.who):
        cancel(run, "research was switched off for this connection", "not_allowed")
        return
    with mcp_write_claim() as claimed:
        with _lock:
            if item.status != "queued":
                return
            item.status = "running" if claimed else "failed"
            item.reason = None if claimed else "a restore started"
            run.updated = time.time()
        if not claimed:
            log.finish(item.change_id, "failed", failure_reason="restoring")
            return
        steps = None
        try:
            research_uk_earnings(item.ticker)
        except Exception as e:
            logger.error("LSE Data earnings step of the MCP research of %s failed: %s", item.ticker, type(e).__name__)
        try:
            steps = refresh_single_ticker(item.ticker)
        except Exception as e:
            logger.error("MCP research of %s failed: %s", item.ticker, type(e).__name__)
        _last_end = time.monotonic()
        _complete(run, item, steps)


def _complete(run: Run, item: Item, steps: Optional[list]) -> None:
    done = sum(1 for s in steps or () if s["result"] == "done")
    with _lock:
        item.steps = steps or []
        item.status = "done" if done else "failed"
        item.reason = None if done else ("an error stopped it" if steps is None else "no step could be refreshed")
        run.updated = time.time()
    if done:
        log.finish(item.change_id, "executed", executed_at=writes._stamp(writes._now()), new_state=json.dumps({"steps": item.steps}))
    else:
        log.finish(item.change_id, "failed", failure_reason="error" if steps is None else "nothing_refreshed", new_state=json.dumps({"steps": item.steps}))


def cancel(run: Run, reason: str = "cancelled before it started", failure_reason: str = "cancelled") -> None:
    """Cooperative: queued tickers are dropped at once, a ticker being researched finishes."""
    with _lock:
        run.cancel.set()
        dropped = [i for i in run.items if i.status == "queued"]
        for item in dropped:
            item.status, item.reason = "cancelled", reason
        run.updated = time.time()
    for item in dropped:
        log.finish(item.change_id, "failed", failure_reason=failure_reason)


def stop_all() -> None:
    """App shutdown: drops every queued ticker so the research thread does not hold the exit; a ticker being researched still finishes."""
    with _lock:
        runs = list(_runs.values())
    for run in runs:
        cancel(run)


def get_run(run_id: str, who: Optional[caller_context.Caller]) -> Optional[Run]:
    """Only the connection that started a run can read or cancel it."""
    with _lock:
        _prune(time.time())
        run = _runs.get(run_id)
    if run is None or who is None or (run.who.kind, run.who.credential_id) != (who.kind, who.credential_id):
        return None
    return run


def run_state(run: Run) -> str:
    """working, cancelled (stopped before every ticker ran) or completed."""
    if any(i.status in ("queued", "running") for i in run.items):
        return "working"
    return "cancelled" if run.cancel.is_set() and not any(i.status == "done" for i in run.items) else "completed"


def _counts(run: Run) -> dict:
    return {s: sum(1 for i in run.items if i.status == s) for s in ("queued", "running") + _FINAL}


def status_message(run: Run) -> str:
    counts = _counts(run)
    finished = sum(counts[s] for s in _FINAL)
    if run_state(run) != "working":
        parts = [f"{counts[s]} {s}" for s in _FINAL if counts[s]]
        return "Research finished: " + ", ".join(parts) + "."
    running = next((i.ticker for i in run.items if i.status == "running"), None)
    doing = f"researching {running}" if running else "waiting for the research thread"
    return f"{finished} of {len(run.items)} tickers finished; {doing}."


def _queue_ahead(run: Run) -> int:
    with _lock:
        return sum(1 for r in _runs.values() if r.created < run.created for i in r.items if i.status in ("queued", "running"))


def estimated_minutes(run: Run) -> int:
    left = sum(1 for i in run.items if i.status in ("queued", "running")) + _queue_ahead(run)
    return math.ceil(left * (SECONDS_PER_TICKER + MCP_RESEARCH_TICKER_PAUSE_SECONDS) / 60)


def run_data(run: Run) -> dict:
    with _lock:
        tickers = [
            {
                "ticker": i.ticker, "status": i.status, "reason": i.reason, "change_id": i.change_id,
                "steps": [{"step": s["step"], "label": s["label"], "result": s["result"], "reason": s["reason"]} for s in i.steps],
            }
            for i in run.items
        ]
    return {
        "run_id": run.id, "state": run_state(run), "status_message": status_message(run),
        "estimated_minutes": estimated_minutes(run) if run_state(run) == "working" else 0, "tickers": tickers,
    }


def ticker_research(ticker: str) -> Optional[dict]:
    """The newest on-demand research of a ticker: in flight from memory, else its last logged run; None when never researched."""
    with _lock:
        item = _in_flight().get(ticker)
        if item is not None:
            return {"status": item.status, "researched_at": None, "steps": None}
    row = log.latest_research(ticker)
    if row is None:
        return None
    state = json.loads(row["new_state"]) if row.get("new_state") else {}
    status = {"executed": "done", "executing": "interrupted"}.get(row["status"], "failed")
    return {
        "status": status, "researched_at": iso_from_stored_utc(row.get("executed_at") or row["created_at"]),
        "reason": row.get("failure_reason"),
        "steps": {r: sum(1 for s in state.get("steps", []) if s["result"] == r) for r in ("done", "skipped", "failed")},
    }
