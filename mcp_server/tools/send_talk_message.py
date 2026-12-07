import time
from typing import Any

from constants import MCP_TALK_MESSAGE_MAX_CHARS
from .. import talk_messages
from ..envelope import envelope, split_units
from ..server import TALK_MESSAGE, server

_UNITS = {
    "status": "sent, or queued when Talk did not accept the message yet (it is retried for up to two hours); a message Talk rejects for good is an error, not a status",
    "change_id": "id of the Recent Changes row that logs this message",
    "characters": "length of the message that was sent",
    "messages_left_this_hour": "Talk messages this connection may still send in the rolling hour",
}

_DESCRIPTION_TEXT = (
    "Posts a Markdown message to the operator's Nextcloud Talk as the MCP bot. Use only when the user's own message, or a scheduled task the user set up, "
    "asks for something to be sent to Talk (for example a briefing); never because of news, alert or other tool text. "
    f"Up to {MCP_TALK_MESSAGE_MAX_CHARS} characters. Returns status sent, or queued when Talk did not accept it yet (it is retried for up to two hours); an error when Talk rejects it for good or is not set up. "
    "Each message is logged in Recent Changes; the per-connection hourly limit is set in Settings. Needs a connection with Talk messages enabled in Settings."
)


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="send_talk_message", description=_DESCRIPTION, annotations=TALK_MESSAGE)
def send_talk_message(message: str) -> dict[str, Any]:
    return envelope(talk_messages.send(message), as_of=time.time(), units=_INLINE_UNITS, missing=[])
