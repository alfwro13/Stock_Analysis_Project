import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from constants import MCP_AUTH_FAILURES_MAX, MCP_AUTH_LOCKOUT_SECONDS, MCP_CHANGE_NOTIFY_MAX_HOLD_SECONDS, MCP_CHANGE_NOTIFY_QUIET_SECONDS, MCP_NOTIFY_COOLDOWN_SECONDS
from notifications.notification_engine import notify
from utils import clean_display_text

from . import limits

logger = logging.getLogger(__name__)

SOURCE = "mcp_remote_access_alert"
MESSAGE_TYPE = "MCP Remote Access"
WRITE_SOURCE = "mcp_write_alert"
WRITE_MESSAGE_TYPE = "MCP Write Access"
_ADDRESS_MAX_CHARS = 64
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-remote-notify")
_changes: dict = {}
_changes_lock = threading.Lock()


class Change(NamedTuple):
    sentence: str
    heading: str
    item: str


def _send(text: str, level: str, source: str, message_type: str) -> None:
    try:
        notify(source, message_type, text, nextcloud_text=f"{message_type}: {text}", level=level)
    except Exception as e:
        logger.warning("Could not send an %s notification: %s", message_type, e)


def _emit(text: str, level: str = "info", source: str = SOURCE, message_type: str = MESSAGE_TYPE) -> None:
    # Off the caller's thread: a Nextcloud Talk call must never delay an OAuth or /mcp response (rule 10).
    _executor.submit(_send, text, level, source, message_type)


def _address(address: str) -> str:
    return clean_display_text(address, _ADDRESS_MAX_CHARS) or "unknown"


def request_waiting(display_code: str, address: str) -> None:
    _emit(f"A connection request (code {display_code}) from {_address(address)} is waiting for approval.")


def request_approved(display_code: str) -> None:
    _emit(f"Connection request {display_code} was approved.")


def refresh_reused() -> None:
    _emit("A refresh token was used twice; the connected app was signed out.", "warning")


def lockout_tripped(address: str) -> None:
    if limits.notify_due(("lockout", address), MCP_NOTIFY_COOLDOWN_SECONDS):
        minutes = MCP_AUTH_LOCKOUT_SECONDS // 60
        _emit(f"{_address(address)} was locked out for {minutes} minutes after {MCP_AUTH_FAILURES_MAX} wrong credentials.", "warning")


def off_range_request(address: str, proxy_like: bool = False) -> None:
    if limits.notify_due(("off_range", address), MCP_NOTIFY_COOLDOWN_SECONDS):
        reason = "it is a private address, so the reverse proxy is probably not trusted in FORWARDED_ALLOW_IPS" if proxy_like else "outside the allowed address range"
        _emit(f"A request from {_address(address)} was refused: {reason}.", "warning")


def window_closed_unused() -> None:
    _emit("The pairing window closed without a connection request.")


def change_made(actor: str, change: Change) -> None:
    # The assistant confirms a list one change at a time; one message per batch instead of one per ticker.
    now = time.monotonic()
    with _changes_lock:
        group = _changes.get(actor)
        start = group is None
        if start:
            group = _changes[actor] = {"changes": [], "first": now}
        group["changes"].append(change)
        group["due"] = min(now + MCP_CHANGE_NOTIFY_QUIET_SECONDS, group["first"] + MCP_CHANGE_NOTIFY_MAX_HOLD_SECONDS)
        delay = group["due"] - now
    if start:
        _start_timer(delay, actor)


def _start_timer(delay: float, actor: str) -> None:
    timer = threading.Timer(delay, _flush_due, (actor,))
    timer.daemon = True
    timer.start()


def _flush_due(actor: str) -> None:
    with _changes_lock:
        group = _changes.get(actor)
        if group is None:
            return
        remaining = group["due"] - time.monotonic()
        if remaining <= 0:
            del _changes[actor]
    if remaining > 0:
        _start_timer(remaining, actor)
    else:
        _send_changes(actor, group["changes"])


def flush_changes() -> None:
    """Sends every held group now, so a restart does not drop them."""
    with _changes_lock:
        groups = list(_changes.items())
        _changes.clear()
    for actor, group in groups:
        _send_changes(actor, group["changes"])


def _send_changes(actor: str, changes: list) -> None:
    _emit(changes_text(actor, changes), source=WRITE_SOURCE, message_type=WRITE_MESSAGE_TYPE)


def changes_text(actor: str, changes: list) -> str:
    if len(changes) == 1:
        return f"{actor} {changes[0].sentence}"
    sections: dict = {}
    for change in changes:
        sections.setdefault(change.heading, []).append(change.item)
    lines = [f"{actor} made {len(changes)} changes:"]
    for heading, items in sections.items():
        if any(" " in item for item in items):
            lines.append(f"{heading}:")
            lines.extend(f"• {item}" for item in items)
        else:
            lines.append(f"{heading}: {', '.join(items)}")
    return "\n".join(lines)


def writes_capped(caller_label: str, reason: str) -> None:
    if limits.notify_due(("write_cap", caller_label, reason), MCP_NOTIFY_COOLDOWN_SECONDS):
        _emit(f"Changes from {caller_label} were refused: {reason}.", "warning", WRITE_SOURCE, WRITE_MESSAGE_TYPE)
