"""news_buy_ideas prompt: the news and research steps, the verdicts, and that a Watchlist add waits for the user's own message."""
from mcp_server.prompts.shared import NEWS_IDEA_RULES

from .helpers import get_prompt, prompt_text


def _render(client):
    return prompt_text(get_prompt(client, "news_buy_ideas"))


class TestNewsBuyIdeas:
    def test_reads_market_news_then_resolves_and_researches_tickers(self, mcp_client):
        text = _render(mcp_client)
        steps = ['get_news(ticker="MARKET")', "get_article(", "find_ticker(", "research_tickers(", "get_ticker_snapshot(", "get_market_regime(", "get_heat_index(", "pretrade_check("]
        positions = [text.index(step) for step in steps]
        assert positions == sorted(positions)
        assert 'side="buy"' in text and "no more than the per-call limit set in Settings" in text

    def test_held_ideas_are_dropped_and_watched_ones_flagged(self, mcp_client):
        text = _render(mcp_client)
        assert "Drop the ones I already hold" in text and "flag the ones already on my Watchlist" in text

    def test_each_idea_gets_one_verdict(self, mcp_client):
        text = _render(mcp_client)
        for verdict in ("supported by the data", "priced in", "hype", "watch first"):
            assert verdict in text

    def test_outputs_the_sections_in_order(self, mcp_client):
        text = _render(mcp_client)
        sections = ["1. Verdict", "2. Ideas", "3. Headlines left out", "4. Confidence", "5. What to approve", "6. Data I wanted"]
        positions = [text.index(section) for section in sections]
        assert positions == sorted(positions)

    def test_watchlist_add_waits_for_the_users_message_and_research_may_be_off(self, mcp_client):
        text = _render(mcp_client)
        assert NEWS_IDEA_RULES in text
        assert "only when my own later message asks for it" in text
        assert "refused because MCP Research is off" in text
        assert "change_position_target" not in text and "confirm_change" not in text

    def test_new_names_outside_the_lists_come_before_the_snapshot_step(self, mcp_client):
        text = _render(mcp_client)
        rule = text.index("ideas outside my Portfolio and Watchlist come first")
        assert text.index("find_ticker(query=<company>) for every company named in a kept story") < rule < text.index("get_ticker_snapshot(")
        assert text.index("research_tickers(tickers=[...]) before judging my Watchlist names") > rule
        assert 'under "Data I wanted but did not get", rather' in text

    def test_skill_puts_new_names_first_before_the_snapshot_step(self):
        from mcp_server import skills

        text = (skills.SKILLS_DIR / "news-buy-ideas" / "SKILL.md").read_text(encoding="utf-8")
        rule = text.index("5. **New names first.**")
        assert text.index("4. **Tickers.**") < rule < text.index("`get_ticker_snapshot`")
        assert "before judging Watchlist names" in text and "rather than answering from the Watchlist alone" in text
