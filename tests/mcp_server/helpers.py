import json
import re
from contextlib import contextmanager

from db.database import get_connection

MCP_KEY = "test-mcp-key-do-not-use-in-production"
RPC_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
EXPECTED_TOOLS = {"get_accounts", "get_holdings", "get_xray", "get_heat_index", "get_investment_policy", "get_market_regime", "get_ticker_snapshot", "get_alerts", "get_changes", "get_dip_radar", "get_news", "get_article", "get_watchlist", "pretrade_check", "get_calendar", "get_market_report", "screen_universe", "find_candidates", "change_watchlist", "change_position_target", "change_dip_radar", "undo_change", "report_data_issue", "send_talk_message", "find_ticker", "research_tickers", "get_dash_menu"}

CHANGE_TOOLS = {"change_watchlist", "change_position_target", "change_dip_radar", "undo_change"}
NOT_READ_ONLY_TOOLS = CHANGE_TOOLS | {"report_data_issue", "send_talk_message", "research_tickers"}
REPORT_ARGUMENTS = {"tool": "get_holdings", "observed": "price 0", "why": "price is above zero in get_ticker_snapshot"}
TALK_ARGUMENTS = {"message": "Briefing: markets are calm."}
TALK_NOT_ENABLED = "Talk messages are not enabled for this connection (Settings → MCP Server)."
RESEARCH_NOT_ENABLED = "Research is not enabled for this connection (Settings → MCP Server → MCP Research)."
CHANGE_TOOL_ARGUMENTS = {
    "change_watchlist": {"action": "add", "ticker": "ZZMCP"},
    "change_position_target": {"account": "watchlist", "ticker": "ZZMCP", "low_limit": 10.0},
    "change_dip_radar": {"action": "start", "ticker": "ZZMCP", "days": 1},
    "undo_change": {"change_id": "ABCDEFGHJK"},
}


def rpc(client, method, params=None, key=MCP_KEY, headers=None):
    request_headers = {**RPC_HEADERS, **(headers or {})}
    if key is not None:
        request_headers["Authorization"] = f"Bearer {key}"
    return client.post(
        "/mcp", headers=request_headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def call(client, name, arguments=None, **kwargs):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, **kwargs)


def tool_description(client, name):
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    return next(tool["description"] for tool in tools if tool["name"] == name)


def tool_units(client, name):
    """The Result fields lines of a tool's description as {key: meaning}."""
    listed = tool_description(client, name).split("\n\nResult fields:\n", 1)[1]
    return {entry.split(": ", 1)[0]: entry.split(": ", 1)[1] for entry in listed.removeprefix("- ").split("\n- ")}


def tool_data(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is False, result
    return payload(result)


def payload(result):
    return json.loads(result["content"][0]["text"])


def table_counts():
    conn = get_connection()
    try:
        tables = [
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT IN ('mcp_audit_log', 'mcp_problem_log', 'mcp_report_log', 'mcp_write_log')")
        ]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


ACCOUNT_TABLES = (
    "account_transactions", "account_performance_cache", "account_price_history",
    "account_benchmark_tickers", "account_value_history", "account_value_history_currency",
)


def error_text(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is True, result
    return re.sub(r"^Error executing tool \w+: ", "", result["content"][0]["text"])


@contextmanager
def emptied_tables(*tables):
    conn = get_connection()
    try:
        saved = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
        for t in tables:
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    finally:
        conn.close()
    try:
        yield
    finally:
        conn = get_connection()
        try:
            for t in tables:
                conn.execute(f"DELETE FROM {t}")
                for row in saved[t]:
                    conn.execute(f"INSERT INTO {t} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            conn.commit()
        finally:
            conn.close()


TOOL_PROMPTS = {"review_portfolio", "pre_trade_review", "whats_coming_up", "deploy_cash", "diversify_account", "suggest_watchlist_additions", "lower_heat_index", "clean_up_targets", "protect_profits", "explain_alert", "what_changed", "policy_review", "sell_or_trim", "news_buy_ideas", "watch_for_a_bottom", "dip_radar_follow_up"}
TARGET_CHANGE_PROMPTS = {"clean_up_targets", "protect_profits", "sell_or_trim"}
NEWS_IDEA_PROMPTS = {"news_buy_ideas"}
WATCHLIST_ADD_PROMPTS = {"suggest_watchlist_additions"}
DIP_RADAR_PROMPTS = {"watch_for_a_bottom", "dip_radar_follow_up"}
AI_ENGINE_PROMPTS = {"devils_advocate", "risk_reward_audit", "quantamental_deep_dive", "earnings_strategy"}
REGIME_PROMPTS = {"regime_plain_english_briefing", "regime_what_happens_next", "regime_how_should_i_position", "regime_red_flags_check"}
EXPECTED_PROMPTS = TOOL_PROMPTS | AI_ENGINE_PROMPTS | REGIME_PROMPTS


def get_prompt(client, name, arguments=None, **kwargs):
    return rpc(client, "prompts/get", {"name": name, "arguments": arguments or {}}, **kwargs)


def prompt_text(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert len(result["messages"]) == 1 and result["messages"][0]["role"] == "user"
    return result["messages"][0]["content"]["text"]


def prompt_error(response):
    assert response.status_code == 200, response.text
    return response.json()["error"]["message"]


SEASONAL_COMPUTED_AT = "2026-12-14 03:10:00"


def seasonal_stat(badge="Significant", hit_rate=0.72347, recent_hit_rate=0.6, median_return=0.01234, years=30):
    return {"instances": years, "years": years, "hit_rate": hit_rate, "recent_hit_rate": recent_hit_rate, "median_return": median_return,
            "badge": badge, "computed_at": SEASONAL_COMPUTED_AT}


def seasonal_card(window_id="santa_claus_rally", name="Santa Claus Rally", kind="bullish", index="^GSPC", active=False, stats=None, pooled=False, info_only=False, so_far=None):
    if active:
        state = {"status": "active", "start": "2026-12-24", "end": "2027-01-05", "day": 3, "sessions": 7}
    else:
        state = {"status": "upcoming", "next": {"start": "2026-12-24", "end": "2027-01-05", "sessions": 7, "sessions_until": 4}}
    return {"window_id": window_id, "name": name, "kind": kind, "pooled": pooled, "info_only": info_only, "index": index, "state": state,
            "stats": stats, "current": {"return": so_far} if active and so_far is not None else None}


@contextmanager
def seasonal_data(cards, stats=None, computed_at=SEASONAL_COMPUTED_AT):
    from unittest.mock import patch

    with patch("mcp_server.seasonal.radar", return_value={"cards": cards, "computed_at": computed_at}), \
         patch("mcp_server.seasonal.stored_stats", return_value=stats or {}):
        yield
