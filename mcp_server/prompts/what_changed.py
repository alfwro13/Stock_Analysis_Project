from typing import Annotated

from pydantic import Field

from constants import MCP_CHANGES_MAX_DAYS, MCP_HOLDINGS_MAX_TICKERS

from ..server import server
from .shared import DATA_GAPS_SECTION, GROUND_RULES, policy_step


@server.prompt(
    name="what_changed", title="What changed since last week?",
    description="Summarises what changed over a period (default the last 7 days): alerts, signal and Buy Recommendation flips, big price moves for my holdings and watchlist, Heat Index, market regime, account values, trades and Watchlist or target changes. Read-only analysis.",
)
def what_changed(
    days: Annotated[int, Field(ge=1, le=MCP_CHANGES_MAX_DAYS, description=f"How many days back to look, 1 to {MCP_CHANGES_MAX_DAYS} (default 7)")] = 7,
) -> str:
    period = "the last week" if days == 7 else f"the last {days} day{'s' if days != 1 else ''}"
    return (
        f"Tell me what changed over {period}.\n\n"
        f"{GROUND_RULES}\n"
        "- Where a history starts inside the period (get_changes says so under missing), give the change from that date and say so; "
        "never treat a missing start as no change.\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        f"2. Call get_changes(days={days}) for every change the dashboard recorded in the period: alerts, signal flips, Buy "
        "Recommendation flips, big moves, Heat Index, market regime, Watchlist and target changes, transactions, account values and news counts.\n"
        '3. Call get_holdings(account="all", tickers=[<the tickers of the big moves, Buy Recommendation flips, signal flips and alerts in step 2, in that order>]) for the size of each position (not_held names those I only watch), so you can say how much each change matters to me. '
        f"Name at most {MCP_HOLDINGS_MAX_TICKERS} tickers, and skip the call when there are none.\n"
        "4. For the two or three changes that matter most (a big move or flip in a large position, a Heat Index tier change), call "
        "get_news(ticker=<ticker>) to find a likely reason. For an alert you want to explain, call get_alerts(alert_id=<its id>).\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Headline: the three changes that matter most to me, one line each, largest position first.\n"
        "2. My money: account value changes, trades I made, and the Heat Index change per scope with its tier, with figures and dates.\n"
        "3. Signals: System Verdict flips, Buy Recommendation flips and the largest score moves on tickers I hold or watch.\n"
        "4. Big moves: each move with its size against the ticker's normal move (sigma), and the likely reason where get_news gives one. "
        "A move with a null sigma has no volatility figure: say so instead of judging it.\n"
        "5. Market backdrop: changes in the market regime, market stress and Fear & Greed.\n"
        "6. Alerts and housekeeping: alert counts by type and the notable ones, and Watchlist or Position Target changes with who made them (source).\n"
        "7. What to look at next: at most three follow-ups, such as a prompt to run (Explain this alert, Pre-trade check, Clean up targets) or a level to watch. \"Nothing\" is a valid answer.\n"
        f"8. {DATA_GAPS_SECTION}"
    )
