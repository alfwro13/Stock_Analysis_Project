"""what_changed prompt: the period, the tools it asks for, sections, validation."""
from constants import MCP_HOLDINGS_MAX_TICKERS

from .helpers import get_prompt, prompt_text

SECTIONS = ["1. Headline", "2. My money", "3. Signals", "4. Big moves", "5. Market backdrop", "6. Alerts and housekeeping", "7. What to look at next"]


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "what_changed", arguments))


class TestWhatChanged:
    def test_default_is_the_last_week(self, mcp_client):
        text = _render(mcp_client)
        assert text.startswith("Tell me what changed over the last week.")
        assert "get_changes(days=7)" in text

    def test_only_the_changed_tickers_are_sized_within_the_tools_cap(self, mcp_client):
        text = _render(mcp_client)
        assert 'get_holdings(account="all", tickers=[' in text and f"at most {MCP_HOLDINGS_MAX_TICKERS} tickers" in text

    def test_a_custom_period_is_passed_to_get_changes(self, mcp_client):
        text = _render(mcp_client, days="30")
        assert text.startswith("Tell me what changed over the last 30 days.") and "get_changes(days=30)" in text
        assert _render(mcp_client, days="1").startswith("Tell me what changed over the last 1 day.")

    def test_calls_the_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(tool) for tool in ("get_changes(", "get_holdings(", "get_news(", "get_alerts(")]
        assert positions == sorted(positions)

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(section) for section in SECTIONS]
        assert positions == sorted(positions)

    def test_a_short_history_is_never_read_as_no_change(self, mcp_client):
        text = _render(mcp_client)
        assert "never treat a missing start as no change" in text and "null sigma" in text

    def test_days_outside_1_to_30_are_refused(self, mcp_client):
        for days in ("0", "31", "-1", "abc"):
            assert "error" in get_prompt(mcp_client, "what_changed", {"days": days}).json()
