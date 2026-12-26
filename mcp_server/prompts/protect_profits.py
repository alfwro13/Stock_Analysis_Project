from typing import Annotated

from pydantic import Field

from ..scope import ACCOUNT_ALL, AccountArg
from ..server import server
from .shared import DATA_GAPS_SECTION, TARGET_CHANGE_RULES, policy_step, scope_text, valid_scope


@server.prompt(
    name="protect_profits", title="Protect profits",
    description="Reads the market regime, sentiment and Heat Index against my winning positions and suggests a trailing-stop level, a trim or a move to Treasury Bills for each; a stop level is set as the low Position Target only after I approve it in chat.",
)
def protect_profits(
    account: Annotated[AccountArg, Field(description='"all" (default) or a scope_id from get_accounts')] = ACCOUNT_ALL,
) -> str:
    scope = valid_scope(account)
    return (
        f"Protect the profits in my positions. Scope: {scope_text(scope)}.\n\n"
        f"{TARGET_CHANGE_RULES}\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        f'2. Call get_holdings(account="{scope}") for each position\'s gain_pct, gain_value, allocation_pct, market_price and position_targets.\n'
        "3. Call get_market_regime() for the market regime, the VIX percentile and Fear & Greed sentiment.\n"
        "4. Call get_heat_index() for the Heat Index tier and the holdings that contribute most to it.\n"
        "5. Call get_alerts() for Trap Monitor phases (held true marks my holdings, listed first) and recent alerts on my holdings.\n"
        "6. For the positions with the largest gains, and any large position flagged in step 4 or 5, call get_ticker_snapshot(ticker=<ticker>) "
        "for the trend, 52-week range, atr_pct, atr_stop_loss and the ML price band (price_q10), and get_news(ticker=<ticker>) for recent events.\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Backdrop: the regime, VIX percentile, sentiment and Heat Index tier with as_of, and whether together they argue for protecting gains now.\n"
        "2. Positions worth protecting: one table (account, ticker, gain_pct, allocation_pct, current low target, evidence). "
        "Leave out positions with no real gain, and say so.\n"
        "3. Action per position, exactly one of: a trailing-stop level (a price below market_price from atr_stop_loss, atr_pct, the ML "
        "price band or a recent swing low, with the method named); a trim (what share to sell and why, as a suggestion only); moving "
        "the proceeds to UK Treasury Bills (a suggestion only); or leave it. A stop level never goes below a low target that is already "
        "set, because a trailing stop only moves up. Mind the policy's tax constraints before any trim.\n"
        "4. What to approve: ask me which stop levels to set. After I name them, call change_position_target(account=<the position's account scope_id>, "
        "ticker=<ticker>, low_limit=<level>) once per named row and show me each result's summary and change_id. Trims and Treasury Bills stay suggestions: I trade them myself.\n"
        f"5. {DATA_GAPS_SECTION}"
    )
