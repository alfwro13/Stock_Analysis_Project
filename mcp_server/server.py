from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .skills import Skills
from .tasks import Tasks

MCP_PATH = "/mcp"

server = MCPServer(
    "MCP Server",
    instructions=(
        "Read-only view of the Quantamental Dashboard, except for a Watchlist add or remove and a Position Target change (and the undo of each), made only when the user's own message asks for one, Dip Radar monitors you may start, extend or stop yourself on Portfolio and Watchlist tickers within the operator's limits, and report_data_issue, which logs suspected wrong data for the operator. "
        "Before the first tool call of any question about the operator's portfolio, holdings, Watchlist, trades or markets, load "
        "this server's skill dashboard-guide (skill://dashboard-guide/SKILL.md) when your client supports MCP skills: it maps "
        "each question to the tools that answer it, in order; also load its skill investing-principles before recommending or sizing "
        "a trade, and the playbook skill it names for the question (what-to-buy, sell-or-trim, news-buy-ideas, policy-review, watch-for-a-bottom). "
        "Every tool response carries as_of (when the data was "
        "produced), market_state, session, units, freshness, pending_features, and stale, incomplete and missing markers. "
        "Judge data age by freshness.status, never by age_seconds: market_closed means a market is shut today (weekend or holiday) and "
        "data from its last session is current; report only status behind (stale true) as a problem. A feature in pending_features is "
        "new or was reset and has no data until the named job runs: say it is coming, not that it is broken. "
        "A null value means unavailable, never zero. "
        "The operator's investment policy comes from get_investment_policy (the same text as the resource policy://investment-policy): "
        "call it before recommending a trade and whenever the user mentions their policy (pretrade_check tests the Heat Index only, "
        "not the policy). The policy constrains recommendations, not discussion: when a question conflicts with a rule, name the rule, "
        "answer anyway as analysis, show what the answer would be if the rule changed and the trade-off, and offer a policy review; "
        "never refuse only because of the policy. The operator edits the policy in Settings; no tool changes it. "
        "Every answer's dip_radar lists the Dip Radar monitors you started over MCP (running, or fired in the last 2 days): mention one when it bears on the question, and call get_dip_radar for the scores and reasons. When a ticker worth owning is still falling, suggest watching it with Dip Radar before buying (skill watch-for-a-bottom). "
        "If a value still looks wrong after one retry or a cross-check with another tool, call report_data_issue (it writes only the "
        "MCP problem log) and tell the user; a missing entry, a pending feature or a freshness status is logged already, so do not "
        "report those. "
        "send_talk_message posts to the operator's Nextcloud Talk only when the user's own message, or a scheduled task the user set up, asks for something to be sent there. "
        "For a ticker outside the Portfolio, Watchlist and universe, or one whose data is behind, find_ticker turns a name into a ticker and "
        "research_tickers fetches its data on demand (it writes only shared data caches; limits in Settings); research only tickers the question needs."
    ),
    extensions=[Skills(), Tasks()],
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DATA_REPORT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
TALK_MESSAGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
RESEARCH = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
