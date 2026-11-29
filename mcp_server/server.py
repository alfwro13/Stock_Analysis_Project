from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

MCP_PATH = "/mcp"

server = MCPServer(
    "MCP Server",
    instructions=(
        "Read-only view of the Quantamental Dashboard, except for a Watchlist add or remove and a Position Target change (and the undo of each) that the user confirms in chat. Every tool response carries as_of (when the data was "
        "produced), market_state, session, units, freshness, pending_features, and stale, incomplete and missing markers. "
        "Judge data age by freshness.status, never by age_seconds: market_closed means a market is shut today (weekend or holiday) and "
        "data from its last session is current; report only status behind (stale true) as a problem. A feature in pending_features is "
        "new or was reset and has no data until the named job runs: say it is coming, not that it is broken. "
        "A null value means unavailable, never zero."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
CHANGE_PROPOSAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
CHANGE_CONFIRMATION = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
