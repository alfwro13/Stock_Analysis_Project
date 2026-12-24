"""sell_or_trim prompt: the tools it asks for, the scope, the stop-level rules, validation."""
from mcp_server.prompts.shared import TARGET_CHANGE_RULES

from .helpers import get_prompt, prompt_error, prompt_text

TOOLS = ("get_accounts", "get_holdings", "get_xray", "get_heat_index", "get_alerts", "get_market_regime", "get_ticker_snapshot", "get_news", "pretrade_check")


def _render(client, **arguments):
    return prompt_text(get_prompt(client, "sell_or_trim", arguments))


class TestSellOrTrim:
    def test_calls_the_listed_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(f"{tool}(") for tool in TOOLS]
        assert positions == sorted(positions)

    def test_all_accounts_need_no_sell_check_and_proceeds_are_placed(self, mcp_client):
        text = _render(mcp_client)
        assert 'side="sell"' not in text and "top_risk_contributors from step 5 the trim removes" in text
        assert "UK Treasury Bills" in text and "ISA" in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        sections = ["1. Verdict", "2. Actions", "3. Caps", "4. Holdings checked and kept", "5. Confidence", "6. What to approve", "7. Data I wanted"]
        positions = [text.index(section) for section in sections]
        assert positions == sorted(positions)

    def test_only_stop_levels_can_be_set_and_trades_stay_with_the_user(self, mcp_client):
        text = _render(mcp_client)
        assert TARGET_CHANGE_RULES in text
        assert "change_position_target(account=<the position's account scope_id>, ticker=<ticker>, low_limit=<level>) once per named row" in text
        assert "never below a low target already set" in text
        assert "I trade them myself" in text and "confirm_change" not in text

    def test_default_scope_is_all(self, mcp_client):
        text = _render(mcp_client)
        assert 'get_holdings(account="all")' in text and "all built-in Trading accounts" in text

    def test_a_trading_account_scopes_get_holdings(self, mcp_client, seeded_accounts):
        scope = f"acct:{seeded_accounts['snapshot']}"
        text = _render(mcp_client, account=scope)
        assert f'get_holdings(account="{scope}")' in text and f"the account {scope}" in text

    def test_a_trading_account_gets_one_sell_check_for_its_own_heat_index(self, mcp_client, seeded_accounts):
        scope = f"acct:{seeded_accounts['snapshot']}"
        text = _render(mcp_client, account=scope)
        assert text.count('side="sell"') == 1
        assert f'side="sell", account="{scope}") once' in text and "top_risk_contributors from step 5 the trim removes" in text

    def test_a_bad_account_is_refused_without_echo(self, mcp_client, seeded_accounts):
        for account in ("nope", f"acct:{seeded_accounts['pension']}", "x" * 500):
            message = prompt_error(get_prompt(mcp_client, "sell_or_trim", {"account": account}))
            assert message and "nope" not in message and "x" * 100 not in message
