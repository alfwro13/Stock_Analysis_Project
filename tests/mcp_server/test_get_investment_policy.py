"""get_investment_policy: the same text as the policy resource, as a read-only tool a client can always allow."""
import os

import pytest

import constants
from mcp_server.resources import investment_policy as policy_resource

from .helpers import call, rpc, table_counts, tool_data


@pytest.fixture
def policy_path(tmp_path, monkeypatch):
    path = tmp_path / "investment_policy.md"
    monkeypatch.setattr(policy_resource, "POLICY_PATH", path)
    return path


def _resource_text(client):
    return rpc(client, "resources/read", {"uri": policy_resource.POLICY_URI}).json()["result"]["contents"][0]["text"]


class TestGetInvestmentPolicy:
    def test_listed_as_read_only(self, mcp_client):
        tools = {t["name"]: t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"]}
        annotations = tools["get_investment_policy"]["annotations"]
        assert annotations["readOnlyHint"] is True and annotations["destructiveHint"] is False

    def test_configured_policy_matches_the_resource_and_dates_the_save(self, mcp_client, policy_path):
        policy_path.write_text("# My policy\n\n- Max position: 10%\n", encoding="utf-8")
        os.utime(policy_path, (1764000000, 1764000000))
        data = tool_data(call(mcp_client, "get_investment_policy"))
        assert data["data"]["policy"] == _resource_text(mcp_client) == "# My policy\n\n- Max position: 10%\n"
        assert data["as_of"].startswith("2025-11-24T")
        assert list(data) == ["as_of", "data"]

    def test_missing_policy_gives_the_resource_notice_and_a_missing_line(self, mcp_client, policy_path):
        data = tool_data(call(mcp_client, "get_investment_policy"))
        assert data["data"]["policy"] == _resource_text(mcp_client)
        assert data["data"]["policy"].startswith("POLICY NOT CONFIGURED")
        assert list(data) == ["as_of", "missing", "data"]
        assert data["as_of"] is None
        assert data["missing"] == ["The investment policy is not configured: data/investment_policy.md is missing or empty"]

    def test_oversize_policy_is_refused_whole(self, mcp_client, policy_path):
        policy_path.write_text("x" * (constants.INVESTMENT_POLICY_MAX_CHARS + 1), encoding="utf-8")
        data = tool_data(call(mcp_client, "get_investment_policy"))
        assert data["data"]["policy"].startswith("POLICY NOT LOADED")
        assert "x" * 50 not in data["data"]["policy"]
        assert data["missing"][0].startswith("The investment policy could not be loaded")

    def test_writes_nothing(self, mcp_client, policy_path):
        policy_path.write_text("policy", encoding="utf-8")
        before = table_counts()
        tool_data(call(mcp_client, "get_investment_policy"))
        assert table_counts() == before
        assert policy_path.read_text(encoding="utf-8") == "policy"
