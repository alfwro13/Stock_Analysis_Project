import asyncio
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from mcp.server.mcpserver.exceptions import ToolError

from config import load_config
from constants import (
    MCP_AUDIT_TEXT_MAX_CHARS, MCP_PROBLEM_BODY_MAX_BYTES, MCP_PROBLEM_MERGE_SECONDS, MCP_PROBLEM_RESOLUTION_MAX_CHARS, MCP_PROBLEM_ROWS,
    MCP_PROBLEM_STATUSES, MCP_PROBLEM_TEXT_MAX_CHARS, MCP_REPORT_FIELD_MAX_CHARS, MCP_REPORT_PART_MAX_CHARS,
)
from db import mcp_problems as db_mcp_problems
from utils import clean_display_text, is_valid_ticker

from . import audit, caller, keys, writes
from .envelope import iso_from_stored_utc
from .server import INVALID_ARGUMENTS, server

logger = logging.getLogger(__name__)

TOOL_ERROR, BEHIND, MISSING, ASSISTANT_REPORT = "tool_error", "behind", "missing", "assistant_report"
KINDS = (TOOL_ERROR, BEHIND, MISSING, ASSISTANT_REPORT)
STATUSES = MCP_PROBLEM_STATUSES
REPORTS_OFF = "Reports are turned off: the report limit in Settings → MCP Server (Problems) is 0"
REPORT_UNKNOWN_TOOL = "tool must be the name of a tool in tools/list"
REPORT_BAD_TICKER = "ticker is not a valid ticker symbol"
REPORT_EMPTY = "observed and why must each say something"
REPORT_NO_CONNECTION = "Reports need a named MCP key or a Remote Access grant"
UNEXPECTED_ERROR = "Unexpected error"
UNKNOWN_TOOL = "Unknown tool"
UNKNOWN_TOOL_NAME = "(unknown tool)"  # stored instead of a name the caller chose, which the server does not register
_PREFIX = "Error executing tool"

_report_lock = threading.Lock()


def _first_text(result: dict) -> Optional[str]:
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        return content[0]["text"]
    return None


def _error_text(raw: Optional[str], tool: str) -> str:
    """Our own ToolError text as is; the SDK texts that can echo an argument value or a tool name become fixed words (rule 23)."""
    if not raw:
        return UNEXPECTED_ERROR
    if "validation error" in raw:
        return INVALID_ARGUMENTS
    if raw.startswith("Unknown tool"):
        return UNKNOWN_TOOL
    own = raw[len(f"{_PREFIX} {tool}: "):] if raw.startswith(f"{_PREFIX} {tool}: ") else raw
    if own.startswith(_PREFIX):
        return UNEXPECTED_ERROR
    return own


def _envelope(result: dict) -> Optional[dict]:
    raw = _first_text(result)
    try:
        payload = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def parse(body: bytes, tool: str) -> List[Tuple[str, str]]:
    """(kind, text) of every problem in one tools/call answer: fixed error texts, freshness reasons and missing entries (app-built text that may name tickers or accounts), never an argument value."""
    message = json.loads(body)
    result = message.get("result") if isinstance(message, dict) else None
    if not isinstance(result, dict):
        return []
    problems = []
    if result.get("isError") is True:
        problems.append((TOOL_ERROR, _error_text(_first_text(result), tool)))
    else:
        envelope = _envelope(result)
        if envelope is not None:
            freshness = envelope.get("freshness")
            if isinstance(freshness, dict) and freshness.get("status") == "behind" and isinstance(freshness.get("reason"), str):
                problems.append((BEHIND, freshness["reason"]))
            missing = envelope.get("missing")
            if isinstance(missing, list):
                problems.extend((MISSING, entry) for entry in missing if isinstance(entry, str))
    seen, unique = set(), []
    for kind, text in problems:
        text = clean_display_text(text, MCP_PROBLEM_TEXT_MAX_CHARS)
        if text and (kind, text) not in seen:
            seen.add((kind, text))
            unique.append((kind, text))
    return unique


def _store(credential_kind: str, credential_id: int, tool: str, body: bytes, now: datetime) -> None:
    try:
        problems = parse(body, tool)
    except Exception as e:
        logger.debug("Could not read an MCP answer for the problem log: %s", e)
        return
    unknown = any(kind == "tool_error" and text == UNKNOWN_TOOL for kind, text in problems)
    stored_tool = UNKNOWN_TOOL_NAME if unknown else clean_display_text(tool, MCP_AUDIT_TEXT_MAX_CHARS)
    for kind, text in problems:
        db_mcp_problems.record(credential_kind, credential_id, stored_tool, kind, text, now, MCP_PROBLEM_MERGE_SECONDS)


def capture(credential_kind: Optional[str], credential_id: Optional[int], tool: Optional[str], body: bytes) -> None:
    """Hands one tools/call answer to the audit writer thread, which reads it; the event loop never parses it."""
    if credential_kind is None or credential_id is None or not tool or not body or len(body) > MCP_PROBLEM_BODY_MAX_BYTES:
        return
    audit.submit_task(_store, credential_kind, credential_id, tool, body, datetime.now(timezone.utc))


def _report_limit_text(limit: int) -> str:
    return f"Report limit reached: {limit} per connection per rolling hour (Settings → MCP Server, Problems)"


def report(tool: str, ticker: Optional[str], field: Optional[str], observed: str, why: str) -> dict:
    """Stores the assistant's report of suspected wrong data as an open assistant_report row, or merges a repeat on the same tool, ticker and field into the open row (whose text becomes the newest report); the text is the model's, so it is clipped to one line and never trusted. The cap counts every report of the connection in the last hour (one `mcp_report_log` row each, merged or not) and the row is written in one step, under a restore claim, so concurrent calls of a connection cannot pass the cap together."""
    from scheduling.scheduler_engine import mcp_write_claim, restore_in_progress

    who = caller.current.get()
    if who is None:
        raise ToolError(REPORT_NO_CONNECTION)
    if tool not in registered_tools():
        raise ToolError(REPORT_UNKNOWN_TOOL)
    if ticker is not None and not is_valid_ticker(ticker):
        raise ToolError(REPORT_BAD_TICKER)
    observed_text = clean_display_text(observed, MCP_REPORT_PART_MAX_CHARS)
    why_text = clean_display_text(why, MCP_REPORT_PART_MAX_CHARS)
    if not observed_text or not why_text:
        raise ToolError(REPORT_EMPTY)
    limit = load_config()["MCP_REPORTS_PER_HOUR"]
    if limit == 0:
        raise ToolError(REPORTS_OFF)
    if restore_in_progress():
        raise ToolError(writes.RESTORING)
    with _report_lock, mcp_write_claim() as claimed:
        if not claimed:
            raise ToolError(writes.RESTORING)
        now = datetime.now(timezone.utc)
        used = db_mcp_problems.count_since(who.kind, who.credential_id, now - timedelta(hours=1))
        if used >= limit:
            raise ToolError(_report_limit_text(limit))
        times = db_mcp_problems.record(
            who.kind, who.credential_id, tool, ASSISTANT_REPORT, f"{observed_text} | Why: {why_text}", now, MCP_PROBLEM_MERGE_SECONDS,
            ticker=ticker.upper() if ticker else None, field=clean_display_text(field, MCP_REPORT_FIELD_MAX_CHARS), merge_on_text=False,
            report_event=True,
        )
    return {"logged": True, "merged": times > 1, "times_reported": times, "reports_left_this_hour": max(limit - used - 1, 0)}


def set_status(problem_id: int, status: str, resolution: Optional[str]) -> bool:
    return db_mcp_problems.set_status(problem_id, status, clean_display_text(resolution, MCP_PROBLEM_RESOLUTION_MAX_CHARS), datetime.now(timezone.utc))


def dismiss_open(problem_ids: list, resolution: Optional[str]) -> int:
    return db_mcp_problems.dismiss_open(sorted(set(problem_ids)), clean_display_text(resolution, MCP_PROBLEM_RESOLUTION_MAX_CHARS), datetime.now(timezone.utc))


def registered_tools() -> set:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def recent_problems(kinds: list, tool: Optional[str], connection: Optional[str], limit: int, statuses: Optional[list] = None) -> dict:
    """Rows and filter options of the Settings Problems table; connection is "<kind>:<id>"."""
    credential = None
    if connection:
        kind, _, raw_id = connection.partition(":")
        credential = (kind, int(raw_id))
    rows = db_mcp_problems.recent(limit, kinds, tool, credential, statuses or ())
    labels = keys.connection_labels(db_mcp_problems.credentials())
    return {
        "problems": [
            {
                "id": row["id"], "first_seen": iso_from_stored_utc(row["first_seen"]), "last_seen": iso_from_stored_utc(row["last_seen"]),
                "count": row["count"],
                "connection": labels.get((row["credential_kind"], row["credential_id"]), f"{row['credential_kind']} #{row['credential_id']}"),
                "tool": row["tool"], "kind": row["kind"], "text": row["text"], "ticker": row["ticker"], "field": row["field"],
                "status": row["status"], "resolution": row["resolution"],
                "resolved_at": iso_from_stored_utc(row["resolved_at"]),
            }
            for row in rows
        ],
        "tools": db_mcp_problems.tools(),
        "connections": [{"value": f"{k}:{i}", "label": label} for (k, i), label in labels.items()],
        "limit": limit,
    }
