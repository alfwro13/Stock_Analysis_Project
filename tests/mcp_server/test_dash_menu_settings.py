"""Settings routes for the Dash menu: read, save, validation, CSRF, and the AI prompt."""
from unittest.mock import patch

import pytest

from constants import MCP_DASH_MENU_MAX_ITEMS, MCP_DASH_MENU_QUESTION_MAX_CHARS, MCP_DASH_MENU_TEXT_MAX_CHARS
from mcp_server import dash_menu

from .test_remote_access import _plain

pytestmark = pytest.mark.usefixtures("offline_yahoo")

URL = "/api/mcp-dash-menu"
AI_URL = "/api/mcp-dash-menu/ai-prompt"
MENU = [{"question": "Review it", "playbook": "dash-menu"}, {"question": "Free question", "playbook": None}]


@pytest.fixture
def store():
    """A stand-in config: POST writes into it, GET and the menu readers read from it."""
    config = {"MCP_DASH_MENU": list(MENU)}

    def update(changes):
        config.update(changes)

    with patch("api.routes_auth.load_config", side_effect=lambda: config), patch("mcp_server.dash_menu.load_config", side_effect=lambda: config), \
            patch("api.routes_auth.update_config_atomic", side_effect=update) as updated, patch("api.routes_auth.audit.record_action") as action:
        yield config, updated, action


class TestRead:
    def test_shape(self, client, auth_cookies, store):
        body = client.get(URL, headers=_plain(auth_cookies)).json()
        assert body["status"] == "success" and body["text"] == "Review it | dash-menu\nFree question"
        names = [p["name"] for p in body["playbooks"]]
        assert names == sorted(names) and set(names) == set(dash_menu.playbooks())
        assert all(set(p) == {"name", "kind", "title"} and p["kind"] in ("skill", "prompt") for p in body["playbooks"])

    def test_it_needs_a_session(self, raw_client, store):
        assert raw_client.get(URL).status_code in (302, 401, 403)


class TestSave:
    def test_saves_and_round_trips(self, client, auth_cookies, store):
        config, updated, action = store
        text = "First | what_changed\nSecond question\n\nThird | dash-menu"
        response = client.post(URL, json={"text": text}, headers=_plain(auth_cookies))
        assert response.status_code == 200 and response.json()["status"] == "success"
        expected = [{"question": "First", "playbook": "what_changed"}, {"question": "Second question", "playbook": None}, {"question": "Third", "playbook": "dash-menu"}]
        updated.assert_called_once_with({"MCP_DASH_MENU": expected})
        assert config["MCP_DASH_MENU"] == expected
        assert action.call_args.args[0] == "dash-menu changed"
        assert client.get(URL, headers=_plain(auth_cookies)).json()["text"] == response.json()["text"] == "First | what_changed\nSecond question\nThird | dash-menu"

    def test_an_empty_text_clears_the_menu(self, client, auth_cookies, store):
        config, _, _ = store
        assert client.post(URL, json={"text": ""}, headers=_plain(auth_cookies)).status_code == 200
        assert config["MCP_DASH_MENU"] == []

    @pytest.mark.parametrize("text", [
        "Q | no_such_playbook",
        "\n".join(f"Q{n}" for n in range(MCP_DASH_MENU_MAX_ITEMS + 1)),
        "x" * (MCP_DASH_MENU_QUESTION_MAX_CHARS + 1),
        " | dash-menu",
        "bad\x07text",
    ])
    def test_bad_text_is_a_400_and_saves_nothing(self, client, auth_cookies, store, text):
        _, updated, action = store
        response = client.post(URL, json={"text": text}, headers=_plain(auth_cookies))
        assert response.status_code == 400 and ("Line" in response.json()["detail"] or "at most" in response.json()["detail"])
        assert text not in response.json()["detail"]
        updated.assert_not_called()
        action.assert_not_called()

    def test_text_beyond_the_body_cap_is_refused(self, client, auth_cookies, store):
        response = client.post(URL, json={"text": "x" * (MCP_DASH_MENU_TEXT_MAX_CHARS + 1)}, headers=_plain(auth_cookies))
        assert response.status_code == 422
        store[1].assert_not_called()

    def test_it_needs_the_csrf_token(self, client, auth_cookies, store):
        response = client.post(URL, json={"text": "Q"}, headers={"Cookie": "; ".join(f"{k}={v}" for k, v in auth_cookies.items())})
        assert response.status_code == 403 and "X-Step-Up-Required" not in response.headers
        store[1].assert_not_called()

    def test_it_needs_no_step_up(self, client, auth_cookies, store):
        response = client.post(URL, json={"text": "Q"}, headers=_plain(auth_cookies))
        assert response.status_code == 200

    def test_it_needs_a_session(self, raw_client, store):
        assert raw_client.post(URL, json={"text": "Q"}).status_code in (302, 401, 403)
        store[1].assert_not_called()


class TestAiPrompt:
    def test_contents(self, client, auth_cookies, store):
        holdings = {"ZZDM": {"ticker": "ZZDM", "company_name": "Dash Menu Co", "accounts": [{"name": "Dash ISA"}, {"name": "Dash SIPP"}]}}
        with patch("ai_prompts.ai_dash_menu_engine.get_combined_holdings", return_value=holdings), patch("ai_prompts.ai_dash_menu_engine.get_watchlist_tickers", return_value=["A", "B", "C"]):
            response = client.get(AI_URL, headers=_plain(auth_cookies))
        assert response.status_code == 200 and response.json()["status"] == "success"
        prompt = response.json()["prompt"]
        assert "Review it | dash-menu" in prompt and "Free question" in prompt
        assert all(name in prompt for name in dash_menu.playbooks())
        assert "- Dash ISA: 1 positions: ZZDM (Dash Menu Co)" in prompt and "- Dash SIPP: 1 positions: ZZDM (Dash Menu Co)" in prompt
        assert "Watchlist: 3 tickers" in prompt
        assert "## Format rules" in prompt and f"At most {MCP_DASH_MENU_MAX_ITEMS} lines" in prompt and "Question | playbook" in prompt

    def test_no_positions_and_an_empty_menu(self, client, auth_cookies, store):
        store[0]["MCP_DASH_MENU"] = []
        with patch("ai_prompts.ai_dash_menu_engine.get_combined_holdings", return_value={}), patch("ai_prompts.ai_dash_menu_engine.get_watchlist_tickers", return_value=[]):
            prompt = client.get(AI_URL, headers=_plain(auth_cookies)).json()["prompt"]
        assert "(empty)" in prompt and "- No open positions." in prompt
