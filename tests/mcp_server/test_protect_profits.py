"""protect_profits prompt: the tools it asks for, the stop-level proposal rules, validation."""
from .helpers import get_prompt, prompt_error, prompt_text

TOOLS = ("get_holdings", "get_market_regime", "get_heat_index", "get_alerts", "get_ticker_snapshot", "get_news")


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "protect_profits", arguments))


class TestProtectProfits:
    def test_calls_the_listed_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(f"{tool}(") for tool in TOOLS]
        assert positions == sorted(positions)

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        sections = ["1. Backdrop", "2. Positions worth protecting", "3. Action per position", "4. What to approve"]
        positions = [text.index(section) for section in sections]
        assert positions == sorted(positions)

    def test_stop_levels_are_set_as_low_targets_that_only_move_up(self, mcp_client):
        text = _render(mcp_client)
        assert "change_position_target(account=<the position's account scope_id>, ticker=<ticker>, low_limit=<level>) once per named row" in text
        assert "confirm_change" not in text
        assert "a trailing stop only moves up" in text
        assert "Trims and Treasury Bills stay suggestions" in text

    def test_default_scope_is_all(self, mcp_client):
        assert 'get_holdings(account="all")' in _render(mcp_client)

    def test_a_trading_account_scopes_get_holdings(self, mcp_client, seeded_accounts):
        scope = f"acct:{seeded_accounts['snapshot']}"
        assert f'get_holdings(account="{scope}")' in _render(mcp_client, account=scope)

    def test_a_bad_account_is_refused_without_echo(self, mcp_client, seeded_accounts):
        for account in ("nope", f"acct:{seeded_accounts['pension']}", "x" * 500):
            message = prompt_error(get_prompt(mcp_client, "protect_profits", {"account": account}))
            assert message and "nope" not in message and "x" * 100 not in message
