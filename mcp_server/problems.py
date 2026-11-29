import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from constants import MCP_AUDIT_TEXT_MAX_CHARS, MCP_PROBLEM_BODY_MAX_BYTES, MCP_PROBLEM_MERGE_SECONDS, MCP_PROBLEM_ROWS, MCP_PROBLEM_TEXT_MAX_CHARS
from db import mcp_problems as db_mcp_problems
from utils import clean_display_text

from . import audit, keys
from .envelope import iso_from_stored_utc
from .server import server

logger = logging.getLogger(__name__)

TOOL_ERROR, BEHIND, MISSING = "tool_error", "behind", "missing"
KINDS = (TOOL_ERROR, BEHIND, MISSING)
INVALID_ARGUMENTS = "Invalid arguments"
UNEXPECTED_ERROR = "Unexpected error"
UNKNOWN_TOOL = "Unknown tool"
UNKNOWN_TOOL_NAME = "(unknown tool)"  # stored instead of a name the caller chose, which the server does not register
_PREFIX = "Error executing tool"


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
    payload = result.get("structuredContent")
    if not isinstance(payload, dict):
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


def registered_tools() -> set:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def recent_problems(kinds: list, tool: Optional[str], connection: Optional[str], limit: int) -> dict:
    """Rows and filter options of the Settings Problems table; connection is "<kind>:<id>"."""
    credential = None
    if connection:
        kind, _, raw_id = connection.partition(":")
        credential = (kind, int(raw_id))
    rows = db_mcp_problems.recent(limit, kinds, tool, credential)
    labels = keys.connection_labels(db_mcp_problems.credentials())
    return {
        "problems": [
            {
                "id": row["id"], "first_seen": iso_from_stored_utc(row["first_seen"]), "last_seen": iso_from_stored_utc(row["last_seen"]),
                "count": row["count"],
                "connection": labels.get((row["credential_kind"], row["credential_id"]), f"{row['credential_kind']} #{row['credential_id']}"),
                "tool": row["tool"], "kind": row["kind"], "text": row["text"],
            }
            for row in rows
        ],
        "tools": db_mcp_problems.tools(),
        "connections": [{"value": f"{k}:{i}", "label": label} for (k, i), label in labels.items()],
        "limit": limit,
    }
