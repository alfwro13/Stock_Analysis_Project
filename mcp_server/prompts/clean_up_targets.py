from typing import Annotated

from pydantic import Field

from constants import MCP_WATCHLIST_MAX_ROWS

from ..scope import ACCOUNT_ALL
from ..server import server
from .shared import DATA_GAPS_SECTION, TARGET_CHANGE_RULES, policy_step, scope_text, valid_scope

WATCHLIST = "watchlist"
FAR_FROM_PRICE = 0.35  # a target further than this from the price rarely fires on anything but a regime change
MAX_SNAPSHOTS = 10


def _scope(account: str) -> str:
    return WATCHLIST if account.strip().lower() == WATCHLIST else valid_scope(account)


@server.prompt(
    name="clean_up_targets", title="Clean up targets",
    description="Reviews every low and high Position Target (crossed, far from the price, at odds with the data, or missing) and suggests changes; a change is made only for the rows my own later message asks for.",
)
def clean_up_targets(
    account: Annotated[str, Field(description='"all" (default: every Trading account and the Watchlist), "watchlist", or a scope_id from get_accounts')] = ACCOUNT_ALL,
) -> str:
    scope = _scope(account)
    if scope == WATCHLIST:
        where, rows_step = "the Watchlist", (
            f'2. Call get_watchlist(scope="all", limit={MCP_WATCHLIST_MAX_ROWS}, view="targets") for every watched ticker with its '
            "price and position_targets; call it again with offset until every ticker is covered.\n"
        )
    else:
        watch = (
            f'Call get_watchlist(scope="all", limit={MCP_WATCHLIST_MAX_ROWS}, view="targets") for the Watchlist\'s own targets '
            '(account "watchlist"), again with offset until every ticker is covered.'
        ) if scope == ACCOUNT_ALL else "The Watchlist is out of scope."
        where = f"{scope_text(scope)} and the Watchlist" if scope == ACCOUNT_ALL else scope_text(scope)
        rows_step = (
            f'2. Call get_holdings(account="{scope}") for every position with its position_targets '
            f"(its account's scope_id is the account to change against) and its ticker's market_price under tickers. {watch}\n"
        )
    return (
        f"Clean up my Position Targets. Scope: {where}.\n\n"
        f"{TARGET_CHANGE_RULES}\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        f"{rows_step}"
        "3. Sort every (account, ticker) row into one finding from the figures you already have:\n"
        "   - crossed: the price is at or below the low target, or at or above the high target, so it has fired or keeps firing;\n"
        f"   - far: a target more than {FAR_FROM_PRICE:.0%} away from the price, which will rarely fire on anything but a regime change;\n"
        "   - missing: no low and no high target (a get_holdings or get_watchlist row without position_targets has none). Only list these: no further calls;\n"
        "   - fine: none of the above.\n"
        f"4. Call get_ticker_snapshot(ticker=<ticker>) for at most {MAX_SNAPSHOTS} tickers that have a target: crossed ones first, then far ones, then the fine ones nearest to firing. "
        "It gives the trend and 52-week range, atr_stop_loss, atr_pct, the analyst target_price and the ML price band (price_q10 / price_q90); base any new level on these, "
        "never on a round number. Call get_news(ticker=<ticker>) where a level depends on a recent event.\n"
        "5. Change a finding from fine to at odds with the data where the snapshot argues against the level: a high target well below the analyst target_price "
        "or the ML price band, or a low target inside the normal daily range (atr_pct) that would fire on noise.\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Targets reviewed: one table of every row that has a target (account, ticker, price, low, high, finding), each price in its quote currency with as_of; "
        "then the tickers with no target, by account, as a plain list, with an offer to suggest levels for the ones I name.\n"
        "2. Proposed changes: one table of the checked rows that are not fine: the current low and high, the proposed low and high or "
        "\"clear\", and the evidence for each with figures. Leave a row out when no tool gives you enough to choose a level, and say so; name the crossed and far rows you did not check.\n"
        "3. What to approve: ask me which rows to apply. After I name them, call change_position_target once per named row "
        "(account = the position's account scope_id, or \"watchlist\") and show me each result's summary and change_id.\n"
        f"4. {DATA_GAPS_SECTION}"
    )
