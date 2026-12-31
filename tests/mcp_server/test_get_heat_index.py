"""get_heat_index tool: score, contributors and their cap, not computed yet, an older method, missing inputs, nightly stale limit."""
from unittest.mock import patch

import pytest

from constants import HEAT_INDEX_METHOD_VERSION
from db.database import get_connection
from db.helpers import parse_utc_epoch
from mcp_server.tools import get_heat_index as get_heat_index_tool

from .helpers import call, rpc, table_counts, tool_data, tool_units

pytestmark = pytest.mark.restore_tables("portfolio_heat_index_history", "data_migrations")


_HEAT_ROW = {
    "scope": "all", "scope_label": "All Accounts", "phi_score": 62.5, "tier": "YELLOW",
    "var_pct_of_equity": 2.4, "var_tier": "YELLOW", "max_correlation": 0.93, "weighted_correlation": 0.81, "correlation_tier": "RED",
    "raw_tier": "YELLOW", "fund_contents_unknown": None,
    "drawdown_pct": 6.1, "drawdown_tier": "YELLOW",
    "breakdown_json": '["VaR (95%, 1-day, recent volatility): 2.4% of equity (YELLOW)", "Risk-Weighted Correlation: 0.81 (RED)"]',
}


def _contribution(ticker, score, tier="YELLOW"):
    return {"ticker": ticker, "risk_score": score, "risk_tier": tier, "marginal_var_contribution_pct": 12.5,
            "max_pairwise_correlation": 0.7, "stop_distance_pct": 3.2}


@pytest.fixture
def heat_tables():
    tables = ("portfolio_heat_index", "ticker_risk_contribution")
    conn = get_connection()
    try:
        saved = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
        for t in tables:
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    finally:
        conn.close()
    try:
        yield
    finally:
        conn = get_connection()
        try:
            for t in tables:
                conn.execute(f"DELETE FROM {t}")
                for row in saved[t]:
                    conn.execute(f"INSERT INTO {t} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            conn.commit()
        finally:
            conn.close()


class TestGetHeatIndex:
    def _heat(self, mcp_client):
        return tool_data(call(mcp_client, "get_heat_index"))

    def test_envelope_units_and_score(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 80.0, "RED")])
        data = self._heat(mcp_client)
        assert set(data) == {"as_of", "age_seconds", "market_state", "session", "freshness", "pending_features", "base_currency", "stale", "incomplete", "missing", "expected", "dip_radar", "data"}
        assert tool_units(mcp_client, "get_heat_index")["phi_score"].startswith("0-100 composite")
        heat = data["data"]["heat_index"]
        assert (heat["phi_score"], heat["tier"]) == (62.5, "YELLOW")
        assert heat["var"] == {"pct_of_equity": 2.4, "tier": "YELLOW"}
        assert heat["weighted_correlation"] == {"value": 0.81, "tier": "RED"}
        assert "max_correlation" not in heat and "raw_tier" not in heat and "method_note" not in data["data"]
        assert heat["max_drawdown"] == {"pct": 6.1, "tier": "YELLOW"}
        assert heat["breakdown"] == ["VaR (95%, 1-day, recent volatility): 2.4% of equity (YELLOW)", "Risk-Weighted Correlation: 0.81 (RED)"]
        assert heat["computed_at"].endswith("Z") and data["as_of"] is not None
        assert data["missing"] == [] and data["stale"] is False

    def test_old_prices_mark_the_answer_behind_whatever_the_scan_time(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        persist_heat_index(dict(_HEAT_ROW))
        with patch.object(get_heat_index_tool, "held_risk_note", return_value="Old prices: 3 of 4 holdings."):
            data = self._heat(mcp_client)
        assert data["stale"] is True
        assert (data["freshness"]["status"], data["freshness"]["reason"]) == ("behind", "Old prices: 3 of 4 holdings.")

    def test_raw_tier_is_given_only_when_this_scan_differs_from_the_shown_colour(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        persist_heat_index({**_HEAT_ROW, "tier": "RED", "raw_tier": "GREEN"})
        heat = self._heat(mcp_client)["data"]["heat_index"]
        assert (heat["tier"], heat["raw_tier"]) == ("RED", "GREEN")

    def test_method_note_appears_when_scores_of_an_older_method_exist(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index_history")
            conn.commit()
        finally:
            conn.close()
        persist_heat_index(dict(_HEAT_ROW))
        assert "method_note" not in self._heat(mcp_client)["data"]
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO portfolio_heat_index_history (scope, snapshot_date, phi_score, tier, recorded_at) "
                "VALUES ('all', '2020-01-02', 80.0, 'RED', '2020-01-02 19:00:00')"
            )
            conn.commit()
        finally:
            conn.close()
        assert "new method" in self._heat(mcp_client)["data"]["method_note"]

    def test_a_row_of_an_older_method_is_not_computed_and_pending_not_missing(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 80.0, "RED")])
        conn = get_connection()
        try:
            conn.execute("UPDATE portfolio_heat_index SET method_version = ?", (HEAT_INDEX_METHOD_VERSION - 1,))
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES ('feature_live:heat_index_method', '2999-01-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()
        data = self._heat(mcp_client)
        assert data["data"]["heat_index"] is None and data["missing"] == []
        assert [entry["feature"] for entry in data["pending_features"]] == ["Heat Index by recent volatility"]
        assert data["data"]["top_risk_contributors"] == []
        assert data["stale"] is False and data["freshness"]["reason"] == "No data yet: see pending_features."

    @pytest.mark.parametrize("run_missed, stale", [(False, False), (True, True)])
    def test_an_empty_answer_is_behind_only_when_a_run_was_missed_since_the_reset(self, mcp_client, heat_tables, monkeypatch, run_missed, stale):
        from mcp_server import freshness
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES ('feature_live:heat_index_method', '2999-01-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(freshness, "schedule_behind", lambda job_id, as_of, **kwargs: as_of is None or run_missed)
        data = self._heat(mcp_client)
        assert bool(data["pending_features"]) is not stale and bool(data["missing"]) is stale and data["stale"] is stale
        assert (data["freshness"]["status"] == "behind") is stale

    def test_top_contributors_are_the_hottest_five_in_order(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution(f"ZZH{i}", float(i * 10)) for i in range(1, 8)])
        contributors = self._heat(mcp_client)["data"]["top_risk_contributors"]
        assert [c["ticker"] for c in contributors] == ["ZZH7", "ZZH6", "ZZH5", "ZZH4", "ZZH3"]
        assert len(contributors) == get_heat_index_tool.HEAT_TOP_CONTRIBUTORS
        assert set(contributors[0]) == {"ticker", "risk_score", "risk_tier", "marginal_var_contribution_pct", "max_pairwise_correlation", "stop_distance_pct"}

    def test_not_computed_yet_is_null_and_marked_missing(self, mcp_client, heat_tables, monkeypatch):
        monkeypatch.setattr(get_heat_index_tool, "pending", lambda key: None)  # as after the first job run, when an empty table is a real gap
        data = self._heat(mcp_client)
        assert data["data"] == {"heat_index": None, "next_scan_at": None, "top_risk_contributors": []}
        assert data["as_of"] is None and data["incomplete"] is True
        assert any("has not been computed yet" in item for item in data["missing"])

    def test_next_scan_time_is_the_schedulers_next_run(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        persist_heat_index(dict(_HEAT_ROW))
        with patch.object(get_heat_index_tool, "next_run_epoch", return_value=1_700_000_000.0) as scheduled:
            data = self._heat(mcp_client)
        scheduled.assert_called_once_with("risk_orchestrator_job")
        assert data["data"]["next_scan_at"] == "2023-11-14T22:13:20Z"
        assert "previous scan" in tool_units(mcp_client, "get_heat_index")["next_scan_at"]

    def test_unavailable_input_is_flagged_not_shown_as_zero(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index({**_HEAT_ROW, "phi_score": None, "tier": None, "var_pct_of_equity": None, "var_tier": None})
        persist_ticker_contributions([_contribution("ZZH1", 10.0)])
        data = self._heat(mcp_client)
        heat = data["data"]["heat_index"]
        assert heat["var"] == {"pct_of_equity": None, "tier": None}
        assert (heat["phi_score"], heat["tier"]) == (None, None)
        assert data["missing"] == ["Heat Index VaR input is not available, so the score and tier are withheld"]

    def test_contributor_without_a_score_is_flagged_and_listed_last(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", None, None), _contribution("ZZH2", 10.0, "GREEN")])
        data = self._heat(mcp_client)
        assert [c["ticker"] for c in data["data"]["top_risk_contributors"]] == ["ZZH2", "ZZH1"]
        assert data["data"]["top_risk_contributors"][1]["risk_score"] is None
        assert any("no Risk Contribution score" in item for item in data["missing"])

    def test_a_treasury_bill_without_a_score_is_not_reported_as_missing(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 80.0, "RED"), _contribution("TBILL-7", None, None)])
        data = self._heat(mcp_client)
        assert [c["ticker"] for c in data["data"]["top_risk_contributors"]] == ["ZZH1", "TBILL-7"]
        assert data["missing"] == []

    def test_score_without_contributors_is_marked(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        persist_heat_index(dict(_HEAT_ROW))
        data = self._heat(mcp_client)
        assert data["data"]["top_risk_contributors"] == []
        assert data["missing"] == ["No per-position Risk Contribution rows exist yet"]

    def test_as_of_is_the_newer_of_the_two_writes(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 10.0)])
        conn = get_connection()
        try:
            conn.execute("UPDATE ticker_risk_contribution SET last_updated = '2026-10-14 19:05:00'")
            conn.commit()
        finally:
            conn.close()
        data = self._heat(mcp_client)
        assert data["as_of"] == data["data"]["heat_index"]["computed_at"]
        with patch("scheduling.scheduler_engine.last_due_run_epoch", return_value=None), \
                patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), \
                patch("mcp_server.envelope.time.time", return_value=parse_utc_epoch("2026-10-21 10:00:00")):
            assert get_heat_index_tool.get_heat_index()["stale"] is True

    def test_a_missed_nightly_run_turns_stale_only_after_several_days(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 10.0)])
        conn = get_connection()
        try:
            conn.execute("UPDATE portfolio_heat_index SET last_updated = '2026-10-14 19:05:00'")
            conn.commit()
        finally:
            conn.close()
        with patch("scheduling.scheduler_engine.last_due_run_epoch", return_value=None):
            with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), \
                    patch("mcp_server.envelope.time.time", return_value=parse_utc_epoch("2026-10-16 10:00:00")):
                assert get_heat_index_tool.get_heat_index()["stale"] is False
            with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), \
                    patch("mcp_server.envelope.time.time", return_value=parse_utc_epoch("2026-10-21 10:00:00")):
                assert get_heat_index_tool.get_heat_index()["stale"] is True

    @pytest.mark.parametrize("due, behind", [("2026-10-15 01:00:00", True), ("2026-10-14 19:00:00", False)])
    def test_a_scheduled_nightly_run_due_after_the_stamp_is_behind(self, mcp_client, heat_tables, due, behind):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 10.0)])
        conn = get_connection()
        try:
            conn.execute("UPDATE portfolio_heat_index SET last_updated = '2026-10-14 19:05:00'")
            conn.commit()
        finally:
            conn.close()
        with patch("scheduling.scheduler_engine.last_due_run_epoch", return_value=parse_utc_epoch(due)), \
                patch("mcp_server.envelope.get_exchange_session_state", return_value="open"), \
                patch("mcp_server.freshness.time.time", return_value=parse_utc_epoch("2026-10-16 10:00:00")), \
                patch("mcp_server.envelope.time.time", return_value=parse_utc_epoch("2026-10-16 10:00:00")):
            assert get_heat_index_tool.get_heat_index()["stale"] is behind

    def test_takes_no_arguments_and_reads_the_all_scope_only(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index
        persist_heat_index({**_HEAT_ROW, "scope": "acct:1", "scope_label": "Other", "phi_score": 99.0, "tier": "RED"})
        assert self._heat(mcp_client)["data"]["heat_index"] is None
        tool = next(t for t in rpc(mcp_client, "tools/list").json()["result"]["tools"] if t["name"] == "get_heat_index")
        assert tool["inputSchema"].get("properties", {}) == {}

    def test_leaves_the_database_unchanged(self, mcp_client, heat_tables):
        from risk.risk_orchestrator_engine import persist_heat_index, persist_ticker_contributions
        persist_heat_index(dict(_HEAT_ROW))
        persist_ticker_contributions([_contribution("ZZH1", 10.0)])
        before = table_counts()
        self._heat(mcp_client)
        assert table_counts() == before
