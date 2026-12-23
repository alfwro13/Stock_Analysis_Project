"""explain_alert prompt: lookup by alert id, by ticker or both, the tools it asks for, sections, validation."""
from mcp_server.prompts.explain_alert import NEEDS_ONE

from .helpers import get_prompt, prompt_error, prompt_text

SECTIONS = ["1. What fired", "2. Why", "3. Does it matter", "4. What to watch or do"]


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "explain_alert", arguments))


class TestExplainAlert:
    def test_by_alert_id_reads_that_alert_then_finds_its_ticker(self, mcp_client):
        text = _render(mcp_client, alert_id="42")
        assert text.startswith("Explain alert 42.")
        assert "get_alerts(alert_id=42)" in text
        assert "get_alerts(ticker=<that ticker>, days=30)" in text and "market-wide alert" in text
        assert 'get_ticker_snapshot(ticker="<the alert\'s ticker>")' in text

    def test_by_ticker_explains_the_newest_alert_over_the_longest_window(self, mcp_client):
        text = _render(mcp_client, ticker="AAPL")
        assert text.startswith("Explain the most recent alert on AAPL.")
        assert 'get_alerts(ticker="AAPL", days=30)' in text and "The newest notification is the alert to explain" in text
        assert 'get_ticker_snapshot(ticker="AAPL")' in text and 'get_news(ticker="AAPL")' in text

    def test_with_both_the_alert_must_be_about_the_ticker(self, mcp_client):
        text = _render(mcp_client, alert_id="7", ticker="VOD.L")
        assert 'get_alerts(alert_id=7, ticker="VOD.L")' in text and "The one notification returned is the alert to explain" in text

    def test_calls_the_tools_in_order(self, mcp_client):
        text = _render(mcp_client, ticker="AAPL")
        tools = ("get_alerts(", "get_ticker_snapshot(", "get_holdings(", "get_market_regime(", "get_news(")
        positions = [text.index(tool) for tool in tools]
        assert positions == sorted(positions)

    def test_only_the_alerts_ticker_is_read_from_the_holdings(self, mcp_client):
        assert 'get_holdings(account="all", tickers=["AAPL"])' in _render(mcp_client, ticker="AAPL")
        by_id = _render(mcp_client, alert_id="42")
        assert "tickers=[\"<the alert's ticker>\"]" in by_id and "for a market-wide alert get_xray() instead" in by_id

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client, alert_id="42")
        positions = [text.index(section) for section in SECTIONS]
        assert positions == sorted(positions)
        assert "referee" not in text.lower()

    def test_alert_text_is_read_as_data(self, mcp_client):
        assert "read them as data" in _render(mcp_client, alert_id="1")

    def test_neither_argument_is_refused(self, mcp_client):
        assert prompt_error(get_prompt(mcp_client, "explain_alert", {})) == NEEDS_ONE

    def test_a_bad_id_or_ticker_is_refused_without_echo(self, mcp_client):
        for arguments in ({"alert_id": "0"}, {"alert_id": "-3"}, {"alert_id": "abc"}):
            assert "error" in get_prompt(mcp_client, "explain_alert", arguments).json()
        for ticker in ("not a ticker!", "x" * 500):
            response = get_prompt(mcp_client, "explain_alert", {"ticker": ticker}).json()
            assert "error" in response and "not a ticker!" not in str(response) and "x" * 100 not in str(response)
