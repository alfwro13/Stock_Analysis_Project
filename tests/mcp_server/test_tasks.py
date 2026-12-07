"""The MCP Tasks extension for research_tickers: advertisement, task reply vs plain reply, tasks/get, tasks/cancel, credential binding and the modern-protocol-only methods."""

import pytest

from mcp_server import keys, tasks
from mcp_server.tasks import TASKS_EXTENSION

from .helpers import MCP_KEY, RESEARCH_NOT_ENABLED, rpc
from .test_research_tickers import A, B, rows, settings, thread  # noqa: F401  settings and thread are fixtures
from .test_skills import MODERN_PROTOCOL

pytestmark = [
    pytest.mark.usefixtures("offline_yahoo"),
    pytest.mark.restore_tables("mcp_write_log", "mcp_api_keys", "mcp_oauth_grants"),
]


def modern(client, method, params=None, *, capable=True, key=MCP_KEY, version=MODERN_PROTOCOL):
    meta = {"io.modelcontextprotocol/protocolVersion": version, "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"}}
    if capable:
        meta["io.modelcontextprotocol/clientCapabilities"] = {"extensions": {TASKS_EXTENSION: {}}}
    else:
        meta["io.modelcontextprotocol/clientCapabilities"] = {}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if method == "tools/call":
        headers["Mcp-Name"] = params["name"]
    return rpc(client, method, {**(params or {}), "_meta": meta}, key=key, headers=headers)


def start(client, tickers, **kwargs):
    return modern(client, "tools/call", {"name": "research_tickers", "arguments": {"tickers": tickers}}, **kwargs)


def result(response):
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def error(response):
    assert response.status_code in (200, 400), response.text
    return response.json()["error"]


class TestAdvertisement:
    def test_server_discover_lists_the_extension_with_empty_settings(self, mcp_client):
        found = result(modern(mcp_client, "server/discover", capable=True))
        assert found["capabilities"]["extensions"][TASKS_EXTENSION] == {}


class TestToolCall:
    def test_a_client_with_the_extension_gets_a_task_while_the_run_is_working(self, mcp_client, thread):
        reply = result(start(mcp_client, [A, B]))
        assert reply["resultType"] == "task"
        assert reply["status"] == "working" and reply["taskId"]
        assert reply["statusMessage"] == "0 of 2 tickers finished; waiting for the research thread."
        assert reply["ttlMs"] == tasks.MCP_RESEARCH_RUN_TTL_SECONDS * 1000 and reply["pollIntervalMs"] == tasks.MCP_RESEARCH_POLL_INTERVAL_MS
        assert reply["createdAt"] and reply["lastUpdatedAt"] and "result" not in reply
        assert len(rows()) == 2

    def test_a_client_without_the_extension_gets_the_plain_queued_result(self, mcp_client, thread):
        reply = result(start(mcp_client, [A], capable=False))
        assert reply.get("resultType") != "task" and reply["isError"] is False
        data = reply["structuredContent"]["data"]
        assert data["state"] == "working" and [t["status"] for t in data["tickers"]] == ["queued"]

    def test_a_legacy_request_gets_the_plain_result(self, mcp_client, thread):
        reply = result(rpc(mcp_client, "tools/call", {"name": "research_tickers", "arguments": {"tickers": [A]}}))
        assert reply.get("resultType") != "task" and reply["structuredContent"]["data"]["run_id"]

    def test_a_run_that_already_finished_is_returned_as_the_plain_result(self, mcp_client, thread):
        first = result(start(mcp_client, [A]))
        thread.run()
        again = result(start(mcp_client, [A]))
        assert first["resultType"] == "task"
        assert again.get("resultType") != "task"
        assert again["structuredContent"]["data"]["tickers"][0]["status"] == "skipped"

    def test_a_refused_call_is_the_error_result_not_a_task(self, mcp_client, thread, settings):
        settings["MCP_RESEARCH_ENABLED"] = False
        reply = result(start(mcp_client, [A]))
        assert reply.get("resultType") != "task" and reply["isError"] is True
        assert reply["content"][0]["text"].endswith(RESEARCH_NOT_ENABLED)

    def test_other_tools_are_never_turned_into_tasks(self, mcp_client, thread):
        reply = result(modern(mcp_client, "tools/call", {"name": "get_heat_index", "arguments": {}}))
        assert reply.get("resultType") != "task"


class TestTasksGet:
    def test_a_working_task_reports_its_progress(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A, B]))["taskId"]
        reply = result(modern(mcp_client, "tasks/get", {"taskId": task_id}))
        assert reply["resultType"] == "complete" and reply["taskId"] == task_id
        assert reply["status"] == "working" and reply["statusMessage"] == "0 of 2 tickers finished; waiting for the research thread."
        assert "result" not in reply

    def test_a_completed_task_carries_the_tool_result_inline(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A, B]))["taskId"]
        thread.run()
        reply = result(modern(mcp_client, "tasks/get", {"taskId": task_id}))
        assert reply["status"] == "completed" and reply["statusMessage"] == "Research finished: 2 done."
        tool_result = reply["result"]
        assert "isError" not in tool_result or tool_result["isError"] is False
        data = tool_result["structuredContent"]["data"]
        assert data["run_id"] == task_id and data["state"] == "completed"
        assert [(t["ticker"], t["status"]) for t in data["tickers"]] == [(A, "done"), (B, "done")]
        assert [s["result"] for s in data["tickers"][0]["steps"]] == ["done", "skipped"]
        assert tool_result["content"] == [{"type": "text", "text": f"research_tickers: the full answer is in structuredContent (as_of {tool_result['structuredContent']['as_of']}, freshness {tool_result['structuredContent']['freshness']['status']})."}]

    def test_a_cancelled_before_it_ran_task_reports_cancelled(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A]))["taskId"]
        result(modern(mcp_client, "tasks/cancel", {"taskId": task_id}))
        assert result(modern(mcp_client, "tasks/get", {"taskId": task_id}))["status"] == "cancelled"

    def test_the_task_can_be_read_without_declaring_the_extension(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A]))["taskId"]
        assert result(modern(mcp_client, "tasks/get", {"taskId": task_id}, capable=False))["taskId"] == task_id


class TestTasksCancel:
    def test_cancel_acknowledges_and_drops_the_queued_tickers(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A, B]))["taskId"]
        assert result(modern(mcp_client, "tasks/cancel", {"taskId": task_id}))["resultType"] == "complete"
        assert sorted((r["ticker"], r["status"], r["failure_reason"]) for r in rows()) == [(A, "failed", "cancelled"), (B, "failed", "cancelled")]
        thread.run()
        thread.refresh.assert_not_called()

    def test_update_acknowledges_a_known_task(self, mcp_client, thread):
        task_id = result(start(mcp_client, [A]))["taskId"]
        assert result(modern(mcp_client, "tasks/update", {"taskId": task_id}))["resultType"] == "complete"


class TestBindingAndErrors:
    @pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
    def test_an_unknown_task_id_is_invalid_params(self, mcp_client, thread, method):
        found = error(modern(mcp_client, method, {"taskId": "no-such-task"}))
        assert found["code"] == -32602 and found["message"] == tasks.UNKNOWN_TASK

    @pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
    def test_another_connections_task_looks_the_same_as_an_unknown_one(self, mcp_client, thread, method):
        task_id = result(start(mcp_client, [A]))["taskId"]
        other = keys.hash_key("another-mcp-key-do-not-use")
        from db import mcp_keys as db_mcp_keys
        other_id = db_mcp_keys.add_key("Other key", other, "2026-10-01 09:00:00")
        keys.invalidate()
        try:
            found = error(modern(mcp_client, method, {"taskId": task_id}, key="another-mcp-key-do-not-use"))
            assert found["code"] == -32602 and found["message"] == tasks.UNKNOWN_TASK
            assert all(r["status"] == "executing" for r in rows())
        finally:
            db_mcp_keys.delete_key(other_id)
            keys.invalidate()
        assert result(modern(mcp_client, "tasks/get", {"taskId": task_id}))["status"] == "working"

    @pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
    def test_the_methods_do_not_exist_on_the_legacy_protocol(self, mcp_client, thread, method):
        task_id = result(start(mcp_client, [A]))["taskId"]
        assert error(rpc(mcp_client, method, {"taskId": task_id}))["code"] == -32601

    def test_a_task_id_is_required(self, mcp_client, thread):
        assert error(modern(mcp_client, "tasks/get", {}))["code"] == -32602

    def test_the_methods_need_the_mcp_key(self, mcp_client, thread):
        assert modern(mcp_client, "tasks/get", {"taskId": "x"}, key=None).status_code == 401
