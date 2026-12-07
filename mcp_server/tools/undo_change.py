import time
from typing import Annotated, Any

from pydantic import Field

from constants import MCP_WRITE_ID_ARG_MAX_CHARS

from .. import writes
from ..envelope import envelope, split_units
from ..server import CHANGE, server

_UNITS = {
    "change_id": "the id of this undo; undo_change on it is refused (an undo is not undone)",
    "previous / new": "the state before and after the undo",
}

_DESCRIPTION_TEXT = (
    "Reverses, at once, a change this connection made earlier (the change_id change_watchlist, change_position_target or change_dip_radar returned). Refused when the data changed since. "
    + writes.CHANGE_RULE
    + " Undoing a Dip Radar change needs Dip Radar allowed in Settings rather than the MCP Write Access switch."
)


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="undo_change", annotations=CHANGE, description=_DESCRIPTION)
def undo_change(change_id: Annotated[str, Field(max_length=MCP_WRITE_ID_ARG_MAX_CHARS)]) -> dict[str, Any]:
    return envelope(writes.undo_change(change_id), as_of=time.time(), units=_INLINE_UNITS, missing=[])
