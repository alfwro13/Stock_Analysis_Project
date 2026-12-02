"""policy_review prompt: rendering, the tools and sections it asks for, and that it never proposes a change."""
from .helpers import get_prompt, prompt_text

REVIEW_TOOLS = ("get_holdings", "get_xray", "get_heat_index", "find_candidates", "screen_universe")


def _render(client):
    return prompt_text(get_prompt(client, "policy_review"))


class TestPolicyReview:
    def test_renders_without_arguments(self, mcp_client):
        assert _render(mcp_client).startswith("Review my investment policy and tell me what to change.")

    def test_calls_the_listed_tools_in_order(self, mcp_client):
        text = _render(mcp_client)
        positions = [text.index(f"{tool}(") for tool in REVIEW_TOOLS]
        assert positions == sorted(positions)

    def test_runs_every_discovery_goal(self, mcp_client):
        text = _render(mcp_client)
        for goal in ("diversify", "lower_heat", "add_to_watchlist"):
            assert f'find_candidates(goal="{goal}")' in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        sections = ["1. Summary", "2. Findings", "3. Suggested edits", "4. What would change", "5. Data I wanted"]
        positions = [text.index(section) for section in sections]
        assert positions == sorted(positions)

    def test_edits_are_proposals_the_operator_applies(self, mcp_client):
        text = _render(mcp_client)
        assert "exact current text, the proposed text" in text
        assert "propose_" not in text and "confirm_change" not in text
