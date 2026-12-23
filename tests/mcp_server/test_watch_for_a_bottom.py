"""watch_for_a_bottom prompt: with and without a ticker, the steps in order, ticker validation, and that rendering writes nothing."""
from mcp_server.prompts.shared import DATA_GAPS_SECTION, DIP_RADAR_RULES

from .helpers import get_prompt, prompt_text, table_counts

SECTIONS = ["1. Monitors started", "2. Worth watching if you agree", "3. Dropped", "4. Follow-up", "5. Data I wanted"]


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "watch_for_a_bottom", arguments))


class TestWatchForABottom:
    def test_without_a_ticker_it_finds_what_is_worth_watching(self, mcp_client):
        text = _render(mcp_client)
        assert text.startswith("What is worth buying during this dip?")
        for call in ('get_market_report(report="quality_on_sale")', 'get_market_report(report="mean_reversion")', 'find_candidates(goal="add_to_watchlist")', 'get_changes(days=7, sections=["big_moves"])', "get_holdings(tickers=["):
            assert call in text
        assert "at most five" in text

    def test_steps_run_in_order(self, mcp_client):
        text = _render(mcp_client)
        calls = ("get_investment_policy", "get_dip_radar(", "get_market_regime(", "get_changes(", "get_ticker_snapshot(", "get_news(")
        positions = [text.index(call) for call in calls]
        assert positions == sorted(positions)

    def test_with_a_ticker_only_that_ticker_is_examined(self, mcp_client):
        text = _render(mcp_client, ticker="aapl")
        assert text.startswith("Should I watch AAPL for a bottom before buying?")
        assert 'get_ticker_snapshot(ticker="AAPL")' in text and 'get_news(ticker="AAPL")' in text
        assert "find_candidates" not in text and "get_market_report" not in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        for text in (_render(mcp_client), _render(mcp_client, ticker="AAPL")):
            positions = [text.index(section) for section in SECTIONS]
            assert positions == sorted(positions)
            assert text.rstrip().endswith(DATA_GAPS_SECTION)

    def test_monitors_are_started_by_the_assistant_and_watchlist_adds_are_asked(self, mcp_client):
        text = _render(mcp_client)
        assert DIP_RADAR_RULES in text
        assert 'change_dip_radar(action="start", ticker=<ticker>, days=7)' in text and "days_max" in text
        assert "ask me whether to add it to the Watchlist" in text
        assert "change_position_target" not in text

    def test_a_bad_ticker_is_refused_without_echo(self, mcp_client):
        for ticker in ("not a ticker!", "x" * 500):
            response = get_prompt(mcp_client, "watch_for_a_bottom", {"ticker": ticker}).json()
            assert "error" in response and "not a ticker!" not in str(response) and "x" * 100 not in str(response)

    def test_rendering_writes_nothing(self, mcp_client):
        before = table_counts()
        _render(mcp_client)
        _render(mcp_client, ticker="AAPL")
        assert table_counts() == before
