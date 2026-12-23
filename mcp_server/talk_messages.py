import logging
import threading
from datetime import timedelta

from mcp.server.mcpserver.exceptions import ToolError

from notifications import nextcloud_talk
from config import load_config
from constants import MCP_TALK_LOG_SUMMARY_CHARS, MCP_TALK_MESSAGE_MAX_CHARS
from db import mcp_write_log as log
from notifications.notification_engine import notify
from utils import clean_display_text

from . import caller as caller_context, keys, oauth, writes

logger = logging.getLogger(__name__)

KIND = "talk_message"
SOURCE = "mcp_talk_message"
MESSAGE_TYPE = "MCP Talk Message"
TALK_NOT_ENABLED = "Talk messages are not enabled for this connection (Settings → MCP Server)."
TALK_NOT_CONFIGURED = "Nextcloud Talk is not set up for the MCP bot (Settings → Nextcloud Talk Webhooks)."
TALK_REJECTED = "Nextcloud Talk rejected the message (check the MCP bot is a participant of the conversation); it was not sent."
TALK_EMPTY = "The message is empty."
TALK_TOO_LONG = f"The message is longer than {MCP_TALK_MESSAGE_MAX_CHARS} characters; shorten it or split it."
TALK_OFF = "Talk messages are turned off (limit 0) in Settings → MCP Server."

_talk_lock = threading.Lock()


def _talk_limit_text(limit: int) -> str:
    return f"Talk message limit reached: {limit} per connection per rolling hour (Settings → MCP Server)."


def _caller() -> caller_context.Caller:
    who = caller_context.current.get()
    if who is None or not load_config().get("MCP_TALK_ENABLED"):
        raise ToolError(TALK_NOT_ENABLED)
    allowed = keys.talk_allowed(who.credential_id) if who.kind == "key" else oauth.grant_talk_allowed(who.credential_id)
    if not allowed:
        raise ToolError(TALK_NOT_ENABLED)
    return who


def _reserve(who: caller_context.Caller, summary: str) -> tuple:
    """Checks the hourly cap and logs the message as executing in one step, so concurrent calls of a connection cannot pass the cap together; returns (change_id, messages left)."""
    with _talk_lock:
        limit = load_config()["MCP_TALK_MESSAGES_PER_HOUR"]
        if limit == 0:
            raise ToolError(TALK_OFF)
        now = writes._now()
        used = log.count_since(who.kind, who.credential_id, KIND, writes._stamp(now - timedelta(hours=1)))
        if used >= limit:
            raise ToolError(_talk_limit_text(limit))
        stamp = writes._stamp(now)
        change_id = writes._new_id()
        log.insert({
            "id": change_id, "kind": KIND, "credential_kind": who.kind, "credential_id": who.credential_id, "ticker": None,
            "expected": "{}", "proposed": "{}", "summary": summary, "status": "executing", "created_at": stamp, "expires_at": stamp,
        })
    return change_id, limit - used - 1


def send(message: str) -> dict:
    """Posts the message to Nextcloud Talk as the MCP bot; the text is the model's, so the change log, the app log and the in-app notification keep only a one-line clip."""
    from scheduling.scheduler_engine import mcp_write_claim, restore_in_progress

    who = _caller()
    text = message.strip()
    summary = clean_display_text(text, MCP_TALK_LOG_SUMMARY_CHARS)
    if summary is None:
        raise ToolError(TALK_EMPTY)
    if len(text) > MCP_TALK_MESSAGE_MAX_CHARS:
        raise ToolError(TALK_TOO_LONG)
    if not nextcloud_talk.is_configured({}, nextcloud_talk.MCP_SENDER):
        raise ToolError(TALK_NOT_CONFIGURED)
    if restore_in_progress():
        raise ToolError(writes.RESTORING)
    with mcp_write_claim() as claimed:
        if not claimed:
            raise ToolError(writes.RESTORING)
        change_id, left = _reserve(who, summary)
        try:
            delivered = notify(SOURCE, MESSAGE_TYPE, summary, nextcloud_text=text, sender=nextcloud_talk.MCP_SENDER)
        except Exception as e:
            logger.error("MCP Talk message %s failed: %s", change_id, type(e).__name__)
            log.finish(change_id, "failed", failure_reason="send_failed")
            raise ToolError(writes.FAILED)
        if delivered in ("rejected", "not_configured"):
            log.finish(change_id, "failed", failure_reason="talk_rejected" if delivered == "rejected" else "not_configured")
            raise ToolError(TALK_REJECTED if delivered == "rejected" else TALK_NOT_CONFIGURED)
        writes.record_done(change_id, executed_at=writes._stamp(writes._now()))
    return {"status": delivered, "change_id": change_id, "characters": len(text), "messages_left_this_hour": left}
