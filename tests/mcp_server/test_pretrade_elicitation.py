"""pretrade_check asks a form-capable modern client for a buy's missing amount and account, and keeps the old error for every other client."""
import json
from unittest.mock import patch

import pytest

from db.account_store import create_account
from db.database import get_connection
from mcp_server import keys
from mcp_server.tools import pretrade_check as pretrade_tool

from .helpers import MCP_KEY, call, error_text, payload, rpc, table_counts
from .test_skills import MODERN_PROTOCOL

pytestmark = pytest.mark.restore_tables("mcp_api_keys", "accounts")

FORM_KEY = "mcp_server.tools.pretrade_check:_ask_buy_inputs"
_RESULT = {
    "scope": "all", "ticker": "ZZPT", "proposed_value": 1000.0, "verdict": "approve", "breached_constraint": None,
    "phi_score": 40.0, "tier": "GREEN", "phi_score_before": 38.0, "tier_before": "GREEN", "red_constraints": [], "var_pct_of_equity": 1.0, "var_tier": "GREEN",
    "weighted_correlation": 0.3, "correlation_tier": "GREEN", "drawdown_pct": 2.0, "drawdown_tier": "GREEN", "hypothetical_weight": 0.05,
    "new_portfolio_total_value": 21000.0, "suggested_reduced_value": None, "risk_cache_date": "2026-10-15",
    "unavailable_inputs": [], "data_warnings": [], "price_note": None,
}
_TAMPERED = "x" + "A" * 60


def modern_call(client, arguments, *, capabilities=None, key=MCP_KEY, input_responses=None, request_state=None):
    caps = {"elicitation": {"form": {}}} if capabilities is None else capabilities
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL, "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": caps,
    }
    params = {"name": "pretrade_check", "arguments": arguments, "_meta": meta}
    if input_responses is not None:
        params["inputResponses"] = input_responses
    if request_state is not None:
        params["requestState"] = request_state
    headers = {"MCP-Protocol-Version": MODERN_PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": "pretrade_check"}
    return rpc(client, "tools/call", params, key=key, headers=headers)


def form_of(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert set(result["inputRequests"]) == {FORM_KEY}, result
    request = result["inputRequests"][FORM_KEY]
    assert request["method"] == "elicitation/create" and request["params"]["mode"] == "form"
    return request["params"]["requestedSchema"], result["requestState"]


def answer(action, **content):
    reply = {"action": action}
    if content:
        reply["content"] = content
    return {FORM_KEY: reply}


def text_of(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is True, result
    return result["content"][0]["text"]


def count_accounts():
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM accounts WHERE account_type = 'Trading'").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def one_account():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM accounts WHERE account_type = 'Trading'")
        conn.commit()
    finally:
        conn.close()
    return create_account("ElicitOnly", "GBP")


@pytest.fixture
def two_accounts():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM accounts WHERE account_type = 'Trading'")
        conn.commit()
    finally:
        conn.close()
    return create_account("ElicitAlpha", "GBP"), create_account("ElicitBeta", "GBP")


@pytest.fixture
def engine():
    with patch.object(pretrade_tool, "evaluate_pretrade_check", return_value=dict(_RESULT)) as mocked:
        yield mocked


class TestWhatIsAsked:
    def test_one_trading_account_asks_for_the_amount_only(self, mcp_client, one_account, engine):
        schema, state = form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}))
        assert list(schema["properties"]) == ["amount"] and state
        engine.assert_not_called()

    def test_several_trading_accounts_ask_for_amount_and_account(self, mcp_client, two_accounts, engine):
        schema, _ = form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}))
        assert set(schema["properties"]) == {"amount", "account"}
        choices = {c["const"]: c["title"] for c in schema["properties"]["account"]["oneOf"]}
        assert choices == {"all": "All accounts", f"acct:{two_accounts[0]}": "ElicitAlpha", f"acct:{two_accounts[1]}": "ElicitBeta"}
        engine.assert_not_called()

    def test_a_named_account_is_not_asked_again(self, mcp_client, two_accounts, engine):
        schema, _ = form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy", "account": f"acct:{two_accounts[0]}"}))
        assert list(schema["properties"]) == ["amount"]

    def test_the_amount_alone_still_asks_for_the_account(self, mcp_client, two_accounts, engine):
        schema, _ = form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy", "amount": 1000}))
        assert list(schema["properties"]) == ["account"]

    def test_amount_and_account_given_means_no_form(self, mcp_client, two_accounts, engine):
        response = modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy", "amount": 1000, "account": "all"})
        assert "inputRequests" not in response.json()["result"] and response.json()["result"]["isError"] is False
        assert engine.call_args.args[0] == "all"

    def test_amount_given_and_one_account_means_no_form(self, mcp_client, one_account, engine):
        response = modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy", "amount": 1000})
        assert "inputRequests" not in response.json()["result"] and response.json()["result"]["isError"] is False

    def test_a_sell_never_asks(self, mcp_client, two_accounts):
        with patch.object(pretrade_tool, "_require_open_position"), patch.object(pretrade_tool, "_sell_context", return_value={"scope": "all"}) as sell, patch.object(pretrade_tool, "envelope", return_value={"data": {}}):
            response = modern_call(mcp_client, {"ticker": "ZZPT", "side": "sell"})
        assert "inputRequests" not in response.json()["result"]
        sell.assert_called_once()


class TestCapability:
    def test_no_capability_keeps_the_old_error(self, mcp_client, one_account, engine):
        response = modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}, capabilities={})
        assert "inputRequests" not in response.json()["result"]
        assert text_of(response).startswith("Error executing tool pretrade_check: amount is required for a buy")

    def test_a_legacy_protocol_call_keeps_the_old_error(self, mcp_client, one_account):
        text = error_text(call(mcp_client, "pretrade_check", {"ticker": "ZZPT", "side": "buy"}))
        assert text.startswith("amount is required for a buy") and "GBP" in text

    def test_url_only_elicitation_is_not_a_form(self, mcp_client, one_account, engine):
        response = modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}, capabilities={"elicitation": {"url": {}}})
        assert "inputRequests" not in response.json()["result"] and "amount is required for a buy" in text_of(response)

    def test_bare_elicitation_counts_as_form(self, mcp_client, one_account, engine):
        form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}, capabilities={"elicitation": {}}))

    def test_form_and_url_together_is_a_form(self, mcp_client, one_account, engine):
        form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}, capabilities={"elicitation": {"form": {}, "url": {}}}))


class TestAnswers:
    def test_accept_runs_the_check_with_the_answers(self, mcp_client, two_accounts, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        scope = f"acct:{two_accounts[1]}"
        response = modern_call(mcp_client, arguments, input_responses=answer("accept", amount=1234, account=scope), request_state=state)
        result = response.json()["result"]
        assert result["isError"] is False and "inputRequests" not in result
        assert engine.call_args.args[0] == scope and engine.call_args.args[2] == 1234
        assert payload(result)["data"]["account"] == scope

    def test_accept_all_accounts(self, mcp_client, two_accounts, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        modern_call(mcp_client, arguments, input_responses=answer("accept", amount=500, account="all"), request_state=state)
        assert engine.call_args.args[0] == "all" and engine.call_args.args[2] == 500

    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_decline_and_cancel_close_the_call(self, mcp_client, one_account, engine, action):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        response = modern_call(mcp_client, arguments, input_responses=answer(action), request_state=state)
        assert text_of(response) == f"Error executing tool pretrade_check: {pretrade_tool._FORM_CLOSED}"
        engine.assert_not_called()

    def test_an_account_that_is_not_a_scope_is_a_curated_error(self, mcp_client, two_accounts, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        response = modern_call(mcp_client, arguments, input_responses=answer("accept", amount=100, account="acct:999999"), request_state=state)
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["isError"] is True and "Unknown account. Valid values:" in result["content"][0]["text"] and "999999" not in result["content"][0]["text"]
        engine.assert_not_called()


class TestReplay:
    def test_state_from_one_key_is_refused_for_another(self, mcp_client, one_account, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        other = keys.create_key("Second key")
        response = modern_call(mcp_client, arguments, key=other["key"], input_responses=answer("accept", amount=100), request_state=state)
        assert refused(response)
        engine.assert_not_called()

    def test_changed_arguments_do_not_reuse_the_old_answer(self, mcp_client, one_account, engine):
        _, state = form_of(modern_call(mcp_client, {"ticker": "ZZPT", "side": "buy"}))
        response = modern_call(mcp_client, {"ticker": "ZZOT", "side": "buy"}, input_responses=answer("accept", amount=100), request_state=state)
        engine.assert_not_called()
        assert refused(response)

    def test_a_tampered_state_is_refused(self, mcp_client, one_account, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        _, state = form_of(modern_call(mcp_client, arguments))
        for bad in (_TAMPERED, state[:-4] + ("AAAA" if state[-4:] != "AAAA" else "BBBB")):
            response = modern_call(mcp_client, arguments, input_responses=answer("accept", amount=100), request_state=bad)
            assert refused(response)
        engine.assert_not_called()


def refused(response) -> bool:
    # The JSON-RPC error is the refusal; its HTTP status is the SDK's choice.
    return response.json().get("error", {}).get("data", {}).get("reason") == "invalid_request_state"


class TestReadOnly:
    def test_a_full_round_trip_writes_nothing(self, mcp_client, two_accounts, engine):
        arguments = {"ticker": "ZZPT", "side": "buy"}
        before = table_counts()
        _, state = form_of(modern_call(mcp_client, arguments))
        modern_call(mcp_client, arguments, input_responses=answer("accept", amount=100, account="all"), request_state=state)
        assert table_counts() == before
