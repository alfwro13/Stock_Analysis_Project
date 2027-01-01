"""
Covers:
  • _sub_score() / _tier_for() — normalization and tier-bucketing boundary conditions
  • persist_heat_index() / persist_ticker_contributions() — DB round-trip
  • run_scan() — wires compute + persist together
  • scheduling.scheduler_jobs.run_risk_orchestrator_job() — runner-level wiring
"""

from datetime import datetime, timedelta, timezone
import contextlib
import json
from unittest.mock import MagicMock, patch

import pandas as pd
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
    _suggest_reduced_value,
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
                "WEIGHTED_CORR_YELLOW": 0.5, "WEIGHTED_CORR_RED": 0.75,
                "PORTFOLIO_DRAWDOWN_PCT_YELLOW": 5.0, "PORTFOLIO_DRAWDOWN_PCT_RED": 10.0,
            },
            "WEIGHTS": {"VAR": 0.4, "CORRELATION": 0.3, "DRAWDOWN": 0.3},
        }},
    }


def _heat_row(**overrides):
    """A compute_portfolio_heat() result as persist_heat_index() takes it."""
    row = {
        "scope": "all", "scope_label": "All Accounts", "phi_score": 42.5, "tier": "YELLOW", "raw_tier": "YELLOW",
        "var_pct_of_equity": 1.0, "var_tier": "GREEN", "weighted_correlation": 0.6, "max_correlation": 0.7,
        "correlation_tier": "YELLOW", "drawdown_pct": 3.0, "drawdown_tier": "GREEN", "fund_contents_unknown": None,
        "breakdown_json": "[]",
    }
    return {**row, **overrides}


def _alert_row(**overrides):
    row = {
        "scope": "all", "scope_label": "All Accounts", "phi_score": 90.0, "raw_tier": "RED", "var_pct_of_equity": 3.5,
        "weighted_correlation": 0.9, "correlation_tier": "RED", "fund_contents_unknown": None,
    }
    return {**row, **overrides}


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

    def test_a_negative_value_scores_zero(self):
        assert _sub_score(-3.0, 2.0, 4.0) == 0.0
        assert _sub_score(-30.0, 2.0, 4.0) == 0.0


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
        persist_heat_index(_heat_row())
        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM portfolio_heat_index WHERE scope = 'all'").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["phi_score"] == 42.5
        assert row["tier"] == "YELLOW"
        assert (row["weighted_correlation"], row["raw_tier"], row["method_version"]) == (0.6, "YELLOW", 2)

        persist_heat_index(_heat_row(phi_score=80.0, tier="RED", raw_tier="RED"))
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
        persist_heat_index(_heat_row(breakdown_json='["a", "b"]'))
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
        persist_heat_index(_heat_row(phi_score=80.0, tier="RED", raw_tier="RED", weighted_correlation=0.9, correlation_tier="RED"))
        rows = get_critical_scopes()
        matching = [r for r in rows if r["scope"] == "all"]
        assert len(matching) == 1
        assert matching[0]["raw_tier"] == "RED"
        assert matching[0]["correlation_tier"] == "RED"
        assert matching[0]["phi_score"] == 80.0
        assert matching[0]["weighted_correlation"] == 0.9


class TestFireRiskOrchestratorCriticalAlerts:
    def _config(self, enabled=True):
        return {"NOTIFICATIONS": {"RISK_ORCHESTRATOR_ALERTS": {"ENABLED": enabled}}}

    def test_noop_when_disabled(self):
        with patch("scheduling.scheduler_jobs.load_config", return_value=self._config(enabled=False)), \
             patch("scheduling.scheduler_jobs.IntradayOrchestrator") as mock_orch_cls:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts(
                [_alert_row()]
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
                [_alert_row()]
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
                [_alert_row(phi_score=20.0, raw_tier="GREEN", weighted_correlation=0.3, correlation_tier="GREEN")]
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
                [_alert_row()]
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


_TODAY = datetime.now(timezone.utc).date().isoformat()
_YESTERDAY = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


@pytest.mark.db
class TestTickersWithRisingStop:
    def test_returns_empty_with_fewer_than_two_dates(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.execute("INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES ('AAA', ?, 100.0)", (_TODAY,))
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
                    ("AAA", _YESTERDAY, 100.0), ("AAA", _TODAY, 105.0),
                    ("BBB", _YESTERDAY, 50.0), ("BBB", _TODAY, 48.0),
                    ("CCC", _YESTERDAY, 10.0), ("CCC", _TODAY, 10.0),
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
                    ("AAA", _YESTERDAY, 100.0), ("AAA", _TODAY, 105.0),
                    ("UNI", _YESTERDAY, 10.0), ("UNI", _TODAY, 11.0),
                ],
            )
            conn.commit()
            assert [r["ticker"] for r in _tickers_with_rising_stop(conn, ["AAA"])] == ["AAA"]
            assert _tickers_with_rising_stop(conn, []) == []
        finally:
            conn.close()

    def test_each_ticker_is_compared_with_its_own_last_stop(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.executemany("INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)",
                             [("AAA", _TODAY, 105.0), ("AAA", _YESTERDAY, 100.0), ("GAP", "2026-07-01", 10.0), ("GAP", _TODAY, 12.0), ("OLD", "2026-06-30", 1.0), ("OLD", "2026-07-01", 2.0)])
            conn.commit()
            assert [r["ticker"] for r in _tickers_with_rising_stop(conn, ["AAA", "GAP", "OLD"])] == ["AAA", "GAP"]
        finally:
            conn.close()

    def test_without_a_new_stop_since_yesterday_the_last_rise_is_not_repeated(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM atr_stop_history")
            conn.executemany("INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)", [("AAA", "2026-07-20", 100.0), ("AAA", "2026-07-21", 105.0)])
            conn.commit()
            assert _tickers_with_rising_stop(conn, ["AAA"]) is None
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
                    (scope, scope_label, phi_score, tier, var_pct_of_equity, method_version, last_updated)
                VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, 2, '2026-07-21 19:15:00')
                """
            )
            conn.executemany(
                "INSERT INTO atr_stop_history (ticker, date, atr_stop_loss) VALUES (?, ?, ?)",
                [("AAA", _YESTERDAY, 100.0), ("AAA", _TODAY, 105.0)],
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
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, method_version, last_updated) "
                "VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, 2, '2026-07-21 19:15:00')"
            )
            rows = []
            for i, t in enumerate(tickers + ["UNIVERSE_ONLY"]):
                rows += [(t, _YESTERDAY, 100.0), (t, _TODAY, 100.0 + i + 1)]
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
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, method_version, last_updated) "
                "VALUES ('all', 'All Accounts', 42.0, 'YELLOW', 2.1, 2, '2026-07-21 19:15:00')"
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
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, method_version, last_updated) "
                "VALUES ('all', 'All Accounts', NULL, NULL, 2.1, 2, '2026-07-21 19:15:00')"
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


_RISK_METRICS = {"var_95_1d": 100.0, "weighted_correlation": 0.3, "max_pairwise_correlation": 0.4, "max_drawdown": -0.02}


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
        ({"weighted_correlation": None}, "correlation", "correlation_tier"),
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
        result = self._heat(var_95_1d=None, weighted_correlation=None, max_drawdown=None)
        assert json.loads(result["breakdown_json"])[0] == "Score unavailable: VaR, correlation, drawdown could not be computed"

    def test_a_red_input_with_another_missing_still_has_no_tier(self):
        result = self._heat(weighted_correlation=0.95, max_drawdown=None)
        assert result["correlation_tier"] == TIER_RED
        assert result["tier"] is None


@pytest.mark.db
class TestComputeTickerRiskContributions:
    def _contributions(self, holdings, stock_signals, config=None):
        symbols = [(h["symbol"],) for h in holdings]
        conn = get_connection()
        try:
            conn.executemany("DELETE FROM stock_signals WHERE ticker = ?", symbols)
            for ticker, price, stop in stock_signals:
                conn.execute(
                    "INSERT INTO stock_signals (ticker, current_price, atr_stop_loss) VALUES (?, ?, ?)", (ticker, price, stop)
                )
            conn.commit()
        finally:
            conn.close()
        try:
            return {r["ticker"]: r for r in compute_ticker_risk_contributions({"holdings": holdings}, config or _ro_config())}
        finally:
            conn = get_connection()
            try:
                conn.executemany("DELETE FROM stock_signals WHERE ticker = ?", symbols)
                conn.commit()
            finally:
                conn.close()

    def test_ticker_without_an_atr_stop_has_no_score_while_a_complete_one_does(self):
        holdings = [
            {"symbol": "ZRO1", "risk_share": 0.5, "max_pairwise_correlation": 0.3},
            {"symbol": "ZRO2", "risk_share": 0.5, "max_pairwise_correlation": 0.3},
        ]
        rows = self._contributions(holdings, [("ZRO1", 100.0, 90.0), ("ZRO2", 100.0, None)])
        assert rows["ZRO1"]["risk_score"] is not None and rows["ZRO1"]["risk_tier"] is not None
        assert rows["ZRO2"]["stop_distance_pct"] is None
        assert rows["ZRO2"]["risk_score"] is None and rows["ZRO2"]["risk_tier"] is None

    def test_ticker_without_a_correlation_has_no_score(self):
        holdings = [{"symbol": "ZRO1", "risk_share": 1.0, "max_pairwise_correlation": None}]
        assert self._contributions(holdings, [("ZRO1", 100.0, 90.0)])["ZRO1"]["risk_tier"] is None

    def _by_share(self, shares, config=None):
        """Rows in input order, with correlation and stop parts at zero: risk_score is 0.4 x the share part."""
        holdings = [
            {"symbol": f"ZRO{i}", "risk_share": s, "max_pairwise_correlation": 0.0}
            for i, s in enumerate(shares)
        ]
        rows = self._contributions(holdings, [(h["symbol"], 100.0, 90.0) for h in holdings], config)
        return [rows[h["symbol"]] for h in holdings]

    def _by_stop(self, stops):
        """Rows for a price of 100 against each stop, with share and correlation parts at zero: risk_score is 0.3 x the stop part."""
        holdings = [
            {"symbol": f"ZRO{i}", "risk_share": 0.0, "max_pairwise_correlation": 0.0}
            for i in range(len(stops))
        ]
        holdings.append({"symbol": "ZROX", "risk_share": 1.0, "max_pairwise_correlation": 0.0})
        rows = self._contributions(holdings, [(f"ZRO{i}", 100.0, stop) for i, stop in enumerate(stops)])
        return [rows[f"ZRO{i}"] for i in range(len(stops))]

    @pytest.mark.parametrize("stop, distance, score", [
        (80.0, 20.0, 0.0),
        (90.0, 10.0, 0.0),
        (95.0, 5.0, 15.0),
        (100.0, 0.0, 30.0),
        (105.0, -5.0, 30.0),
    ])
    def test_stop_part_by_distance_above_the_stop(self, stop, distance, score):
        row = self._by_stop([stop])[0]
        assert (row["stop_distance_pct"], row["risk_score"]) == (distance, score)

    def test_score_never_rises_as_the_price_moves_further_above_the_stop(self):
        rows = self._by_stop([100.0 - distance for distance in range(-5, 31)])
        scores = [r["risk_score"] for r in rows]
        assert scores == sorted(scores, reverse=True)
        assert (scores[0], scores[-1]) == (30.0, 0.0)

    def test_an_offsetting_holding_has_a_negative_share_that_scores_zero(self):
        rows = self._by_share([0.5057, 0.5103, -0.0160])
        shares = [r["marginal_var_contribution_pct"] for r in rows]
        assert shares == pytest.approx([50.57, 51.03, -1.60], abs=0.001)
        assert sum(shares) == pytest.approx(100.0, abs=0.01)
        assert rows[2]["risk_score"] == 0.0
        assert rows[0]["risk_score"] == 40.0

    def test_a_holding_without_a_share_has_no_share_or_score(self):
        for row in self._by_share([None, None]):
            assert row["marginal_var_contribution_pct"] is None
            assert row["risk_score"] is None and row["risk_tier"] is None

    def test_a_negative_highest_correlation_scores_zero(self):
        holdings = [
            {"symbol": "ZRO1", "risk_share": 0.0, "max_pairwise_correlation": -0.6},
            {"symbol": "ZRO2", "risk_share": 1.0, "max_pairwise_correlation": -0.6},
        ]
        assert self._contributions(holdings, [("ZRO1", 100.0, 90.0)])["ZRO1"]["risk_score"] == 0.0

    def test_an_equal_share_of_25_holdings_is_below_the_yellow_limit(self):
        for row in self._by_share([0.04] * 25):
            assert row["marginal_var_contribution_pct"] == 4.0
            assert row["risk_score"] == 13.33  # 0.4 x a share part of 33.33

    @pytest.mark.parametrize("share, score", [(6.0, 20.0), (12.0, 40.0)])
    def test_limits_with_25_holdings_are_one_and_a_half_and_three_equal_shares(self, share, score):
        row = self._by_share([share / 100] + [(100.0 - share) / 2400] * 24)[0]
        assert (row["marginal_var_contribution_pct"], row["risk_score"]) == (share, score)

    @pytest.mark.parametrize("share, score", [(15.0, 20.0), (30.0, 40.0)])
    def test_limits_with_two_holdings_are_capped_at_15_and_30(self, share, score):
        row = self._by_share([share / 100, (100.0 - share) / 100])[0]
        assert (row["marginal_var_contribution_pct"], row["risk_score"]) == (share, score)

    def test_holdings_without_a_share_do_not_count_towards_the_equal_share(self):
        rows = self._by_share([0.05] * 20 + [None] * 5)
        assert [r["risk_score"] for r in rows[:20]] == [13.33] * 20  # limits 7.5 / 15 for a 5% share
        assert all(r["marginal_var_contribution_pct"] is None and r["risk_score"] is None for r in rows[20:])

    def test_treasury_bills_do_not_count_towards_the_equal_share(self):
        holdings = [
            {"symbol": f"ZRO{i}", "risk_share": s, "max_pairwise_correlation": 0.0}
            for i, s in enumerate([0.09] + [0.91 / 19] * 19)
        ]
        signals = [(h["symbol"], 100.0, 90.0) for h in holdings]
        bills = [{"symbol": f"TBILL-{i}", "risk_share": 0.0, "max_pairwise_correlation": None} for i in range(1, 6)]
        alone = self._contributions(holdings, signals)
        with_bills = self._contributions(holdings + bills, signals)
        assert alone["ZRO0"]["risk_score"] == 24.0  # limits 7.5 / 15 for 20 holdings with a share
        assert {t: with_bills[t] for t in alone} == alone
        assert all(with_bills[b["symbol"]]["marginal_var_contribution_pct"] == 0.0 for b in bills)

    @pytest.mark.parametrize("yellow, red", [(0.5, 1.0), (50.0, 90.0)])
    def test_portfolio_var_limits_do_not_change_a_ticker_score(self, yellow, red):
        config = _ro_config()
        config["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"].update(VAR_PCT_YELLOW=yellow, VAR_PCT_RED=red)
        assert self._by_share([0.04] * 25, config)[0]["risk_score"] == 13.33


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
        report = {"risk_metrics": {**_RISK_METRICS, "weighted_correlation": None}, "portfolio_total_value": 10000.0,
                  "holdings": []}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report), \
             patch("accounts.accounts_engine.list_scope_accounts_with_values", return_value=([], 0.0)):
            result = run_scan()
        assert result["scopes_computed"] == 1 and result["scopes_unavailable"] == 1
        row = next(r for r in get_critical_scopes() if r["scope"] == "all")
        assert row["phi_score"] is None and row["raw_tier"] is None and row["correlation_tier"] is None

    def test_an_unavailable_scope_raises_no_critical_alert(self):
        scope = _alert_row(phi_score=None, raw_tier=None, weighted_correlation=None, correlation_tier=None)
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
            conn.execute(
                "INSERT INTO portfolio_heat_index (scope, scope_label, phi_score, tier, var_pct_of_equity, weighted_correlation, drawdown_pct, "
                "method_version, last_updated) VALUES ('acct:2', 'Current', 30.0, 'GREEN', 1.0, 0.2, 2.0, 2, '2026-10-16 19:15:00')"
            )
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
        assert (heat["acct:1"]["phi_score"], heat["acct:1"]["tier"]) == (None, None)
        assert (heat["acct:2"]["phi_score"], heat["acct:2"]["tier"]) == (30.0, "GREEN")
        assert ticker["risk_score"] is None and ticker["risk_tier"] is None

    def test_portfolio_page_shows_an_unavailable_heat_index_not_a_green_score(self, client):
        persist_heat_index(_heat_row(
            phi_score=None, tier=None, raw_tier=None, weighted_correlation=None, correlation_tier=None,
            breakdown_json=json.dumps(["Score unavailable: correlation could not be computed"]),
        ))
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


_HELD_VALUE = 10000.0


class _FakeInputs:
    """RiskInputs answering from the size of the candidate alone: `at_value(value)` gives (VaR %, risk-weighted correlation)."""

    def __init__(self, at_value):
        self.daily = self.multi_day = pd.DataFrame(columns=["HELD", "AAPL"])
        self.at_value = at_value
        self.values = []

    def _figures(self, weights):
        share = weights["AAPL"]
        return self.at_value(round(share / (1 - share) * _HELD_VALUE, 6))

    def volatility(self, weights):
        self.values.append(round(weights["AAPL"] / (1 - weights["AAPL"]) * _HELD_VALUE, 6))
        var_pct = self._figures(weights)[0]
        return None if var_pct is None else var_pct / 164.49

    def weighted_correlation(self, weights):
        return self._figures(weights)[1]

    def warnings(self, weights):
        return []


@contextlib.contextmanager
def _fake_scope(at_value, warnings=()):
    inputs = _FakeInputs(at_value)
    with patch("risk.risk_orchestrator_engine.resolve_scope_holdings", return_value=([{"symbol": "HELD", "weight": 1.0}], _HELD_VALUE)), \
         patch("risk.risk_orchestrator_engine.scope_risk_inputs", return_value=(inputs, list(warnings))) as load:
        inputs.load = load
        yield inputs


class TestEvaluatePretradeCheck:
    """Pillar A pre-trade gatekeeper: verdict/breach/suggestion logic, isolated from the
    (separately-tested) VaR/correlation simulation in xray_engine."""

    def test_approve_when_all_metrics_green(self):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.01}}), \
             _fake_scope(lambda value: (0.5, 0.1)):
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

        def _by_size(value):
            return (0.5, 0.1) if value == 0.0 else (var_pct, corr)

        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value={"risk_metrics": risk_metrics}), \
             _fake_scope(_by_size, warnings=["No stored return history for AAPL."]) as inputs:
            result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())

        assert result["unavailable_inputs"] == missing
        for key in ("verdict", "tier", "phi_score", "breached_constraint", "suggested_reduced_value"):
            assert result[key] is None
        assert (result["var_tier"] is None) == (var_pct is None)
        assert (result["correlation_tier"] is None) == (corr is None)
        assert (result["drawdown_tier"] is None) == (drawdown is None)
        assert result["data_warnings"]
        assert len(inputs.values) == 2

    def test_reject_with_var_breach_and_convergent_suggestion(self):
        def _by_size(value):
            return value / 200.0, min(0.9, value / 10000.0)

        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             _fake_scope(_by_size):
            result = evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config())

        assert result["verdict"] == "reject"
        assert result["tier"] == TIER_RED
        assert result["breached_constraint"] == "VaR"
        assert result["suggested_reduced_value"] is not None
        assert 0 < result["suggested_reduced_value"] < 5000.0

        thresholds = _ro_config()["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"]
        weights = _ro_config()["SCHEDULING"]["RISK_ORCHESTRATOR"]["WEIGHTS"]
        var_pct, corr = _by_size(result["suggested_reduced_value"])
        var_sub = _sub_score(var_pct, thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
        corr_sub = _sub_score(corr, thresholds["WEIGHTED_CORR_YELLOW"], thresholds["WEIGHTED_CORR_RED"])
        dd_sub = _sub_score(20.0, thresholds["PORTFOLIO_DRAWDOWN_PCT_YELLOW"], thresholds["PORTFOLIO_DRAWDOWN_PCT_RED"])
        phi = weights["VAR"] * var_sub + weights["CORRELATION"] * corr_sub + weights["DRAWDOWN"] * dd_sub
        assert _tier_for(phi, thresholds["PHI_YELLOW"], thresholds["PHI_RED"]) != TIER_RED
        assert var_pct < 3.0

    def test_no_suggestion_when_risk_is_not_size_dependent(self):
        # The figures ignore the size, so reducing it can never help and no number may be offered.
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             _fake_scope(lambda value: (4.5, 0.8)):
            result = evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config())

        assert result["verdict"] == "reject"
        assert result["suggested_reduced_value"] is None

    def test_suggestion_uses_the_rounded_score_the_verdict_uses(self):
        # 1.5999% VaR scores 39.9975 unrounded (GREEN) but 40.0 rounded (YELLOW): the verdict would
        # still warn at that size, so it must not be offered as a size that resolves the warning.
        config = _ro_config()
        config["SCHEDULING"]["RISK_ORCHESTRATOR"]["WEIGHTS"] = {"VAR": 1.0, "CORRELATION": 0.0, "DRAWDOWN": 0.0}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": 0.0}}), \
             _fake_scope(lambda value: (1.7 if value > 500.0 else 1.5999, 0.0)):
            result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=config)

        assert result["verdict"] == "warn"
        assert result["suggested_reduced_value"] is None

    @pytest.mark.parametrize("read_only", [True, False])
    def test_read_only_reaches_the_return_loader(self, read_only):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report",
                   return_value={"risk_metrics": {"max_drawdown": -0.20}}), \
             _fake_scope(lambda value: (4.5, 0.8)) as inputs:
            evaluate_pretrade_check("all", "AAPL", 5000.0, config=_ro_config(), read_only=read_only)

        inputs.load.assert_called_once_with([{"symbol": "HELD", "weight": 1.0}], "AAPL", read_only)

    def test_propagates_runtime_error_for_empty_scope(self):
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", side_effect=RuntimeError("no holdings")):
            with pytest.raises(RuntimeError):
                evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())


def _baseline_report(drawdown=-0.2, var_pct=None, corr=None, total=10000.0):
    metrics = {"max_drawdown": drawdown}
    if var_pct is not None:
        metrics["var_95_1d"] = var_pct / 100 * total
    if corr is not None:
        metrics["weighted_correlation"] = corr
    return {"risk_metrics": metrics, "portfolio_total_value": total}


def _pretrade(before, after, drawdown=-0.2, baseline=None):
    """before/after are (VaR %, risk-weighted correlation); size zero answers for before."""
    with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=baseline or _baseline_report(drawdown)), \
         _fake_scope(lambda value: before if value == 0.0 else after) as inputs:
        result = evaluate_pretrade_check("all", "AAPL", 1000.0, config=_ro_config())
    result["_sim_values"] = inputs.values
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

    def test_red_through_var_with_a_lower_score_but_a_higher_var_rejects(self):
        result = _pretrade((3.2, 0.9), (3.4, 0.1))
        assert result["tier_before"] == TIER_RED and result["tier"] == TIER_RED
        assert result["phi_score"] < result["phi_score_before"]
        assert result["verdict"] == "reject"

    def test_red_through_var_with_a_lower_score_and_var_warns(self):
        assert _pretrade((3.4, 0.9), (3.2, 0.1))["verdict"] == "warn"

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
        result = _pretrade((2.9, 0.6), (5.0, 0.8), drawdown=-0.07)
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


class TestSuggestReducedValue:
    def test_a_size_without_a_colour_is_not_suggested(self):
        assert _suggest_reduced_value(lambda value: {"tier": None}, 1000.0, 0) is None

    def test_sizes_without_a_colour_are_treated_as_too_large(self):
        tiers = lambda value: {"tier": TIER_GREEN if value <= 250 else None}
        assert _suggest_reduced_value(tiers, 1000.0, 0) == 250.0


class TestHeatInputs:
    def test_derives_var_pct_correlation_and_absolute_drawdown_pct(self):
        report = {"risk_metrics": {"var_95_1d": 250.0, "weighted_correlation": 0.4, "max_pairwise_correlation": 0.9, "max_drawdown": -0.0734}, "portfolio_total_value": 10000.0}
        assert _heat_inputs(report) == (2.5, 0.4, 7.34)

    def test_missing_values_are_none(self):
        assert _heat_inputs({"risk_metrics": {}, "portfolio_total_value": 0}) == (None, None, None)
        assert _heat_inputs({}) == (None, None, None)

    def test_compute_portfolio_heat_output_for_a_fixture_report(self):
        report = {"risk_metrics": {"var_95_1d": 290.0, "weighted_correlation": 0.6, "max_pairwise_correlation": 0.8, "max_drawdown": -0.07}, "portfolio_total_value": 10000.0, "holdings": []}
        with patch("risk.risk_orchestrator_engine.assemble_xray_report", return_value=report):
            result = compute_portfolio_heat("all", "All Accounts", _ro_config())
        assert (result["var_pct_of_equity"], result["weighted_correlation"], result["max_correlation"], result["drawdown_pct"]) == (2.9, 0.6, 0.8, 7.0)
        assert (result["var_tier"], result["correlation_tier"], result["drawdown_tier"]) == (TIER_YELLOW, TIER_YELLOW, TIER_YELLOW)
        assert result["phi_score"] == 71.0 and result["raw_tier"] == TIER_YELLOW
