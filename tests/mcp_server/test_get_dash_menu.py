"""get_dash_menu over /mcp: the numbered menu, a chosen number, and the pick-list form for a form-capable modern client."""
from unittest.mock import patch

import pytest

from mcp_server import dash_menu

from .helpers import call, error_text, rpc, table_counts, tool_data
from .test_skills import MODERN_PROTOCOL

pytestmark = pytest.mark.usefixtures("offline_yahoo")

FORM_KEY = "mcp_server.tools.get_dash_menu:_ask_choice"
MENU = [
    {"question": "Review it", "playbook": "dash-menu"},
    {"question": "What changed?", "playbook": "what_changed"},
    {"question": "Plain question", "playbook": None},
    {"question": "Lost one", "playbook": "retired_prompt"},
]


@pytest.fixture
def menu():
    with patch("mcp_server.dash_menu.load_config", return_value={"MCP_DASH_MENU": MENU}):
        yield


def modern(client, arguments, *, capabilities=None, input_responses=None, request_state=None):
    caps = {"elicitation": {"form": {}}} if capabilities is None else capabilities
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL, "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": caps,
    }
    params = {"name": "get_dash_menu", "arguments": arguments, "_meta": meta}
    if input_responses is not None:
        params["inputResponses"] = input_responses
    if request_state is not None:
        params["requestState"] = request_state
    headers = {"MCP-Protocol-Version": MODERN_PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": "get_dash_menu"}
    return rpc(client, "tools/call", params, headers=headers)


def first_round(client):
    response = modern(client, {})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert set(result["inputRequests"]) == {FORM_KEY}, result
    return result["inputRequests"][FORM_KEY]["params"], result["requestState"]


class TestLegacyClient:
    def test_no_choice_returns_the_numbered_menu(self, mcp_client, menu):
        data = tool_data(call(mcp_client, "get_dash_menu"))["data"]
        assert data["picked"] is None and data["closed"] is False
        assert data["menu"] == [
            {"number": 1, "question": "Review it", "playbook": "dash-menu"},
            {"number": 2, "question": "What changed?", "playbook": "what_changed"},
            {"number": 3, "question": "Plain question", "playbook": None},
            {"number": 4, "question": "Lost one", "playbook": None},
        ]

    def test_a_skill_choice_gives_its_uri(self, mcp_client, menu):
        data = tool_data(call(mcp_client, "get_dash_menu", {"choice": 1}))["data"]
        assert data["menu"] is None and data["picked"]["number"] == 1 and data["picked"]["question"] == "Review it"
        assert data["picked"]["playbook"] == dash_menu.playbook_payload("dash-menu")
        assert data["picked"]["playbook"]["uri"].startswith("skill://")

    def test_a_prompt_choice_gives_its_steps(self, mcp_client, menu):
        playbook = tool_data(call(mcp_client, "get_dash_menu", {"choice": 2}))["data"]["picked"]["playbook"]
        assert playbook["kind"] == "prompt" and playbook["uri"] is None and playbook["steps"].strip()

    def test_a_question_without_a_playbook(self, mcp_client, menu):
        assert tool_data(call(mcp_client, "get_dash_menu", {"choice": 3}))["data"]["picked"]["playbook"] is None

    def test_a_lost_playbook_is_reported_as_missing(self, mcp_client, menu):
        result = tool_data(call(mcp_client, "get_dash_menu", {"choice": 4}))
        assert result["data"]["picked"]["playbook"] is None
        assert any("Menu entry 4" in line and "retired_prompt" in line for line in result["missing"])

    def test_a_choice_beyond_the_menu_is_an_error(self, mcp_client, menu):
        assert "from 1 to 4" in error_text(call(mcp_client, "get_dash_menu", {"choice": 5}))

    @pytest.mark.parametrize("choice", [0, 11])
    def test_a_choice_outside_the_bounds_is_refused(self, mcp_client, menu, choice):
        response = call(mcp_client, "get_dash_menu", {"choice": choice})
        body = response.json()
        assert "error" in body or body["result"]["isError"] is True

    def test_an_empty_menu_says_so(self, mcp_client):
        with patch("mcp_server.dash_menu.load_config", return_value={"MCP_DASH_MENU": []}):
            result = tool_data(call(mcp_client, "get_dash_menu"))
            assert result["data"]["menu"] == [] and any("Dash menu is empty" in line for line in result["missing"])
            assert "empty" in error_text(call(mcp_client, "get_dash_menu", {"choice": 1}))

    def test_it_is_read_only(self, mcp_client, menu):
        before = table_counts()
        call(mcp_client, "get_dash_menu")
        call(mcp_client, "get_dash_menu", {"choice": 2})
        assert table_counts() == before


class TestFormClient:
    def test_the_menu_is_a_pick_list(self, mcp_client, menu):
        params, state = first_round(mcp_client)
        assert params["mode"] == "form" and state
        question = params["requestedSchema"]["properties"]["question"]
        assert question["enum"] == [f"{n}. {e['question']}" for n, e in enumerate(MENU, start=1)]
        assert "oneOf" not in question

    def test_a_repeated_question_picks_its_own_entry(self, mcp_client):
        repeated = [{"question": "Same", "playbook": None}, {"question": "Same", "playbook": "what_changed"}]
        with patch("mcp_server.dash_menu.load_config", return_value={"MCP_DASH_MENU": repeated}):
            _, state = first_round(mcp_client)
            responses = {FORM_KEY: {"action": "accept", "content": {"question": "2. Same"}}}
            data = modern(mcp_client, {}, input_responses=responses, request_state=state).json()["result"]["structuredContent"]["data"]
        assert data["picked"]["number"] == 2 and data["picked"]["playbook"]["kind"] == "prompt"

    def test_accept_returns_the_picked_question(self, mcp_client, menu):
        _, state = first_round(mcp_client)
        responses = {FORM_KEY: {"action": "accept", "content": {"question": "2. What changed?"}}}
        result = modern(mcp_client, {}, input_responses=responses, request_state=state).json()["result"]
        assert result["isError"] is False and "inputRequests" not in result
        data = result["structuredContent"]["data"]
        assert data["picked"]["number"] == 2 and data["picked"]["question"] == "What changed?" and data["picked"]["playbook"]["kind"] == "prompt"

    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_decline_and_cancel_close_the_menu(self, mcp_client, menu, action):
        _, state = first_round(mcp_client)
        result = modern(mcp_client, {}, input_responses={FORM_KEY: {"action": action}}, request_state=state).json()["result"]
        data = result["structuredContent"]["data"]
        assert result["isError"] is False and data["closed"] is True and data["picked"] is None and len(data["menu"]) == 4

    def test_a_given_choice_asks_nothing(self, mcp_client, menu):
        result = modern(mcp_client, {"choice": 1}).json()["result"]
        assert "inputRequests" not in result and result["structuredContent"]["data"]["picked"]["number"] == 1

    def test_no_form_capability_gets_the_numbered_menu(self, mcp_client, menu):
        result = modern(mcp_client, {}, capabilities={}).json()["result"]
        assert "inputRequests" not in result
        data = result["structuredContent"]["data"]
        assert data["picked"] is None and data["closed"] is False and len(data["menu"]) == 4

    def test_an_empty_menu_asks_nothing(self, mcp_client):
        with patch("mcp_server.dash_menu.load_config", return_value={"MCP_DASH_MENU": []}):
            result = modern(mcp_client, {}).json()["result"]
        assert "inputRequests" not in result and result["structuredContent"]["data"]["menu"] == []
