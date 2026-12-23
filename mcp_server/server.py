import os

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
from mcp.types import CallToolResult, SubscriptionsListenRequestParams, TextContent, ToolAnnotations
from mcp_types.version import is_version_at_least
from pydantic import ValidationError

from . import caller
from .envelope import result_text
from .skills import Skills
from .tasks import Tasks

MCP_PATH = "/mcp"

FORM_PROTOCOL_VERSION = "2026-07-28"


def _state_principal(_ctx) -> str | None:
    """Ties a form's sealed retry state to the key or grant that started the call (the SDK default binds only SDK-verified tokens)."""
    who = caller.current.get()
    return f"{who.kind}:{who.credential_id}" if who is not None else None


def can_ask_form(ctx: Context) -> bool:
    """Forms only ride the stateless retry of protocol 2026-07-28+; older clients get the tool's usual error text."""
    version = ctx.protocol_version
    if version is None or not is_version_at_least(version, FORM_PROTOCOL_VERSION):
        return False
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


INVALID_ARGUMENTS = "Invalid arguments"
_ANY_TYPE = "a value of the type in the tool's input schema"
_TYPE_WORDS = {"integer": "a whole number", "number": "a number", "string": "text", "boolean": "true or false", "array": "a list"}


def _bounds(schema: dict) -> str:
    low, above, high = schema.get("minimum"), schema.get("exclusiveMinimum"), schema.get("maximum")
    if low is not None and high is not None:
        return f"from {low} to {high}"
    if above is not None and high is not None:
        return f"above {above} and at most {high}"
    if low is not None:
        return f"at least {low}"
    if above is not None:
        return f"above {above}"
    return f"at most {high}" if high is not None else ""


def _size(schema: dict, unit: str) -> str:
    low = schema.get("minLength", schema.get("minItems"))
    high = schema.get("maxLength", schema.get("maxItems"))
    if low is not None and high is not None:
        return f"of {low} to {high} {unit}"
    if high is not None:
        return f"of at most {high} {unit}"
    return f"of at least {low} {unit}" if low is not None else ""


def _describe(schema: dict) -> str:
    """The rule a schema sets, in words built only from the tool's own input schema, never from the rejected value or pydantic's text."""
    options = [option for option in schema.get("anyOf", [schema]) if option.get("type") != "null"]
    if len(options) != 1:
        return _ANY_TYPE
    option = options[0]
    if "enum" in option:
        return "one of " + ", ".join(str(value) for value in option["enum"])
    kind = option.get("type")
    words = _TYPE_WORDS.get(kind, _ANY_TYPE)
    if kind == "array":
        words = " ".join(part for part in (words, _size(option, "items")) if part)
        item = option.get("items")
        return f"{words}, each {_describe(item)}" if isinstance(item, dict) else words
    detail = _size(option, "characters") if kind == "string" else _bounds(option)
    return " ".join(part for part in (words, detail) if part)


def argument_error_text(input_schema: dict, error: ValidationError) -> str:
    """Per-field text for rejected tool arguments: the SDK's own text echoes the caller's values and library wording (rule 23)."""
    properties = input_schema.get("properties", {})
    errors = error.errors()
    parts = []
    for field in dict.fromkeys(err["loc"][0] for err in errors if err["loc"]):
        if field not in properties:
            continue
        if any(err["type"] == "missing" and err["loc"] == (field,) for err in errors):
            parts.append(f"{field} is required")
        else:
            parts.append(f"{field} must be {_describe(properties[field])}")
    return f"{INVALID_ARGUMENTS}: {'; '.join(parts)}." if parts else f"{INVALID_ARGUMENTS}."


class _Server(MCPServer):
    def tool(self, *args, **kwargs):
        """No output schema: a schema makes structuredContent mandatory, and some MCP clients show the model only the text, so the answer is sent once, as text."""
        return super().tool(*args, structured_output=False, **kwargs)

    async def call_tool(self, name, arguments, context=None):
        try:
            result = await self._tool_manager.call_tool(name, arguments, context, convert_result=False)
        except ToolError as exc:
            if isinstance(exc, UnexpectedToolError) or not isinstance(exc.__cause__, ValidationError):
                raise
            tool = self._tool_manager.get_tool(name)
            raise ToolError(f"Error executing tool {name}: {argument_error_text(tool.parameters, exc.__cause__)}") from exc.__cause__
        if isinstance(result, dict):
            return CallToolResult(content=[TextContent(type="text", text=result_text(result))])
        return result


_subscriptions = InMemorySubscriptionBus()
server = _Server(
    "MCP Server",
    instructions=(
        "Read-only view of the Quantamental Dashboard, except for a Watchlist add or remove and a Position Target change (and the undo of each), made only when the user's own message asks for one, Dip Radar monitors you may start, extend or stop yourself on Portfolio and Watchlist tickers within the operator's limits, report_data_issue, which logs suspected wrong data for the operator, research_tickers, which fetches data for tickers into shared data caches, and send_talk_message, which posts to the operator's Nextcloud Talk when asked. "
        "Before the first tool call of any question about the operator's portfolio, holdings, Watchlist, trades or markets, load "
        "this server's skill dashboard-guide (skill://dashboard-guide/SKILL.md) when your client supports MCP skills: it maps "
        "each question to the tools that answer it, in order; also load its skill investing-principles before recommending or sizing "
        "a trade, and the playbook skill it names for the question (what-to-buy, sell-or-trim, news-buy-ideas, policy-review, watch-for-a-bottom). "
        "When the user says \"Dash menu\", call get_dash_menu (skill dash-menu) and answer the question they pick with its playbook. "
        "Each answer (not get_investment_policy) carries as_of (newest data's time; parts have their own)"
        ", market_state, session, freshness, pending_features, and stale, incomplete, missing and expected markers. "
        "Field meanings (fraction or percent, currency; GBp is pence) are under Result fields in each tool's description, or in units for large tools. "
        "session.markets: trading_day = a session today; last_session = latest closed one; next_session = next after today. "
        "Judge data age by freshness.status, never age_seconds; a dated part has one only if it differs. market_closed means a market is shut today (weekend, holiday): "
        "data from its last session is current, nightly figures change after its next one; only status behind (stale true) is a problem. A feature in pending_features is "
        "new or was reset and has no data until the named job runs: say it is coming, not broken. "
        "A null value means unavailable, never zero. missing lists gaps that may be faults (incomplete is true exactly when it is non-empty). An expected entry explains a null that is correct by design (a recent listing, a "
        "ticker outside a feature's scope, data a later scheduled run brings): mention it when it matters, never as a fault. "
        "The operator's investment policy comes from get_investment_policy (same text as resource policy://investment-policy): "
        "call it before recommending a trade and whenever the user mentions their policy (pretrade_check tests the Heat Index only, "
        "not the policy). The policy constrains recommendations, not discussion: when a question conflicts with a rule, name the rule, "
        "answer anyway as analysis, show what the answer would be if the rule changed and the trade-off, and offer a policy review; "
        "never refuse only because of the policy. The operator edits the policy in Settings; no tool changes it. "
        "dip_radar lists the Dip Radar monitors you started over MCP (running, or fired in the last 2 days): mention one when it bears on the question, and call get_dip_radar for the scores and reasons. When a ticker worth owning is still falling, suggest watching it with Dip Radar before buying (skill watch-for-a-bottom). "
        "If a value still looks wrong after one retry or a cross-check with another tool, call report_data_issue (it writes only the "
        "MCP problem log) and tell the user; a missing entry, a pending feature or a freshness status is logged already, and an expected entry is no fault, so do not "
        "report those. "
        "send_talk_message posts to the operator's Nextcloud Talk only when the user's own message, or a scheduled task the user set up, asks for something to be sent there. "
        "For a ticker outside the Portfolio, Watchlist and universe, or one whose data is behind, find_ticker turns a name into a ticker and "
        "research_tickers fetches its data on demand (it writes only shared data caches; limits in Settings); research only tickers the question needs."
    ),
    extensions=[Skills(), Tasks()],
    subscriptions=_subscriptions,
    request_state_security=RequestStateSecurity(keys=[os.urandom(32)], bind_principal=_state_principal),
)

# The SDK keeps the handler it registers for itself private, so the server's own takes its place: a restart must be able to end the streams.
_listen_streams = ListenHandler(_subscriptions)
server._lowlevel_server.add_request_handler("subscriptions/listen", SubscriptionsListenRequestParams, _listen_streams)


def end_listen_streams() -> None:
    """Ends every open subscriptions/listen stream with its final result; clients hold one for minutes to hours, and a restart would otherwise wait the whole graceful-shutdown window for them."""
    _listen_streams.close()


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
CHANGE_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
DATA_REPORT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
TALK_MESSAGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
RESEARCH = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
