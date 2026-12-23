"""clean_up_targets prompt: scopes, findings, the tools it asks for, validation."""
from .helpers import get_prompt, prompt_error, prompt_text


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "clean_up_targets", arguments))


class TestCleanUpTargets:
    def test_default_scope_reads_every_trading_account_and_the_watchlist(self, mcp_client):
        text = _render(mcp_client)
        assert 'get_holdings(account="all")' in text and 'view="targets"' in text and "compact=true" not in text
        assert "the position's account scope_id" in text
        assert "and the Watchlist" in text and "out of scope" not in text

    def test_watchlist_scope_reads_only_the_watchlist_case_insensitively(self, mcp_client):
        for value in ("watchlist", "Watchlist"):
            text = _render(mcp_client, account=value)
            assert "get_watchlist(" in text and "get_holdings(" not in text

    def test_a_trading_account_scopes_get_holdings_and_leaves_the_watchlist_out(self, mcp_client, seeded_accounts):
        scope = f"acct:{seeded_accounts['snapshot']}"
        text = _render(mcp_client, account=scope)
        assert f'get_holdings(account="{scope}")' in text
        assert "The Watchlist is out of scope." in text and "get_watchlist(" not in text

    def test_the_five_findings_and_the_far_threshold_appear(self, mcp_client):
        text = _render(mcp_client)
        for finding in ("crossed:", "far:", "at odds with the data", "missing:", "fine:"):
            assert finding in text
        assert "more than 35% away from the price" in text

    def test_tickers_without_a_target_get_no_snapshot_and_the_rest_are_capped(self, mcp_client):
        text = _render(mcp_client)
        assert "Only list these: no further calls" in text and "at most 10 tickers that have a target" in text
        assert text.index("get_ticker_snapshot(") < text.index("at odds with the data")

    def test_calls_the_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(tool) for tool in ("get_holdings(", "get_watchlist(", "get_ticker_snapshot(", "get_news(")]
        assert positions == sorted(positions)

    def test_changes_are_made_only_for_the_rows_i_name(self, mcp_client):
        text = _render(mcp_client)
        assert "ask me which rows to apply" in text and "call change_position_target once per named row" in text
        assert "propose_" not in text and "confirm_change" not in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        sections = ["1. Targets reviewed", "2. Proposed changes", "3. What to approve"]
        positions = [text.index(section) for section in sections]
        assert positions == sorted(positions)

    def test_a_bad_account_is_refused_without_echo(self, mcp_client, seeded_accounts):
        for account in ("nope", f"acct:{seeded_accounts['pension']}", "x" * 500):
            message = prompt_error(get_prompt(mcp_client, "clean_up_targets", {"account": account}))
            assert message and "nope" not in message and "x" * 100 not in message
