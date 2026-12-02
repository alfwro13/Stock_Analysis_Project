"""dip_radar_follow_up prompt: no arguments, the steps and verdicts, sections, and that rendering writes nothing."""
from mcp_server.prompts.shared import DATA_GAPS_SECTION, DIP_RADAR_RULES

from .helpers import get_prompt, prompt_text, table_counts

SECTIONS = ["1. Verdict", "2. Monitors", "3. Monitor changes", "4. Policy and principle checks", "5. Data I wanted"]


def _render(client):
    return prompt_text(get_prompt(client, "dip_radar_follow_up"))


class TestDipRadarFollowUp:
    def test_renders_without_arguments(self, mcp_client):
        text = _render(mcp_client)
        assert text.startswith("Follow up on the Dip Radar monitors")
        assert DIP_RADAR_RULES in text

    def test_calls_the_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        calls = ("get_investment_policy", "get_dip_radar(", "get_alerts(", "get_ticker_snapshot(", "get_news(", "get_market_regime(", "pretrade_check(")
        positions = [text.index(call) for call in calls]
        assert positions == sorted(positions)

    def test_judges_each_monitor_and_may_extend_or_stop(self, mcp_client):
        text = _render(mcp_client)
        for verdict in ("good time to buy", "wait", "drop it"):
            assert verdict in text
        assert "Never average down into a broken story" in text
        assert 'change_dip_radar(action="start"' in text and 'change_dip_radar(action="stop"' in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(section) for section in SECTIONS]
        assert positions == sorted(positions)
        assert text.rstrip().endswith(DATA_GAPS_SECTION)

    def test_never_names_a_target_change(self, mcp_client):
        assert "change_position_target" not in _render(mcp_client)

    def test_rendering_writes_nothing(self, mcp_client):
        before = table_counts()
        _render(mcp_client)
        assert table_counts() == before
