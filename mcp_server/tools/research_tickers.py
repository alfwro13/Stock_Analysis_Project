import time
from typing import Annotated, Any

from pydantic import Field

from constants import MCP_RESEARCH_LIMIT_BOUNDS
from .. import research
from ..envelope import envelope, split_units
from ..server import RESEARCH, server
from .get_ticker_snapshot import TickerArg

_UNITS = {
    "run_id": "id of this research request (with MCP Tasks it is also the task id)",
    "state": "working while a ticker is queued or being researched, then completed (or cancelled when stopped before any ticker ran)",
    "tickers": "per ticker: status queued, running, done (at least one step refreshed), failed, cancelled or skipped (with reason: researched in the last 30 minutes, or already being researched); steps lists each refresh step's result (done, skipped or failed) once the ticker finished",
    "estimated_minutes": "rough time until this request finishes, including requests queued before it; tickers run one at a time with a pause between them so Yahoo Finance is not hit in bursts",
    "change_id": "id of the Recent Changes row that logs the research of that ticker",
}

_DESCRIPTION_TEXT = (
    "Researches tickers on demand: fetches fresh Yahoo Finance data for each and runs the dashboard's engines on it (profile, prices, fundamentals, "
    "quant scan and signals, ML confidence, tail risk, sentiment, live quote, news, analyst estimates, forensic scores, Reverse DCF), so get_ticker_snapshot can then "
    "answer for a ticker outside the Portfolio and Watchlist, or one whose data is behind. It writes only the dashboard's shared data caches, never "
    "the Watchlist, Position Targets, settings, policy or ledger. Use find_ticker first when you have a company name rather than a ticker. "
    "A ticker takes about a minute and tickers run one at a time, so a call returns at once: with MCP Tasks you get a task to poll; otherwise "
    "the reply lists each ticker as queued, and get_ticker_snapshot's research part shows each ticker's progress and result. "
    "Limits per call, per connection per hour and per day are set in Settings; a ticker researched in the last 30 minutes is skipped (its data is current). "
    "Needs a connection with research enabled in Settings."
)


def result_envelope(run: research.Run) -> dict[str, Any]:
    return envelope(research.run_data(run), as_of=time.time(), units=_INLINE_UNITS, missing=[])


_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="research_tickers", description=_DESCRIPTION, annotations=RESEARCH)
def research_tickers(
    tickers: Annotated[list[TickerArg], Field(min_length=1, max_length=MCP_RESEARCH_LIMIT_BOUNDS["tickers_per_call"][1])],
) -> dict[str, Any]:
    return result_envelope(research.start(tickers))
