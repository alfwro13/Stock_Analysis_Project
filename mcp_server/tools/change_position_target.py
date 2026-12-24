import time
from typing import Annotated, Any, Literal, Optional

from pydantic import Field

from constants import MCP_TARGET_PRICE_MAX

from .. import writes
from ..envelope import envelope, split_units
from ..scope import AccountArg
from ..server import CHANGE, server
from .get_ticker_snapshot import TickerArg

TargetPriceArg = Annotated[Optional[float], Field(gt=0, le=MCP_TARGET_PRICE_MAX, allow_inf_nan=False)]

_UNITS = {
    "change_id": "pass to undo_change to reverse the change",
    "previous / new": "low_limit (buy) and high_limit (sell) before and after the change, in the ticker's quote currency (price.currency of get_ticker_snapshot; GBp means pence); null is unset",
}

_DESCRIPTION_TEXT = (
    "Sets or clears the low and/or high Position Target of one ticker in one account, at once: account is a Trading account scope_id from get_accounts or \"watchlist\", and the ticker must be held there or watched. Prices are in the ticker's quote currency (GBp means pence, not pounds); a limit far from the last price is refused. clear lists the limits to remove. "
    + writes.CHANGE_RULE
)


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="change_position_target", annotations=CHANGE, description=_DESCRIPTION)
def change_position_target(
    account: Annotated[AccountArg, Field(description='a Trading account scope_id from get_accounts, or "watchlist"')],
    ticker: TickerArg,
    low_limit: TargetPriceArg = None,
    high_limit: TargetPriceArg = None,
    clear: Annotated[Optional[list[Literal["low", "high"]]], Field(max_length=2)] = None,
) -> dict[str, Any]:
    return envelope(writes.change_target(account, ticker, low_limit, high_limit, clear), as_of=time.time(), units=_INLINE_UNITS, missing=[])
