"""
tests/test_risk_orchestrator_engine.py — Risk Orchestrator (Portfolio Heat Index) tests

Covers:
  • _sub_score() / _tier_for() — normalization and tier-bucketing boundary conditions
  • persist_heat_index() / persist_ticker_contributions() — DB round-trip
  • run_scan() — wires compute + persist together
  • scheduling.scheduler_jobs.run_risk_orchestrator_job() — runner-level wiring
"""

import json
from unittest.mock import MagicMock, patch

import pytest


from scheduling import scheduler_jobs
from constants import RISK_DIGEST_TALK_TOP_MOVERS
from db.database import get_connection
from risk.risk_orchestrator_engine import (
    _sub_score,
    _tier_for,
    _heat_inputs,
    compute_portfolio_heat,
    compute_ticker_risk_contributions,
    get_critical_scopes,
    get_ticker_risk_contributions,
    _tickers_with_rising_stop,
    build_daily_digest,
    persist_heat_index,
    persist_ticker_contributions,
    run_scan,
    evaluate_pretrade_check,
    TIER_GREEN,
    TIER_YELLOW,
    TIER_RED,
)

pytestmark = pytest.mark.restore_tables("alert_state", "portfolio_heat_index", "portfolio_heat_index_history", "system_notifications")


def _ro_config():
    return {
        "SCHEDULING": {"RISK_ORCHESTRATOR": {
            "THRESHOLDS": {
                "PHI_YELLOW": 40, "PHI_RED": 75,
                "VAR_PCT_YELLOW": 2.0, "VAR_PCT_RED": 4.0,
                "MAX_CORR_YELLOW": 0.5, "MAX_CORR_RED": 0.75,
                "DRAWDOWN_PCT_YELLOW": 5.0, "DRAWDOWN_PCT_RED": 10.0,
            },
            "WEIGHTS": {"VAR": 0.4, "CORRELATION": 0.3, "DRAWDOWN": 0.3},
        }},
    }


class TestSubScore:
    def test_none_returns_zero(self):
        assert _sub_score(None, 2.0, 4.0) == 0.0

    def test_zero_returns_zero(self):
        assert _sub_score(0.0, 2.0, 4.0) == 0.0

    def test_below_yellow_scales_linearly_0_to_50(self):
        assert _sub_score(1.0, 2.0, 4.0) == 25.0

    def test_at_yellow_boundary_is_50(self):
        assert _sub_score(2.0, 2.0, 4.0) == 50.0

    def test_between_yellow_and_red_scales_50_to_100(self):
        assert _sub_score(3.0, 2.0, 4.0) == 75.0

    def test_at_red_boundary_is_100(self):
        assert _sub_score(4.0, 2.0, 4.0) == 100.0

    def test_beyond_red_is_clamped_at_100(self):
        assert _sub_score(10.0, 2.0, 4.0) == 100.0

    def test_uses_absolute_value(self):
        assert _sub_score(-3.0, 2.0, 4.0) == 75.0


class TestTierFor:
    def test_below_yellow_is_green(self):
        assert _tier_for(39.9, 40.0, 75.0) == TIER_GREEN

    def test_at_yellow_boundary_is_yellow(self):
        assert _tier_for(40.0, 40.0, 75.0) == TIER_YELLOW

    def test_at_red_boundary_is_red(self):
        assert _tier_for(75.0, 40.0, 75.0) == TIER_RED

    def test_above_red_is_red(self):
        assert _tier_for(99.0, 40.0, 75.0) == TIER_RED


@pytest.mark.db
class TestPersistHeatIndex:
    def test_insert_then_upsert_round_trip(self):
        result = {
            "scope": "all", "scope_label": "All Accounts", "phi_score": 42.5, "tier": "YELLOW",
            "var_pct_of_equity": 2.1, "var_tier": "YELLOW", "max_correlation": 0.6,
            "correlation_tier": "YELLOW", "drawdown_pct": 3.0, "drawdown_tier": "GREEN",
            "breakdown_json": "[]",
        }
        persist_heat_index(result)
        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM portfolio_heat_index WHERE scope = 'all'").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["phi_score"] == 42.5
        assert row["tier"] == "YELLOW"

        result["phi_score"] = 80.0
        result["tier"] = "RED"
        persist_heat_index(result)
        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM portfolio_heat_index WHERE scope = 'all'").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["phi_score"] == 80.0
        assert rows[0]["tier"] == "RED"


@pytest.mark.db
class TestPersistTickerContributions:
    def test_replaces_all_rows_on_each_call(self):
        persist_ticker_contributions([
            {"ticker": "AAA", "risk_score": 10.0, "risk_tier": "GREEN",
             "marginal_var_contribution_pct": 5.0, "max_pairwise_correlation": 0.2, "stop_distance_pct": 10.0},
        ])
        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM ticker_risk_contribution").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["ticker"] == "AAA"

        persist_ticker_contributions([
            {"ticker": "BBB", "risk_score": 90.0, "risk_tier": "RED",
             "marginal_var_contribution_pct": 60.0, "max_pairwise_correlation": 0.9, "stop_distance_pct": 0.5},
        ])
        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM ticker_risk_contribution").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["ticker"] == "BBB"


def _contribution(ticker, score):
    return {"ticker": ticker, "risk_score": score, "risk_tier": "YELLOW", "marginal_var_contribution_pct": 5.0,
            "max_pairwise_correlation": 0.2, "stop_distance_pct": 10.0}


@pytest.fixture
def contributions_cleanup():
    yield
    conn = get_connection()
    try:
        conn.execute("DELETE FROM ticker_risk_contribution")
        conn.execute("DELETE FROM portfolio_heat_index WHERE scope = 'all'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.db
@pytest.mark.usefixtures("contributions_cleanup")
class TestGetTickerRiskContributions:
    def test_empty_table_is_an_empty_list(self):
        persist_ticker_contributions([])
        assert get_ticker_risk_contributions() == []
        assert get_ticker_risk_contributions(3) == []

    def test_highest_risk_score_first_with_a_deterministic_tie_break(self):
        persist_ticker_contributions([_contribution("CCC", 50.0), _contribution("AAA", 50.0), _contribution("BBB", 90.0)])
        assert [r["ticker"] for r in get_ticker_risk_contributions()] == ["BBB", "AAA", "CCC"]

    def test_limit_keeps_the_hottest_rows(self):
        persist_ticker_contributions([_contribution(f"T{i}", float(i)) for i in range(10)])
        assert [r["ticker"] for r in get_ticker_risk_contributions(3)] == ["T9", "T8", "T7"]
        assert len(get_ticker_risk_contributions()) == 10

    def test_rows_carry_every_stored_column(self):
        persist_ticker_contributions([_contribution("AAA", 12.5)])
        row = get_ticker_risk_contributions()[0]
        assert set(row) == {"ticker", "risk_score", "risk_tier", "marginal_var_contribution_pct",
                            "max_pairwise_correlation", "stop_distance_pct", "last_updated"}

    def test_status_route_serves_every_ticker_hottest_first_and_the_parsed_scopes(self, client):
        persist_heat_index({
            "scope": "all", "scope_label": "All Accounts", "phi_score": 42.5, "tier": "YELLOW", "var_pct_of_equity": 1.0,
            "var_tier": "GREEN", "max_correlation": 0.6, "correlation_tier": "YELLOW", "drawdown_pct": 3.0,
            "drawdown_tier": "GREEN", "breakdown_json": '["a", "b"]',
        })
        persist_ticker_contributions([_contribution("LOW", 5.0), _contribution("HIGH", 95.0), _contribution("MID", 50.0)])
        body = client.get("/api/risk-orchestrator/status").json()
        assert body["status"] == "success"
        assert [t["ticker"] for t in body["tickers"]] == ["HIGH", "MID", "LOW"]
        assert set(body["tickers"][0]) == {"ticker", "risk_score", "risk_tier", "marginal_var_contribution_pct",
                                           "max_pairwise_correlation", "stop_distance_pct", "last_updated"}
        scope = next(s for s in body["scopes"] if s["scope"] == "all")
        assert scope["breakdown"] == ["a", "b"] and "breakdown_json" not in scope


@pytest.mark.db
class TestRunScan:
    def test_skips_scopes_with_no_holdings(self):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", side_effect=RuntimeError("no holdings")), \
             patch("accounts.accounts_engine.list_scope_accounts_with_values", return_value=([], 0.0)):
            result = run_scan()
        assert result["scopes_computed"] == 0
        assert result["scopes_skipped"] == 1
        assert result["tickers_scored"] == 0


@pytest.mark.db
class TestGetCriticalScopes:
    def test_returns_every_persisted_scope_row(self):
        persist_heat_index({
            "scope": "all", "scope_label": "All Accounts", "phi_score": 80.0, "tier": "RED",
            "var_pct_of_equity": 3.0, "var_tier": "YELLOW", "max_correlation": 0.9,
            "correlation_tier": "RED", "drawdown_pct": 2.0, "drawdown_tier": "GREEN",
            "breakdown_json": "[]",
        })
        rows = get_critical_scopes()
        matching = [r for r in rows if r["scope"] == "all"]
        assert len(matching) == 1
        assert matching[0]["tier"] == "RED"
        assert matching[0]["correlation_tier"] == "RED"
        assert matching[0]["phi_score"] == 80.0
        assert matching[0]["max_correlation"] == 0.9


class TestFireRiskOrchestratorCriticalAlerts:
    def _config(self, enabled=True):
        return {"NOTIFICATIONS": {"RISK_ORCHESTRATOR_ALERTS": {"ENABLED": enabled}}}

    def test_noop_when_disabled(self):
        with patch("scheduling.scheduler_jobs.load_config", return_value=self._config(enabled=False)), \
             patch("scheduling.scheduler_jobs.IntradayOrchestrator") as mock_orch_cls:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts(
                [{"scope": "all", "scope_label": "All Accounts", "phi_score": 90.0, "tier": "RED",
                  "max_correlation": 0.9, "correlation_tier": "RED"}]
            )
        mock_orch_cls.assert_not_called()

    def test_fires_phi_and_correlation_alerts_when_both_red(self):
        mock_orch = MagicMock()
        mock_orch._evaluate_alert_gate.return_value = False  # fire
        with patch("scheduling.scheduler_jobs.load_config", return_value=self._config()), \
             patch("scheduling.scheduler_jobs.IntradayOrchestrator", return_value=mock_orch), \
             patch("scheduling.scheduler_jobs.get_connection"), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as mock_notify:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts(
                [{"scope": "all", "scope_label": "All Accounts", "phi_score": 90.0, "tier": "RED",
                  "max_correlation": 0.9, "correlation_tier": "RED"}]
            )
        fired_sources = {c.args[0] for c in mock_notify.call_args_list}
        assert fired_sources == {"risk_orchestrator_phi_critical", "risk_orchestrator_correlation_spike"}
        assert mock_orch.record_alert_fired.call_count == 2

    def test_skips_scope_whose_tiers_are_not_red(self):
        mock_orch = MagicMock()
        with patch("scheduling.scheduler_jobs.load_config", return_value=self._config()), \
             patch("scheduling.scheduler_jobs.IntradayOrchestrator", return_value=mock_orch), \
             patch("scheduling.scheduler_jobs.get_connection"), \
             patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts(
                [{"scope": "all", "scope_label": "All Accounts", "phi_score": 20.0, "tier": "GREEN",
                  "max_correlation": 0.3, "correlation_tier": "GREEN"}]
            )
        mock_notify.assert_not_called()

    def test_gated_alert_gate_suppresses_notify(self):
        mock_orch = MagicMock()
        mock_orch._evaluate_alert_gate.return_value = True  # suppress
        with patch("scheduling.scheduler_jobs.load_config", return_value=self._config()), \
             patch("scheduling.scheduler_jobs.IntradayOrchestrator", return_value=mock_orch), \
             patch("scheduling.scheduler_jobs.get_connection"), \
             patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts(
                [{"scope": "all", "scope_label": "All Accounts", "phi_score": 90.0, "tier": "RED",
                  "max_correlation": 0.9, "correlation_tier": "RED"}]
            )
        mock_notify.assert_not_called()
        mock_orch.record_alert_fired.assert_not_called()


class TestRunRiskOrchestratorJobRunner:
    def test_calls_engine_run_scan_and_notifies_success(self):
        with patch("risk.risk_orchestrator_engine.run_scan",
                   return_value={"scopes_computed": 2, "scopes_skipped": 0, "scopes_unavailable": 0, "tickers_scored": 5}) as mock_scan, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify, \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_job()

        mock_scan.assert_called_once_with()
        success_calls = [c for c in mock_notify.call_args_list if c.args[0] == "Success"]
        assert len(success_calls) == 1

    def test_reports_scopes_without_a_score_apart_from_scored_ones(self):
        with patch("risk.risk_orchestrator_engine.run_scan", return_value={
                 "scopes_computed": 3, "scopes_skipped": 0, "scopes_unavailable": 1, "tickers_scored": 5}), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify, \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_job()

        text = next(c.args[1] for c in mock_notify.call_args_list if c.args[0] == "Success")
        assert "2 scope(s) scored" in text and "1 scope(s) have no score" in text

    def test_logs_error_on_failure(self):
        with patch("risk.risk_orchestrator_engine.run_scan", side_effect=Exception("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify, \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_job()

        error_calls = [c for c in mock_notify.call_args_list if c.args[0] == "Error"]
        assert len(error_calls) == 1


@pytest.mark.db
class TestTickersWithRisingStop:
    def test_returns_empty_with_fewer_than_two_dates(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.execute("INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES ('AAA', '2026-07-20', 100.0)")
            conn.commit()
            assert _tickers_with_rising_stop(conn, ["AAA"]) == []
        finally:
            conn.close()

    def test_flags_only_tickers_whose_stop_rose(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.executemany(
                "INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)",
                [
                    ("AAA", "2026-07-20", 100.0), ("AAA", "2026-07-21", 105.0),
                    ("BBB", "2026-07-20", 50.0), ("BBB", "2026-07-21", 48.0),
                    ("CCC", "2026-07-20", 10.0), ("CCC", "2026-07-21", 10.0),
                ],
            )
            conn.commit()
            result = _tickers_with_rising_stop(conn, ["AAA", "BBB", "CCC"])
        finally:
            conn.close()
        assert result == [{"ticker": "AAA", "old_stop": 100.0, "new_stop": 105.0}]

    def test_ignores_tickers_outside_the_given_list(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.executemany(
                "INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)",
                [
                    ("AAA", "2026-07-20", 100.0), ("AAA", "2026-07-21", 105.0),
                    ("UNI", "2026-07-20", 10.0), ("UNI", "2026-07-21", 11.0),
                ],
            )
            conn.commit()
            assert [r["ticker"] for r in _tickers_with_rising_stop(conn, ["AAA"])] == ["AAA"]
            assert _tickers_with_rising_stop(conn, []) == []
        finally:
            conn.close()


@pytest.mark.db
class TestBuildDailyDigest:
    def test_returns_none_message_with_no_phi_data(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.commit()
        finally:
            conn.close()
        digest = build_daily_digest()
        assert digest["message"] is None
        assert digest["scope_count"] == 0

    def test_composes_message_with_phi_rows_and_rising_stops(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.execute("DELETE FROM atr_stop_history")
            conn.execute(
                """
                INSERT INTO portfolio_heat_index
                    (scope, scope_label, phi_score, tier, var_pct_of_equity, last_updated)
                VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, '2026-07-21 19:15:00')
                """
            )
            conn.executemany(
                "INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)",
                [("AAA", "2026-07-20", 100.0), ("AAA", "2026-07-21", 105.0)],
            )
            conn.commit()
        finally:
            conn.close()

        with patch("risk.risk_orchestrator_engine.get_portfolio_watchlist_tickers", return_value=["AAA"]):
            digest = build_daily_digest()
        assert digest["scope_count"] == 1
        assert digest["rising_stop_count"] == 1
        assert "All Accounts: 42.0 (YELLOW)" in digest["message"]
        assert "AAA: 100.0 → 105.0" in digest["message"]

    def test_message_lists_only_held_and_watched_stops_and_talk_copy_is_short(self):
        tickers = [f"T{i:03d}" for i in range(40)]
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.execute("DELETE FROM atr_stop_history")
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, last_updated) "
                "VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, '2026-07-21 19:15:00')"
            )
            rows = []
            for i, t in enumerate(tickers + ["UNIVERSE_ONLY"]):
                rows += [(t, "2026-07-20", 100.0), (t, "2026-07-21", 100.0 + i + 1)]
            conn.executemany("INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

        with patch("risk.risk_orchestrator_engine.get_portfolio_watchlist_tickers", return_value=tickers):
            digest = build_daily_digest()

        assert digest["rising_stop_count"] == 40
        assert "UNIVERSE_ONLY" not in digest["message"]
        assert digest["message"].count("→") == 40
        talk = digest["talk_message"]
        assert "All Accounts: 42.0 (YELLOW)" in talk
        assert f"**ATR Stops Moved Up**: 40 (largest {RISK_DIGEST_TALK_TOP_MOVERS} by % rise)" in talk
        assert talk.count("→") == RISK_DIGEST_TALK_TOP_MOVERS
        assert "T039: 100.0 → 140.0 (+40.0%)" in talk
        assert "T000" not in talk

    def test_talk_copy_matches_message_when_no_stop_moved_up(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.execute("DELETE FROM atr_stop_history")
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, last_updated) "
                "VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, '2026-07-21 19:15:00')"
            )
            conn.commit()
        finally:
            conn.close()
        with patch("risk.risk_orchestrator_engine.get_portfolio_watchlist_tickers", return_value=["AAA"]):
            digest = build_daily_digest()
        assert digest["talk_message"] == digest["message"]


    def test_scope_without_a_score_reads_unavailable(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM portfolio_heat_index")
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, last_updated) "
                "VALUES ('all', 'All Accounts', NULL, NULL, 2.1, '2026-07-21 19:15:00')"
            )
            conn.commit()
        finally:
            conn.close()
        message = build_daily_digest()["message"]
        assert "All Accounts: unavailable (an input is missing), VaR 2.1% of equity" in message
        assert "None" not in message


class TestRunRiskOrchestratorDigestJobRunner:
    def test_dispatches_notification_when_message_present(self):
        with patch("risk.risk_orchestrator_engine.build_daily_digest",
                   return_value={"message": "brief", "talk_message": "short", "scope_count": 1, "rising_stop_count": 0}), \
             patch("scheduling.scheduler_jobs.notify") as mock_notify, \
             patch("scheduling.scheduler_jobs.log_sched_notification"), \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_digest_job()

        mock_notify.assert_called_once_with("risk_orchestrator_digest", "Info", "brief", nextcloud_text="short")

    def test_skips_notification_when_no_data(self):
        with patch("risk.risk_orchestrator_engine.build_daily_digest",
                   return_value={"message": None, "talk_message": None, "scope_count": 0, "rising_stop_count": 0}), \
             patch("scheduling.scheduler_jobs.notify") as mock_notify, \
             patch("scheduling.scheduler_jobs.log_sched_notification"), \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_digest_job()

        mock_notify.assert_not_called()

    def test_logs_error_on_failure(self):
        with patch("risk.risk_orchestrator_engine.build_daily_digest", side_effect=Exception("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_log, \
             patch("scheduling.scheduler_jobs._mark_job_started"), \
             patch("scheduling.scheduler_jobs._mark_job_done"), \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_risk_orchestrator_digest_job()

        error_calls = [c for c in mock_log.call_args_list if c.args[0] == "Error"]
        assert len(error_calls) == 1


_RISK_METRICS = {"var_95_1d": 100.0, "max_pairwise_correlation": 0.3, "max_drawdown": -0.02}


class TestComputePortfolioHeat:
    def _heat(self, **overrides):
        report = {"risk_metrics": {**_RISK_METRICS, **overrides}, "portfolio_total_value": 10000.0, "holdings": []}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report):
            return compute_portfolio_heat("all", "All Accounts", _ro_config())

    def test_all_inputs_present_scores_and_tiers_every_input(self):
        result = self._heat()
        assert result["tier"] == TIER_GREEN and result["phi_score"] is not None
        assert result["var_tier"] == result["correlation_tier"] == result["drawdown_tier"] == TIER_GREEN
        assert not any("unavailable" in line for line in json.loads(result["breakdown_json"]))

    @pytest.mark.parametrize("overrides, missing, absent_tier", [
        ({"var_95_1d": None}, "VaR", "var_tier"),
        ({"max_pairwise_correlation": None}, "correlation", "correlation_tier"),
        ({"max_drawdown": None}, "drawdown", "drawdown_tier"),
    ])
    def test_missing_input_withholds_score_and_tier_instead_of_reading_green(self, overrides, missing, absent_tier):
        result = self._heat(**overrides)
        assert result["phi_score"] is None and result["tier"] is None
        assert result[absent_tier] is None
        breakdown = json.loads(result["breakdown_json"])
        assert breakdown[0] == f"Score unavailable: {missing} could not be computed"
        assert any("not available" in line for line in breakdown)

    def test_every_input_missing_names_all_three(self):
        result = self._heat(var_95_1d=None, max_pairwise_correlation=None, max_drawdown=None)
        assert json.loads(result["breakdown_json"])[0] == "Score unavailable: VaR, correlation, drawdown could not be computed"

    def test_a_red_input_with_another_missing_still_has_no_tier(self):
        result = self._heat(max_pairwise_correlation=0.95, max_drawdown=None)
        assert result["correlation_tier"] == TIER_RED
        assert result["tier"] is None


@pytest.mark.db
class TestComputeTickerRiskContributions:
    def _contributions(self, holdings, stock_signals):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM stock_signals WHERE ticker IN ('ZRO1', 'ZRO2')")
            for ticker, price, stop in stock_signals:
                conn.execute(
                    "INSERT INTO stock_signals (ticker, current_price, atr_stop_loss) VALUES (?, ?, ?)", (ticker, price, stop)
                )
            conn.commit()
        finally:
            conn.close()
        try:
            return {r["ticker"]: r for r in compute_ticker_risk_contributions({"holdings": holdings}, _ro_config())}
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM stock_signals WHERE ticker IN ('ZRO1', 'ZRO2')")
                conn.commit()
            finally:
                conn.close()

    def test_ticker_without_an_atr_stop_has_no_score_while_a_complete_one_does(self):
        holdings = [
            {"symbol": "ZRO1", "marginal_risk_contribution": 1.0, "max_pairwise_correlation": 0.3},
            {"symbol": "ZRO2", "marginal_risk_contribution": 1.0, "max_pairwise_correlation": 0.3},
        ]
        rows = self._contributions(holdings, [("ZRO1", 100.0, 90.0), ("ZRO2", 100.0, None)])
        assert rows["ZRO1"]["risk_score"] is not None and rows["ZRO1"]["risk_tier"] is not None
        assert rows["ZRO2"]["stop_distance_pct"] is None
        assert rows["ZRO2"]["risk_score"] is None and rows["ZRO2"]["risk_tier"] is None

    def test_ticker_without_a_correlation_has_no_score(self):
        holdings = [{"symbol": "ZRO1", "marginal_risk_contribution": 1.0, "max_pairwise_correlation": None}]
        assert self._contributions(holdings, [("ZRO1", 100.0, 90.0)])["ZRO1"]["risk_tier"] is None


@pytest.mark.db
class TestUnavailableScoresRoundTrip:
    def test_null_score_and_tier_persist_and_sort_after_scored_rows(self):
        persist_ticker_contributions([
            {"ticker": "ZRN1", "risk_score": None, "risk_tier": None, "marginal_var_contribution_pct": None,
             "max_pairwise_correlation": None, "stop_distance_pct": None},
            {"ticker": "ZRN2", "risk_score": 5.0, "risk_tier": "GREEN", "marginal_var_contribution_pct": 1.0,
             "max_pairwise_correlation": 0.1, "stop_distance_pct": 9.0},
        ])
        assert [r["ticker"] for r in get_ticker_risk_contributions()][:2] == ["ZRN2", "ZRN1"]
        persist_ticker_contributions([])

    def test_scan_stores_the_unavailable_scope_and_counts_it(self):
        report = {"risk_metrics": {**_RISK_METRICS, "max_pairwise_correlation": None}, "portfolio_total_value": 10000.0,
                  "holdings": []}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report), \
             patch("accounts.accounts_engine.list_scope_accounts_with_values", return_value=([], 0.0)):
            result = run_scan()
        assert result["scopes_computed"] == 1 and result["scopes_unavailable"] == 1
        row = next(r for r in get_critical_scopes() if r["scope"] == "all")
        assert row["phi_score"] is None and row["tier"] is None and row["correlation_tier"] is None

    def test_an_unavailable_scope_raises_no_critical_alert(self):
        scope = {"scope": "all", "scope_label": "All Accounts", "phi_score": None, "tier": None,
                 "max_correlation": None, "correlation_tier": None}
        with patch("scheduling.scheduler_jobs.load_config", return_value={"NOTIFICATIONS": {"RISK_ORCHESTRATOR_ALERTS": {"ENABLED": True}}}), \
             patch("scheduling.scheduler_jobs.notify") as mock_notify:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts([scope])
        mock_notify.assert_not_called()

    def test_migration_makes_the_score_nullable_and_clears_scores_computed_from_a_missing_input(self):
        from db.schema import migrate_db
        conn = get_connection()
        try:
            conn.execute("DROP TABLE portfolio_heat_index")
            conn.execute("DROP TABLE ticker_risk_contribution")
            conn.execute(
                "CREATE TABLE portfolio_heat_index (scope TEXT PRIMARY KEY, scope_label TEXT NOT NULL, phi_score REAL NOT NULL, "
                "tier TEXT NOT NULL, var_pct_of_equity REAL, var_tier TEXT, max_correlation REAL, correlation_tier TEXT, "
                "drawdown_pct REAL, drawdown_tier TEXT, breakdown_json TEXT, last_updated TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE ticker_risk_contribution (ticker TEXT PRIMARY KEY, risk_score REAL NOT NULL, risk_tier TEXT NOT NULL, "
                "marginal_var_contribution_pct REAL, max_pairwise_correlation REAL, stop_distance_pct REAL, last_updated TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO portfolio_heat_index VALUES ('all', 'All Accounts', 12.0, 'GREEN', 1.0, 'GREEN', NULL, 'GREEN', "
                "2.0, 'GREEN', '[]', '2026-10-16 19:15:00')"
            )
            conn.execute(
                "INSERT INTO portfolio_heat_index VALUES ('acct:1', 'Complete', 30.0, 'GREEN', 1.0, 'GREEN', 0.2, 'GREEN', "
                "2.0, 'GREEN', '[]', '2026-10-16 19:15:00')"
            )
            conn.execute("INSERT INTO ticker_risk_contribution VALUES ('ZRM1', 8.0, 'GREEN', 1.0, 0.2, NULL, '2026-10-16 19:15:00')")
            conn.commit()
            migrate_db(conn, conn.cursor())
            notnull = {t: {c["name"]: c["notnull"] for c in conn.execute(f"PRAGMA table_info({t})")}
                       for t in ("portfolio_heat_index", "ticker_risk_contribution")}
            heat = {r["scope"]: r for r in conn.execute("SELECT * FROM portfolio_heat_index")}
            ticker = conn.execute("SELECT * FROM ticker_risk_contribution WHERE ticker = 'ZRM1'").fetchone()
        finally:
            conn.close()
            persist_ticker_contributions([])
        assert not notnull["portfolio_heat_index"]["phi_score"] and not notnull["portfolio_heat_index"]["tier"]
        assert not notnull["ticker_risk_contribution"]["risk_score"] and not notnull["ticker_risk_contribution"]["risk_tier"]
        assert heat["all"]["phi_score"] is None and heat["all"]["tier"] is None
        assert heat["all"]["correlation_tier"] is None and heat["all"]["var_tier"] == "GREEN"
        assert (heat["acct:1"]["phi_score"], heat["acct:1"]["tier"]) == (30.0, "GREEN")
        assert ticker["risk_score"] is None and ticker["risk_tier"] is None

    def test_portfolio_page_shows_an_unavailable_heat_index_not_a_green_score(self, client):
        persist_heat_index({
            "scope": "all", "scope_label": "All Accounts", "phi_score": None, "tier": None, "var_pct_of_equity": 1.0,
            "var_tier": TIER_GREEN, "max_correlation": None, "correlation_tier": None, "drawdown_pct": 2.0,
            "drawdown_tier": TIER_GREEN, "breakdown_json": json.dumps(["Score unavailable: correlation could not be computed"]),
        })
        try:
            html = client.get("/portfolio").text
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM portfolio_heat_index WHERE scope = 'all'")
                conn.commit()
            finally:
                conn.close()
        assert "Score unavailable: correlation could not be computed" in html
        assert "risk-summary-unavailable" in html and "None/100" not in html


class TestEvaluatePretradeCheck:
    """Pillar A pre-trade gatekeeper: verdict/breach/suggestion logic, isolated from the
    (separately-tested) VaR/correlation simulation in xray_engine."""

    def test_approve_when_all_metrics_green(self):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.01}}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding",
                   return_value={
                       "var_95_1d": 100.0, "var_pct_of_equity": 0.5, "portfolio_vol": 0.1,
                       "avg_pairwise_correlation": 0.1, "max_pairwise_correlation": 0.1,
                       "portfolio_total_value": 20000.0, "hypothetical_weight": 0.05,
                       "data_warnings": [],
                   }):
            result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())

        assert result["verdict"] == "approve"
        assert result["breached_constraint"] is None
        assert result["suggested_reduced_value"] is None
        assert result["tier"] == TIER_GREEN
        assert result["unavailable_inputs"] == []

    @pytest.mark.parametrize("drawdown, var_pct, corr, missing", [
        (-0.01, None, 0.1, ["VaR"]),
        (-0.01, 0.5, None, ["correlation"]),
        (None, 0.5, 0.1, ["drawdown"]),
        (None, None, None, ["VaR", "correlation", "drawdown"]),
    ])
    def test_missing_input_gives_no_verdict_instead_of_approve(self, drawdown, var_pct, corr, missing):
        risk_metrics = {"max_drawdown": drawdown} if drawdown is not None else {}
        sim = {
            "var_95_1d": None, "var_pct_of_equity": var_pct, "portfolio_vol": None,
            "avg_pairwise_correlation": corr, "max_pairwise_correlation": corr,
            "portfolio_total_value": 20000.0, "hypothetical_weight": 0.05,
            "data_warnings": ["No usable return history for AAPL (need at least 10 daily observations)."],
        }
        healthy_before = {**sim, "var_pct_of_equity": 0.5, "max_pairwise_correlation": 0.1}

        def _by_size(scope, ticker, value, read_only=False):
            return healthy_before if value == 0.0 else sim

        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value={"risk_metrics": risk_metrics}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding", side_effect=_by_size) as simulate:
            result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())

        assert result["unavailable_inputs"] == missing
        for key in ("verdict", "tier", "phi_score", "breached_constraint", "suggested_reduced_value"):
            assert result[key] is None
        assert (result["var_tier"] is None) == (var_pct is None)
        assert (result["correlation_tier"] is None) == (corr is None)
        assert (result["drawdown_tier"] is None) == (drawdown is None)
        assert result["data_warnings"]
        assert simulate.call_count == 2

    def test_reject_with_var_breach_and_convergent_suggestion(self):
        def _sim(scope, ticker, value, read_only=False):
            var_pct = value / 200.0
            corr = min(0.9, value / 10000.0)
            return {
                "var_95_1d": var_pct * 100, "var_pct_of_equity": var_pct, "portfolio_vol": 0.2,
                "avg_pairwise_correlation": corr, "max_pairwise_correlation": corr,
                "portfolio_total_value": 20000.0 + value,
                "hypothetical_weight": value / (20000.0 + value),
                "data_warnings": [],
            }

        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding", side_effect=_sim):
            result = evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config())

        assert result["verdict"] == "reject"
        assert result["tier"] == TIER_RED
        assert result["breached_constraint"] == "VaR"
        assert result["suggested_reduced_value"] is not None
        assert 0 < result["suggested_reduced_value"] < 5000.0

        thresholds = _ro_config()["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"]
        weights = _ro_config()["SCHEDULING"]["RISK_ORCHESTRATOR"]["WEIGHTS"]
        sim = _sim("all", "AAPL", result["suggested_reduced_value"])
        var_sub = _sub_score(sim["var_pct_of_equity"], thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
        corr_sub = _sub_score(sim["max_pairwise_correlation"], thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
        dd_sub = _sub_score(20.0, thresholds["DRAWDOWN_PCT_YELLOW"], thresholds["DRAWDOWN_PCT_RED"])
        phi = weights["VAR"] * var_sub + weights["CORRELATION"] * corr_sub + weights["DRAWDOWN"] * dd_sub
        assert _tier_for(phi, thresholds["PHI_YELLOW"], thresholds["PHI_RED"]) != TIER_RED

    def test_no_suggestion_when_risk_is_not_size_dependent(self):
        # simulate() ignores `value` entirely — reducing the size can never help, so the
        # binary search must correctly report "no smaller size fixes this" rather than
        # fabricating a number.
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding",
                   return_value={
                       "var_95_1d": 900.0, "var_pct_of_equity": 4.5, "portfolio_vol": 0.3,
                       "avg_pairwise_correlation": 0.8, "max_pairwise_correlation": 0.8,
                       "portfolio_total_value": 25000.0, "hypothetical_weight": 0.2,
                       "data_warnings": [],
                   }):
            result = evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config())

        assert result["verdict"] == "reject"
        assert result["suggested_reduced_value"] is None

    def test_suggestion_uses_the_rounded_score_the_verdict_uses(self):
        # 1.5999% VaR scores 39.9975 unrounded (GREEN) but 40.0 rounded (YELLOW): the verdict would
        # still warn at that size, so it must not be offered as a size that resolves the warning.
        def _sim(scope, ticker, value, read_only=False):
            var_pct = 1.7 if value > 500.0 else 1.5999
            return {
                "var_95_1d": var_pct, "var_pct_of_equity": var_pct, "portfolio_vol": 0.1,
                "avg_pairwise_correlation": 0.0, "max_pairwise_correlation": 0.0,
                "portfolio_total_value": 20000.0 + value, "hypothetical_weight": 0.05, "data_warnings": [],
            }

        config = _ro_config()
        config["SCHEDULING"]["RISK_ORCHESTRATOR"]["WEIGHTS"] = {"VAR": 1.0, "CORRELATION": 0.0, "DRAWDOWN": 0.0}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": 0.0}}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding", side_effect=_sim):
            result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=config)

        assert result["verdict"] == "warn"
        assert result["suggested_reduced_value"] is None

    def test_read_only_reaches_every_simulation(self):
        seen = []

        def _sim(scope, ticker, value, read_only=False):
            seen.append(read_only)
            return {
                "var_95_1d": 900.0, "var_pct_of_equity": 4.5, "portfolio_vol": 0.3,
                "avg_pairwise_correlation": 0.8, "max_pairwise_correlation": 0.8,
                "portfolio_total_value": 25000.0, "hypothetical_weight": 0.2, "data_warnings": [],
            }

        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding", side_effect=_sim):
            evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config(), read_only=True)
            assert len(seen) > 1 and all(seen)
            seen.clear()
            evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config())
            assert len(seen) > 1 and not any(seen)

    def test_propagates_runtime_error_for_empty_scope(self):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", side_effect=RuntimeError("no holdings")):
            with pytest.raises(RuntimeError):
                evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())


def _baseline_report(drawdown=-0.2, var_pct=None, corr=None, total=10000.0):
    metrics = {"max_drawdown": drawdown}
    if var_pct is not None:
        metrics["var_95_1d"] = var_pct / 100 * total
    if corr is not None:
        metrics["max_pairwise_correlation"] = corr
    return {"risk_metrics": metrics, "portfolio_total_value": total}


def _sim(var_pct, corr):
    return {
        "var_95_1d": None if var_pct is None else var_pct * 100, "var_pct_of_equity": var_pct, "portfolio_vol": 0.2,
        "avg_pairwise_correlation": corr, "max_pairwise_correlation": corr,
        "portfolio_total_value": 11000.0, "hypothetical_weight": 0.09, "data_warnings": [],
    }


def _pretrade(before, after, drawdown=-0.2, baseline=None):
    """before/after are (VaR %, max correlation); the zero-size simulation answers for before."""
    calls = []

    def _by_size(scope, ticker, value, read_only=False):
        calls.append(value)
        return _sim(*before) if value == 0.0 else _sim(*after)

    with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=baseline or _baseline_report(drawdown)), \
         patch("risk.risk_orchestrator_engine.simulate_scope_with_hypothetical_holding", side_effect=_by_size):
        result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())
    result["_sim_values"] = calls
    return result


class TestPretradeCheckAlreadyRed:
    """A buy into an already-Red scope is warn when it lowers the Heat Index, reject otherwise."""

    def test_before_figures_come_from_the_zero_size_simulation(self):
        xray_only_red = _baseline_report(-0.2, var_pct=10.0, corr=0.9)
        result = _pretrade((0.5, 0.1), (0.6, 0.1), baseline=xray_only_red)
        assert 0.0 in result["_sim_values"] and 1000.0 in result["_sim_values"]
        assert result["tier_before"] == TIER_GREEN and result["phi_score_before"] == 38.0

    def test_red_before_and_lower_red_after_warns_and_lists_every_red_input(self):
        result = _pretrade((10.0, 0.8), (2.4, 0.8))
        assert (result["tier_before"], result["phi_score_before"]) == (TIER_RED, 100.0)
        assert result["tier"] == TIER_RED and result["phi_score"] < result["phi_score_before"]
        assert result["verdict"] == "warn"
        assert result["red_constraints"] == ["Correlation", "Drawdown"]
        assert result["breached_constraint"] == "Correlation"

    def test_every_red_input_is_listed(self):
        result = _pretrade((10.0, 0.9), (3.0, 0.8))
        assert result["verdict"] == "warn"
        assert result["red_constraints"] == ["VaR", "Correlation", "Drawdown"]

    def test_red_before_and_equal_score_after_rejects(self):
        result = _pretrade((5.0, 0.8), (5.0, 0.8))
        assert result["phi_score"] == result["phi_score_before"] == 100.0
        assert result["verdict"] == "reject"

    def test_red_before_and_higher_score_after_rejects(self):
        result = _pretrade((3.0, 0.8), (5.0, 0.8))
        assert result["tier_before"] == TIER_RED and result["phi_score"] > result["phi_score_before"]
        assert result["verdict"] == "reject"

    def test_yellow_before_and_red_after_rejects(self):
        result = _pretrade((3.0, 0.6), (5.0, 0.8), drawdown=-0.07)
        assert result["tier_before"] == TIER_YELLOW and result["phi_score_before"] < 75
        assert result["tier"] == TIER_RED and result["verdict"] == "reject"
        assert "VaR" in result["red_constraints"]

    def test_yellow_after_still_warns(self):
        result = _pretrade((3.0, 0.6), (2.5, 0.6), drawdown=-0.07)
        assert result["tier"] == TIER_YELLOW and result["verdict"] == "warn"
        assert result["red_constraints"] == []

    def test_green_after_still_approves(self):
        result = _pretrade((0.5, 0.1), (0.5, 0.1), drawdown=-0.01)
        assert result["verdict"] == "approve" and result["tier_before"] == TIER_GREEN
        assert result["red_constraints"] == [] and result["phi_score_before"] is not None

    @pytest.mark.parametrize("before", [(None, 0.8), (10.0, None)])
    def test_missing_before_input_leaves_before_null_and_red_after_rejects(self, before):
        result = _pretrade(before, (2.4, 0.8))
        assert result["phi_score_before"] is None and result["tier_before"] is None
        assert result["tier"] == TIER_RED and result["verdict"] == "reject"

    def test_missing_drawdown_leaves_before_null_and_gives_no_verdict(self):
        result = _pretrade((10.0, 0.8), (2.4, 0.8), baseline=_baseline_report(None))
        assert result["phi_score_before"] is None and result["tier_before"] is None
        assert result["verdict"] is None


class TestHeatInputs:
    def test_derives_var_pct_correlation_and_absolute_drawdown_pct(self):
        report = {"risk_metrics": {"var_95_1d": 250.0, "max_pairwise_correlation": 0.4, "max_drawdown": -0.0734}, "portfolio_total_value": 10000.0}
        assert _heat_inputs(report) == (2.5, 0.4, 7.34)

    def test_missing_values_are_none(self):
        assert _heat_inputs({"risk_metrics": {}, "portfolio_total_value": 0}) == (None, None, None)
        assert _heat_inputs({}) == (None, None, None)

    def test_compute_portfolio_heat_output_for_a_fixture_report(self):
        report = {"risk_metrics": {"var_95_1d": 300.0, "max_pairwise_correlation": 0.6, "max_drawdown": -0.07}, "portfolio_total_value": 10000.0, "holdings": []}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report):
            result = compute_portfolio_heat("all", "All Accounts", _ro_config())
        assert (result["var_pct_of_equity"], result["max_correlation"], result["drawdown_pct"]) == (3.0, 0.6, 7.0)
        assert (result["var_tier"], result["correlation_tier"], result["drawdown_tier"]) == (TIER_RED, TIER_YELLOW, TIER_YELLOW)
        assert result["phi_score"] == 72.0 and result["tier"] == TIER_YELLOW
