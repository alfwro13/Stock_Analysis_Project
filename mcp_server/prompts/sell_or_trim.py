from typing import Annotated

from pydantic import Field

from ..scope import ACCOUNT_ALL, AccountArg
from ..server import server
from .shared import DATA_GAPS_SECTION, TARGET_CHANGE_RULES, policy_step, scope_text, valid_scope


@server.prompt(
    name="sell_or_trim", title="Should I sell or trim?",
    description="Checks my holdings against the policy caps, the Heat Index, alerts and each candidate's data, then suggests what to sell, trim or keep, in which account wrapper, and where the proceeds go; a stop level is set as the low Position Target only after I approve it in chat.",
)
def sell_or_trim(
    account: Annotated[AccountArg, Field(description='"all" (default) or a scope_id from get_accounts')] = ACCOUNT_ALL,
) -> str:
    scope = valid_scope(account)
    heat_step = "Say which top_risk_contributors from step 5 the trim removes."
    if scope != ACCOUNT_ALL:
        heat_step += (
            f' Call pretrade_check(ticker=<any ticker held in this account>, side="sell", account="{scope}") once for this account\'s own Heat Index: '
            "a sell check gives the same answer for every ticker."
        )
    return (
        f"Tell me whether to sell or trim anything. Scope: {scope_text(scope)}.\n\n"
        f"{TARGET_CHANGE_RULES}\n\n"
        "A sale needs a reason that holds today: a broken cap, a broken story, a target reached or a risk I do not want. "
        "A rise alone is not a reason to sell, and a loss alone is not a reason to hold.\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        "2. Call get_accounts() for each account's name, type, value and cash; get_accounts has no wrapper field, so only the name tells the wrapper (ISA, Junior ISA, SIPP or pension, or taxable); when the name does not say, ask me, or mark it unknown and give no tax note for that account.\n"
        f'3. Call get_holdings(account="{scope}") for each position\'s weight, gain, overall_signal, composite_score, week change and position_targets. '
        "Mark every position whose price has crossed its high or low target or is within 5% of one.\n"
        "4. Call get_xray(account=\"all\"), then get_xray(account=<scope_id>) for each account with a breach, and list every cap that is broken or close to full with the figure and the limit.\n"
        "5. Call get_heat_index() for the tier and the five holdings that add most to it (top_risk_contributors: share of the portfolio's risk, highest correlation with another holding, distance to the ATR stop). Drawdown is a portfolio figure only.\n"
        "6. Call get_alerts() for Trap Monitor phases (held true marks my holdings, listed first), selloff flags and forensic flags on my holdings (a forensic flag is a statistical signal to check, not a finding), then get_alerts(ticker=<ticker>) for the full rows of a holding that has one.\n"
        "7. Call get_market_regime(); it sets how urgent a trim is, not whether to answer. A Significant open seasonal window can bear on when to trim, never on whether to.\n"
        "8. For each candidate from steps 3 to 6 (a crossed or near target, a broken cap, a top Heat Index contributor, a bearish overall_signal or composite_score, or an alert), "
        "call get_ticker_snapshot(ticker=<ticker>) for valuation, Reverse DCF, fundamentals, ML Confidence and price band, trend and ATR stop, analyst changes and EPS surprises, "
        "and get_news(ticker=<ticker>) for recent events. Decide whether the reason for owning it still holds.\n"
        "9. Size each action: the amount or share count to sell and the weight after it. To fix a cap, sell the least needed to get back within it, "
        "and trim the position that fixes the most caps at once. "
        f"{heat_step}\n"
        "10. Wrapper and tax: prefer trimming inside an ISA, Junior ISA or pension when it fixes the same cap. In a taxable account weigh the capital gains allowance, "
        "offsetting a gain against a loss, and selling to rebuy inside the ISA. Follow the policy's tax rules exactly and give no tax figure the tools do not show.\n"
        "11. Proceeds: say where the money goes: kept as the cash buffer, parked in UK Treasury Bills while waiting, or moved into a named buy that fills a gap "
        "(test that buy with pretrade_check(ticker=<ticker>, side=\"buy\"), passing account=<the scope_id of the account that buys> when one is named).\n"
        "12. Instead of selling: for a winner I want to keep, a raised low Position Target works as a trailing stop; suggest a level from the ATR stop, "
        "the ML price band or a recent swing low, never below a low target already set.\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Verdict: sell, trim or nothing today, in the format the policy asks for.\n"
        "2. Actions: one row per position: ticker, account and wrapper, action (sell, trim, hold or set a stop), amount or shares, weight before and after, "
        "the reason with its figure, the case against, the tax note and where the proceeds go.\n"
        "3. Caps: each cap, broken or within, before and after the actions.\n"
        "4. Holdings checked and kept: one line each on why no action.\n"
        "5. Confidence (low, medium, high) and what would change your mind.\n"
        "6. What to approve: ask me which stop levels to set. After I name them, call change_position_target(account=<the position's account scope_id>, "
        "ticker=<ticker>, low_limit=<level>) once per named row and show me each result's summary and change_id. Sales, trims and Treasury Bills stay suggestions: I trade them myself.\n"
        f"7. {DATA_GAPS_SECTION}"
    )
