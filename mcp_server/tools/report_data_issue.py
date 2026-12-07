import time
from typing import Annotated, Any, Optional

from pydantic import Field

from constants import MCP_REPORT_ARG_MAX_CHARS, MCP_REPORT_FIELD_MAX_CHARS
from .. import problems
from ..envelope import envelope, split_units
from ..server import DATA_REPORT, server
from .get_ticker_snapshot import TickerArg

_UNITS = {
    "logged": "true when the report was stored in the MCP problem log for the operator to triage",
    "merged": "true when an open report from this connection on the same tool, ticker and field, sent within the last hour, was replaced by this one's text; the operator sees one row with the newest text",
    "times_reported": "how many reports that row holds, this one included",
    "reports_left_this_hour": "reports this connection may still send in the rolling hour",
}


_DESCRIPTION_TEXT = "Reports data from a Dashboard tool that looks wrong, so the operator can fix the pipeline or clarify the tool. Call it after one retry or cross-check still shows the problem: `tool` is the tool that returned the value, `observed` what it returned, `why` why it looks wrong (the contradiction or the value you expected and its source), optional `ticker` and `field`. It writes only the MCP problem log (no Dashboard data); do not report freshness markers, pending_features or missing entries, which the log already records."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _UNITS)


@server.tool(name="report_data_issue", annotations=DATA_REPORT, description=_DESCRIPTION)
def report_data_issue(
    tool: Annotated[str, Field(max_length=64)],
    observed: Annotated[str, Field(max_length=MCP_REPORT_ARG_MAX_CHARS)],
    why: Annotated[str, Field(max_length=MCP_REPORT_ARG_MAX_CHARS)],
    ticker: Optional[TickerArg] = None,
    field: Annotated[Optional[str], Field(max_length=MCP_REPORT_FIELD_MAX_CHARS)] = None,
) -> dict[str, Any]:
    return envelope(problems.report(tool, ticker, field, observed, why), as_of=time.time(), units=_INLINE_UNITS, missing=[])
