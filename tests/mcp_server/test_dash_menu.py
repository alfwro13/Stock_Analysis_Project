"""The Dash menu text format, the stored menu and the playbook catalogue."""
from unittest.mock import patch

import pytest

from config import DEFAULT_CONFIG
from constants import MCP_DASH_MENU_MAX_ITEMS, MCP_DASH_MENU_QUESTION_MAX_CHARS
from mcp_server import dash_menu
from mcp_server.server import server

pytestmark = pytest.mark.usefixtures("offline_yahoo")


def saved(entries):
    return patch("mcp_server.dash_menu.load_config", return_value={"MCP_DASH_MENU": entries})


class TestParseMenu:
    def test_question_and_playbook(self):
        assert dash_menu.parse_menu("Review it | review_portfolio") == [{"question": "Review it", "playbook": "review_portfolio"}]

    def test_playbook_is_optional(self):
        assert dash_menu.parse_menu("Just a question") == [{"question": "Just a question", "playbook": None}]

    def test_a_trailing_bar_means_no_playbook(self):
        assert dash_menu.parse_menu("Just a question |") == [{"question": "Just a question", "playbook": None}]

    def test_blank_lines_are_dropped_and_lines_trimmed(self):
        entries = dash_menu.parse_menu("\n  One | dash-menu  \n\n   \nTwo\n")
        assert [e["question"] for e in entries] == ["One", "Two"]
        assert entries[0]["playbook"] == "dash-menu"

    def test_the_last_bar_splits(self):
        assert dash_menu.parse_menu("A | B question | review_portfolio") == [{"question": "A | B question", "playbook": "review_portfolio"}]

    def test_an_empty_text_is_an_empty_menu(self):
        assert dash_menu.parse_menu("") == [] and dash_menu.parse_menu("\n \n") == []

    def test_empty_question_names_the_line(self):
        with pytest.raises(ValueError, match=r"^Line 2: the question is empty"):
            dash_menu.parse_menu("Fine\n | review_portfolio")

    def test_too_long_question(self):
        text = "x" * (MCP_DASH_MENU_QUESTION_MAX_CHARS + 1)
        with pytest.raises(ValueError) as error:
            dash_menu.parse_menu(text)
        assert "Line 1" in str(error.value) and str(MCP_DASH_MENU_QUESTION_MAX_CHARS) in str(error.value) and text not in str(error.value)

    def test_the_longest_question_is_accepted(self):
        assert len(dash_menu.parse_menu("x" * MCP_DASH_MENU_QUESTION_MAX_CHARS)) == 1

    def test_control_characters_are_refused_without_echo(self):
        with pytest.raises(ValueError) as error:
            dash_menu.parse_menu("ok\nbad\x07question")
        assert str(error.value).startswith("Line 2:") and "bad" not in str(error.value)

    def test_unknown_playbook_lists_the_valid_names(self):
        with pytest.raises(ValueError) as error:
            dash_menu.parse_menu("Q | no_such_playbook")
        message = str(error.value)
        assert message.startswith("Line 1: unknown playbook") and "no_such_playbook" not in message
        assert all(name in message for name in dash_menu.playbooks())

    def test_too_many_entries(self):
        assert len(dash_menu.parse_menu("\n".join(f"Q{n}" for n in range(MCP_DASH_MENU_MAX_ITEMS)))) == MCP_DASH_MENU_MAX_ITEMS
        with pytest.raises(ValueError, match=str(MCP_DASH_MENU_MAX_ITEMS)):
            dash_menu.parse_menu("\n".join(f"Q{n}" for n in range(MCP_DASH_MENU_MAX_ITEMS + 1)))


class TestMenuText:
    def test_round_trip(self):
        entries = [{"question": "A | B", "playbook": "review_portfolio"}, {"question": "Plain", "playbook": None}]
        text = dash_menu.menu_text(entries)
        assert text == "A | B | review_portfolio\nPlain"
        assert dash_menu.parse_menu(text) == entries

    def test_empty(self):
        assert dash_menu.menu_text([]) == ""


class TestStoredMenu:
    def test_malformed_entries_are_skipped(self):
        entries = [None, "text", {"playbook": "dash-menu"}, {"question": 5}, {"question": "  "}, {"question": "Good", "playbook": "dash-menu"}, {"question": "Bare"}]
        with saved(entries):
            assert dash_menu.stored_menu() == [
                {"question": "Good", "playbook": "dash-menu", "lost_playbook": None},
                {"question": "Bare", "playbook": None, "lost_playbook": None},
            ]

    def test_an_unknown_playbook_keeps_the_question_and_names_the_loss(self):
        with saved([{"question": "Q", "playbook": "gone_prompt"}]):
            assert dash_menu.stored_menu() == [{"question": "Q", "playbook": None, "lost_playbook": "gone_prompt"}]

    def test_no_setting_is_an_empty_menu(self):
        with patch("mcp_server.dash_menu.load_config", return_value={}):
            assert dash_menu.stored_menu() == []

    def test_at_most_the_item_cap(self):
        with saved([{"question": f"Q{n}", "playbook": None} for n in range(MCP_DASH_MENU_MAX_ITEMS + 3)]):
            assert len(dash_menu.stored_menu()) == MCP_DASH_MENU_MAX_ITEMS


class TestPlaybooks:
    def test_every_skill_is_listed(self):
        from mcp_server.skills import SKILLS
        catalogue = dash_menu.playbooks()
        for entry in SKILLS.values():
            name = entry["frontmatter"]["name"]
            assert catalogue[name]["kind"] == "skill" and catalogue[name]["uri"] == entry["uri"]
        assert "dash-menu" in catalogue

    def test_only_runnable_prompts_are_listed(self):
        catalogue = dash_menu.playbooks()
        assert "explain_alert" not in catalogue
        listed = {n for n, e in catalogue.items() if e["kind"] == "prompt"}
        for prompt in server._prompt_manager.list_prompts():
            required = any(a.required for a in prompt.arguments or [])
            assert (prompt.name in listed) == (not required and prompt.name != "explain_alert"), prompt.name
        assert listed

    def test_every_prompt_playbook_renders(self):
        prompts = [n for n, e in dash_menu.playbooks().items() if e["kind"] == "prompt"]
        assert prompts
        for name in prompts:
            payload = dash_menu.playbook_payload(name)
            assert payload["kind"] == "prompt" and payload["name"] == name and payload["uri"] is None, name
            assert isinstance(payload["steps"], str) and payload["steps"].strip(), name

    def test_a_skill_payload_is_its_uri(self):
        payload = dash_menu.playbook_payload("dash-menu")
        assert payload == {"kind": "skill", "name": "dash-menu", "uri": dash_menu.playbooks()["dash-menu"]["uri"], "steps": None}

    def test_none_and_unknown_have_no_payload(self):
        assert dash_menu.playbook_payload(None) is None and dash_menu.playbook_payload("nope") is None


def test_every_default_entry_names_a_known_playbook():
    entries = DEFAULT_CONFIG["MCP_DASH_MENU"]
    assert 0 < len(entries) <= MCP_DASH_MENU_MAX_ITEMS
    known = dash_menu.playbooks()
    for entry in entries:
        assert entry["playbook"] in known, entry
    assert dash_menu.parse_menu(dash_menu.menu_text(entries)) == entries
