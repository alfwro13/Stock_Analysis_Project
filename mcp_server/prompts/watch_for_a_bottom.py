from typing import Annotated, Optional

from pydantic import Field

from ..server import server
from ..tools.get_ticker_snapshot import TickerArg
from .shared import DATA_GAPS_SECTION, DIP_RADAR_RULES, policy_step, valid_ticker


@server.prompt(
    name="watch_for_a_bottom", title="Watch for a bottom",
    description="Finds the tickers worth owning that are still falling (or checks one ticker), starts Dip Radar monitors on those I follow and asks before adding others to my Watchlist. Ends with how the follow-up works.",
)
def watch_for_a_bottom(
    ticker: Annotated[Optional[TickerArg], Field(description="One ticker to watch; leave empty to find what is worth watching during this dip")] = None,
) -> str:
    ticker = None if ticker is None else valid_ticker(ticker)
    if ticker is None:
        ask = "What is worth buying during this dip? Watch the best candidates for a bottom."
        find = (
            "4. Call get_changes(days=7, sections=[\"big_moves\"]) for the big moves against each ticker's normal move on my Portfolio and Watchlist. "
            'For ideas I do not follow yet, call get_market_report(report="quality_on_sale"), get_market_report(report="mean_reversion") '
            'and find_candidates(goal="add_to_watchlist").\n'
            "5. For each candidate that is still falling, call get_ticker_snapshot(ticker=<ticker>) and get_news(ticker=<ticker>). "
            "Call get_holdings(tickers=[<the candidates I hold>]) once for the size of each position against the policy's caps; skip it when I hold none of them. "
            "Drop a broken story (an earnings miss with a guidance cut, an accounting or legal problem, a reason for owning it that no "
            "longer holds) and any ticker already rebounding.\n"
            "6. Pick at most five worth owning, and no more than the free slots. "
        )
    else:
        ask = f"Should I watch {ticker} for a bottom before buying?"
        find = (
            f'4. Call get_changes(days=7, sections=["big_moves"]) and get_ticker_snapshot(ticker="{ticker}") to see how far it fell against its normal move '
            "and whether it is still falling; big_moves lists only the larger moves of Portfolio and Watchlist tickers, so judge a ticker it leaves out from the snapshot.\n"
            f'5. Call get_news(ticker="{ticker}"). Decide whether it is worth owning or a broken story (an earnings miss with a '
            "guidance cut, an accounting or legal problem, a reason for owning it that no longer holds).\n"
            "6. If it is worth owning and still falling, watch it. "
        )
    return (
        f"{ask}\n\n"
        f"{DIP_RADAR_RULES}\n\n"
        "Dip Radar alerts when an intraday capitulation bottom forms: a timing signal, never a reason to own a ticker. "
        "Only a ticker worth owning gets a monitor.\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        "2. Call get_dip_radar() for the monitors already running and the limits (mcp_may_start, mcp_monitors_running, "
        "mcp_monitors_max, days_max).\n"
        "3. Call get_market_regime(). A broad selloff or a very high VIX percentile means a bottom may take longer; so may a Significant bearish or volatile seasonal window open now.\n"
        f"{find}"
        "Start a monitor on a Portfolio or Watchlist ticker with change_dip_radar(action=\"start\", ticker=<ticker>, days=7), never more "
        "than days_max. For a ticker I do not follow, ask me whether to add it to the Watchlist and watch it.\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Monitors started: ticker, why it is worth owning, how far it fell against its normal move, why it may not have "
        "bottomed yet, monitored until, change_id.\n"
        "2. Worth watching if you agree: tickers I do not follow yet, with the same reasons.\n"
        "3. Dropped: each candidate left out and why.\n"
        "4. Follow-up: an alert reaches me when a bottom forms, every answer's dip_radar field lists the running monitors, "
        "and the prompt Follow up on Dip Radar gives the verdict.\n"
        f"5. {DATA_GAPS_SECTION}"
    )
