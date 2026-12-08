import time
from typing import Any, Literal

from .. import writes
from ..envelope import envelope, split_units
from ..server import CHANGE_DESTRUCTIVE, server
from .get_ticker_snapshot import TickerArg

_UNITS = {
    "change_id": "pass to undo_change to reverse the change",
    "previous / new": "watched (true or false) before and after the change; a remove also lists the Position Target (targets) deleted with the ticker",
}

_DESCRIPTION_TEXT = (
    "Adds a ticker to the Watchlist or removes one from it, at once. A remove also deletes the ticker's Position Target. "
    + writes.CHANGE_RULE
)


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="change_watchlist", annotations=CHANGE_DESTRUCTIVE, description=_DESCRIPTION)
def change_watchlist(action: Literal["add", "remove"], ticker: TickerArg) -> dict[str, Any]:
    return envelope(writes.change_watchlist(action, ticker), as_of=time.time(), units=_INLINE_UNITS, missing=[])
