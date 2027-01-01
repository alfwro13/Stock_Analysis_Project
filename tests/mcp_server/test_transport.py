"""Streamable HTTP transport on /mcp: Host/Origin handling, tool list, read-only annotations, lifespans, worker threads, fixed error text."""
import asyncio
import importlib
import json
import pkgutil
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest

from constants import MCP_DESCRIPTION_MAX_CHARS
from mcp_server import transport
from mcp_server.server import server
from mcp_server import tools as tools_package

from .helpers import CHANGE_TOOL_ARGUMENTS, CHANGE_TOOLS, EXPECTED_TOOLS, NOT_READ_ONLY_TOOLS, REPORT_ARGUMENTS, RESEARCH_NOT_ENABLED, TALK_ARGUMENTS, TALK_NOT_ENABLED, call, error_text, rpc, table_counts, tool_data


INLINE_UNITS_TOOLS = {"find_candidates", "get_calendar", "get_changes", "get_ticker_snapshot", "get_watchlist", "screen_universe"}


def _tool_modules() -> dict:
    return {info.name: importlib.import_module(f"{tools_package.__name__}.{info.name}") for info in pkgutil.iter_modules(tools_package.__path__)}


def _units_constant(module) -> dict:
    found = [value for name, value in vars(module).items() if name.startswith("_") and name.endswith("UNITS") and name != "_INLINE_UNITS" and isinstance(value, dict)]
    assert len(found) == 1
    return found[0]


class TestDescriptionSize:
    def test_every_tool_description_fits_the_client_limit(self, mcp_client):
        for tool in rpc(mcp_client, "tools/list").json()["result"]["tools"]:
            assert len(tool["description"]) <= MCP_DESCRIPTION_MAX_CHARS, tool["name"]

    def test_the_server_instructions_fit_the_client_limit(self):
        assert len(server.instructions) <= MCP_DESCRIPTION_MAX_CHARS

    def test_the_tools_whose_units_stay_in_the_answer_are_pinned(self):
        inline = {name for name, module in _tool_modules().items() if getattr(module, "_INLINE_UNITS", None)}
        assert inline == INLINE_UNITS_TOOLS

    def test_every_other_tool_lists_its_result_fields_in_its_description(self, mcp_client):
        descriptions = {tool["name"]: tool["description"] for tool in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        for name, module in _tool_modules().items():
            units = _units_constant(module)
            assert getattr(module, "_INLINE_UNITS", None) == (None if name not in INLINE_UNITS_TOOLS else units), name
            if name not in INLINE_UNITS_TOOLS and units:
                assert "Result fields:" in descriptions[name], name
                assert all(f"- {key}: " in descriptions[name] for key in units), name


class TestResultText:
    """Every answer travels once, as compact JSON text: no tool advertises an outputSchema, so no structuredContent copy is sent."""

    def test_the_answer_is_one_compact_json_text(self, mcp_client):
        result = call(mcp_client, "get_investment_policy").json()["result"]
        text = result["content"][0]["text"]
        assert "structuredContent" not in result and len(result["content"]) == 1
        assert json.loads(text)["data"]["policy"] and "\n" not in text and '", "' not in text

    def test_no_tool_advertises_an_output_schema(self, mcp_client):
        tools = rpc(mcp_client, "tools/list").json()["result"]["tools"]
        assert [t["name"] for t in tools if "outputSchema" in t] == []


class TestHostHandling:
    def test_every_trusted_host_is_accepted_by_both_layers(self, mcp_client):
        import main
        for host in main._TRUSTED_HOSTS:
            response = rpc(mcp_client, "tools/list", headers={"Host": f"{host}:8090"})
            assert response.status_code == 200, host
            response = rpc(mcp_client, "tools/list", headers={"Host": host})
            assert response.status_code == 200, host

    def test_unlisted_host_is_refused(self, mcp_client):
        response = rpc(mcp_client, "tools/list", headers={"Host": "evil.example"})
        assert response.status_code == 400

    def test_foreign_origin_is_refused_by_the_sdk(self, mcp_client):
        response = rpc(mcp_client, "tools/list", headers={"Origin": "http://evil.example"})
        assert response.status_code == 403

    def test_trusted_origin_is_accepted(self, mcp_client):
        assert rpc(mcp_client, "tools/list", headers={"Origin": "http://localhost:8090"}).status_code == 200

    def test_sdk_hosts_mirror_the_trusted_hosts(self):
        settings = transport._transport_security(["a.example", "10.0.0.5"])
        assert settings.enable_dns_rebinding_protection is True
        assert set(settings.allowed_hosts) == {"a.example", "10.0.0.5", "a.example:*", "10.0.0.5:*"}
        assert set(settings.allowed_origins) == {
            f"{scheme}://{host}{port}"
            for host in ("a.example", "10.0.0.5") for scheme in ("http", "https") for port in ("", ":*")
        }


class TestTransport:
    def test_tools_list_is_exactly_the_expected_tools(self, mcp_client):
        tools = rpc(mcp_client, "tools/list").json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == EXPECTED_TOOLS

    def test_every_tool_but_the_change_tools_and_the_data_report_is_declared_read_only_and_only_change_watchlist_destructive(self, mcp_client):
        changing = set()
        for tool in rpc(mcp_client, "tools/list").json()["result"]["tools"]:
            assert tool["annotations"]["destructiveHint"] is (tool["name"] == "change_watchlist")
            if tool["annotations"]["readOnlyHint"] is not True:
                changing.add(tool["name"])
        assert changing == NOT_READ_ONLY_TOOLS

    def test_server_identifies_by_its_canonical_name(self, mcp_client):
        response = rpc(mcp_client, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"},
        })
        assert response.json()["result"]["serverInfo"]["name"] == "MCP Server"

    def test_no_active_lifespan_answers_503(self, mcp_client, monkeypatch):
        monkeypatch.setattr(transport.endpoint, "active", [])
        assert rpc(mcp_client, "tools/list").status_code == 503

    def test_overlapping_lifespans_each_get_their_own_session_manager(self):
        async def scenario():
            before = list(transport.endpoint.active)
            async with transport.run(["localhost"]):
                async with transport.run(["localhost"]):
                    assert len(transport.endpoint.active) == len(before) + 2
                assert len(transport.endpoint.active) == len(before) + 1
            assert transport.endpoint.active == before

        asyncio.run(scenario())

    def test_blocked_tool_call_does_not_stall_an_unrelated_request(self, mcp_client):
        entered, release = Event(), Event()

        def stalled_call(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return [], 0.0

        with patch("mcp_server.tools.get_accounts.list_scope_accounts_with_values", side_effect=stalled_call):
            with ThreadPoolExecutor(max_workers=2) as pool:
                slow = pool.submit(call, mcp_client, "get_accounts")
                try:
                    assert entered.wait(10)
                    unrelated = pool.submit(mcp_client.get, "/static/css/styles.css")
                    assert unrelated.result(timeout=3).status_code == 200
                    assert not slow.done()
                finally:
                    release.set()
                assert slow.result(timeout=20).status_code == 200

    def test_tool_failure_returns_fixed_text_not_the_exception(self, mcp_client):
        with patch("mcp_server.tools.get_accounts.portfolio_metrics_engine.other_accounts_list", side_effect=RuntimeError("secret-path /etc/shadow")):
            response = call(mcp_client, "get_accounts")
        result = response.json()["result"]
        assert result["isError"] is True
        assert "secret-path" not in response.text and "/etc/shadow" not in response.text


class TestReadOnlyGuarantee:
    @pytest.mark.many_connections("calls every MCP tool in one test")
    def test_every_tool_leaves_the_database_unchanged_while_changes_are_not_enabled(self, mcp_client, seeded_accounts):
        before = table_counts()
        tools = rpc(mcp_client, "tools/list").json()["result"]["tools"]
        for tool in tools:
            if tool["name"] in CHANGE_TOOLS:
                refused = error_text(call(mcp_client, tool["name"], CHANGE_TOOL_ARGUMENTS[tool["name"]]))
                assert refused == "Changes are not enabled for this connection."
                continue
            if tool["name"] == "send_talk_message":
                assert error_text(call(mcp_client, "send_talk_message", TALK_ARGUMENTS)) == TALK_NOT_ENABLED
                continue
            if tool["name"] == "research_tickers":
                assert error_text(call(mcp_client, "research_tickers", {"tickers": ["ZZMCP"]})) == RESEARCH_NOT_ENABLED
                continue
            if tool["name"] == "find_ticker":
                tool_data(call(mcp_client, "find_ticker", {"query": "ZZMCP"}))
                continue
            if tool["name"] == "report_data_issue":
                assert tool_data(call(mcp_client, "report_data_issue", REPORT_ARGUMENTS))["data"]["logged"] is True
                continue
            arguments = {"ticker": "ZZMCP"} if "ticker" in tool["inputSchema"].get("properties", {}) else {}
            if "side" in tool["inputSchema"].get("properties", {}):
                arguments["side"] = "sell"
            if "goal" in tool["inputSchema"].get("properties", {}):
                arguments["goal"] = "lower_heat"
            if "report" in tool["inputSchema"].get("properties", {}):
                arguments["report"] = "mean_reversion"
            if "article_id" in tool["inputSchema"].get("properties", {}):
                call(mcp_client, tool["name"], {"article_id": 999_999_999})
                continue
            tool_data(call(mcp_client, tool["name"], arguments))
        assert table_counts() == before


class TestWatchlistAnnotation:
    def test_change_watchlist_alone_is_declared_destructive_because_a_remove_deletes_the_position_target(self, mcp_client):
        tools = {tool["name"]: tool["annotations"] for tool in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        assert tools["change_watchlist"]["destructiveHint"] is True
        assert [name for name, annotations in tools.items() if annotations["destructiveHint"]] == ["change_watchlist"]
