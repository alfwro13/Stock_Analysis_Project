"""
Runner-level tests for scheduling.scheduler_jobs.

Covers:
  • run_ml_inference() — wires ml.predicted_movers_engine.log_predictions() and
                          backfill_actual_outcomes() into the existing job, in order,
                          only when there are tickers to process.
  • run_overnight_quant_scan() — wires earnings_vol_engine.log_near_earnings_predictions()
                                  and backfill_earnings_drift_outcomes() into the existing job.
  • run_tail_risk_scan() — runs the scan in a child process and reports a failed child as an Error notification without raising.
  • run_weekend_earnings_scan() / _schedule_earnings_vol_retry() / _run_earnings_vol_retry_job()
    — one-off retry for tickers the main scan couldn't reach (Yahoo fetch failures).
"""

from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest

from db.database import get_connection
from scheduling import scheduler_jobs
from scheduling.scheduler_manifest import job_label

pytestmark = pytest.mark.restore_tables("buy_recommendation_history", "macro_calendar", "quant_scan_states", "quant_signals", "scheduler_run_history", "scheduled_dependency_update", "scheduler_run_log", "system_notifications")


class TestRunMlInferenceWiresPredictedMovers:
    def test_logs_and_backfills_when_tickers_present(self):
        call_order = []
        clock = [datetime(2024, 2, 9, 23, 59, 50, tzinfo=timezone.utc)]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        def score(tickers):
            clock[0] += timedelta(minutes=5)

        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.datetime", Clock), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan"), \
             patch("scheduling.scheduler_jobs.update_daily_ml_predictions", side_effect=lambda t: call_order.append("predict") or []), \
             patch("scheduling.scheduler_jobs.alert_unscored_holdings"), \
             patch("ml.ml_score_log.log_liquid_scores", side_effect=lambda: call_order.append("scores") or 0) as mock_scores, \
             patch("ml.ml_score_log.warn_about_missing_scores", side_effect=lambda: call_order.append("warn")) as mock_warn, \
             patch("scheduling.scheduler_jobs.score_quantile_predictions", side_effect=score), \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes",
                   side_effect=lambda: call_order.append("backfill") or 0) as mock_backfill, \
             patch("ml.predicted_movers_engine.log_predictions",
                   side_effect=lambda: call_order.append("log") or 0) as mock_log, \
             patch("ml.predicted_movers_engine.log_liquid_ranges",
                   side_effect=lambda since: call_order.append("liquid") or 0) as mock_liquid, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_ml_inference()

        mock_backfill.assert_called_once_with()
        mock_log.assert_called_once_with()
        assert call_order == ["predict", "scores", "warn", "backfill", "log", "liquid"]
        mock_scores.assert_called_once_with()
        mock_warn.assert_called_once_with()
        mock_liquid.assert_called_once_with("2024-02-09 23:59:50")

    def test_logs_predicted_movers_and_reports_success(self):
        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan"), \
             patch("scheduling.scheduler_jobs.update_daily_ml_predictions", return_value=[]), \
             patch("scheduling.scheduler_jobs.alert_unscored_holdings"), \
             patch("scheduling.scheduler_jobs.score_quantile_predictions"), \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes", return_value=0), \
             patch("ml.predicted_movers_engine.log_predictions", return_value=0) as log_predictions, \
             patch("ml.ml_score_log.log_liquid_scores", return_value=0), \
             patch("ml.ml_score_log.warn_about_missing_scores"), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_ml_inference()
        log_predictions.assert_called_once_with()
        assert notify.call_args_list[-1].args[0] == "Success"

    @pytest.mark.parametrize("unscored, short, status", [
        (None, set(), "Error"), (["AAPL", "MSFT"], set(), "Error"), (["AAPL"], set(), "Success"), (["AAPL", "MSFT"], {"AAPL", "MSFT"}, "Success"),
    ], ids=["inference did not run", "none scored", "one scored", "none has enough bars"])
    def test_a_run_that_scored_nothing_is_not_reported_as_a_success(self, unscored, short, status):
        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=["AAPL", "MSFT"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", return_value=True), \
             patch("scheduling.scheduler_jobs.update_daily_ml_predictions", return_value=unscored), \
             patch("ml.ml_inference_engine.short_history_tickers", side_effect=lambda tickers, min_bars: short & set(tickers)), \
             patch("scheduling.scheduler_jobs.alert_unscored_holdings") as alert, \
             patch("scheduling.scheduler_jobs.score_quantile_predictions"), \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes", return_value=0), \
             patch("ml.predicted_movers_engine.log_predictions", return_value=0), \
             patch("ml.ml_score_log.log_liquid_scores", return_value=0), \
             patch("ml.ml_score_log.warn_about_missing_scores"), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_ml_inference()
        assert [c.args[0] for c in notify.call_args_list] == ["Scheduler", status]
        alert.assert_called_once_with(unscored)

    def test_skips_predicted_movers_when_no_tickers(self):
        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=[]), \
             patch("scheduling.scheduler_jobs.DataEngine") as mock_engine_cls, \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes") as mock_backfill, \
             patch("ml.predicted_movers_engine.log_predictions") as mock_log, \
             patch("ml.ml_score_log.log_liquid_scores") as mock_scores, \
             patch("ml.ml_score_log.warn_about_missing_scores") as mock_warn, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            mock_engine_cls.return_value.get_all_tickers.return_value = []
            scheduler_jobs.run_ml_inference()

        mock_backfill.assert_not_called()
        mock_log.assert_not_called()
        mock_scores.assert_not_called()
        mock_warn.assert_not_called()


class TestRunTailRiskScan:
    def test_passes_tickers_and_scan_type_to_the_child(self):
        with patch("scheduling.scheduler_jobs.run_child_job") as child:
            scheduler_jobs.run_tail_risk_scan(["AAPL", "VOD.L"], scan_type="tail_risk_daily")

        child.assert_called_once_with("tail_risk_scan", tickers=["AAPL", "VOD.L"], scan_type="tail_risk_daily", stored_only=False)

    def test_scan_type_defaults_to_none(self):
        with patch("scheduling.scheduler_jobs.run_child_job") as child:
            scheduler_jobs.run_tail_risk_scan(["AAPL"])

        child.assert_called_once_with("tail_risk_scan", tickers=["AAPL"], scan_type=None, stored_only=False)

    def test_stored_only_is_passed_to_the_child(self):
        with patch("scheduling.scheduler_jobs.run_child_job") as child:
            scheduler_jobs.run_tail_risk_scan(["AAPL"], scan_type="tail_risk_universe", stored_only=True)

        child.assert_called_once_with("tail_risk_scan", tickers=["AAPL"], scan_type="tail_risk_universe", stored_only=True)

    def test_a_failed_child_is_notified_as_an_error_and_not_raised(self):
        from job_process import ChildJobFailed

        with patch("scheduling.scheduler_jobs.run_child_job", side_effect=ChildJobFailed("the Tail Risk (VaR) Scan process was killed (signal 9)")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_tail_risk_scan(["AAPL"])

        notify.assert_called_once_with("Error", "Tail Risk (VaR) Scan failed: the Tail Risk (VaR) Scan process was killed (signal 9)")


class TestUniverseTailRiskPlacement:
    def test_deep_sync_runs_stored_only_tail_risk_after_the_sync(self):
        calls = MagicMock()
        calls.sync.return_value = True
        with patch("scheduling.scheduler_jobs.run_universe_deep_sync", calls.sync), \
             patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["AAPL", "VOD.L"]), \
             patch("scheduling.scheduler_jobs.run_tail_risk_scan", calls.tail), \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_universe_deep_sync_job()

        assert [c[0] for c in calls.mock_calls] == ["sync", "tail"]
        calls.tail.assert_called_once_with(["AAPL", "VOD.L"], scan_type="tail_risk_universe", stored_only=True)

    @pytest.mark.parametrize("all_stages_ok, expected", [
        (True, ("Success", f"{job_label('universe_deep_sync_job')} completed.")),
        (False, ("Warning", f"{job_label('universe_deep_sync_job')} finished, but not every stage completed.")),
    ])
    def test_deep_sync_reports_success_only_when_every_stage_completed(self, all_stages_ok, expected):
        with patch("scheduling.scheduler_jobs.run_universe_deep_sync", return_value=all_stages_ok), \
             patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_tail_risk_scan") as tail, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_universe_deep_sync_job()

        tail.assert_called_once()
        assert [c.args for c in notify.call_args_list if c.args[0] != "Scheduler"] == [expected]

    def test_weekend_routine_no_longer_runs_tail_risk(self):
        with patch("scheduling.scheduler_jobs.update_market_universe"), \
             patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan"), \
             patch("scheduling.scheduler_jobs.update_all_sentiment"), \
             patch("scheduling.scheduler_jobs.run_historical_backfill"), \
             patch("scheduling.scheduler_jobs.run_tail_risk_scan") as tail, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_weekend_universe_routine()

        tail.assert_not_called()


class TestRunOvernightQuantScanWiresEarningsDrift:
    def test_calls_log_near_earnings_and_backfill(self):
        call_order = []
        with patch("scheduling.scheduler_jobs.DataEngine") as mock_engine_cls, \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan"), \
             patch("scheduling.scheduler_jobs.run_tail_risk_scan"), \
             patch("scheduling.scheduler_jobs.log_near_earnings_predictions",
                   side_effect=lambda tickers: call_order.append("log") or 0) as mock_log, \
             patch("scheduling.scheduler_jobs.backfill_earnings_drift_outcomes",
                   side_effect=lambda: call_order.append("backfill") or 0) as mock_backfill, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            mock_engine_cls.return_value.get_all_tickers.return_value = ["AAPL"]
            scheduler_jobs.run_overnight_quant_scan()

        mock_log.assert_called_once_with(["AAPL"])
        mock_backfill.assert_called_once_with()
        assert call_order == ["log", "backfill"]


@pytest.mark.parametrize("scan_finished", [True, False], ids=["scan finished", "scan failed"])
class TestAFailedQuantScanStepReplacesTheSuccessLine:
    @staticmethod
    def _assert_line(notify, job_name, scan_finished):
        expected = (
            ("Success", f"{job_name} completed successfully.") if scan_finished
            else ("Warning", f"{job_name} finished, but its Quant Scan step failed.")
        )
        assert [c.args for c in notify.call_args_list if c.args[0] != "Scheduler"] == [expected]

    def test_overnight_quant_scan(self, scan_finished):
        with patch("scheduling.scheduler_jobs.DataEngine") as engine_cls, \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", return_value=scan_finished), \
             patch("scheduling.scheduler_jobs.run_tail_risk_scan") as tail, \
             patch("scheduling.scheduler_jobs.log_near_earnings_predictions", return_value=0), \
             patch("scheduling.scheduler_jobs.backfill_earnings_drift_outcomes", return_value=0), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            engine_cls.return_value.get_all_tickers.return_value = ["AAPL"]
            scheduler_jobs.run_overnight_quant_scan()
        tail.assert_called_once()
        self._assert_line(notify, job_label("overnight_quant_scan_job"), scan_finished)

    def test_weekend_universe_routine(self, scan_finished):
        with patch("scheduling.scheduler_jobs.update_market_universe"), \
             patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", return_value=scan_finished), \
             patch("scheduling.scheduler_jobs.update_all_sentiment"), \
             patch("scheduling.scheduler_jobs.run_historical_backfill") as backfill, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_weekend_universe_routine()
        backfill.assert_called_once()
        self._assert_line(notify, job_label("universe_routine_job"), scan_finished)

    def test_daily_ml_inference(self, scan_finished):
        with patch("scheduling.scheduler_jobs.get_ml_inference_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", return_value=scan_finished), \
             patch("scheduling.scheduler_jobs.update_daily_ml_predictions", return_value=[]) as score, \
             patch("scheduling.scheduler_jobs.alert_unscored_holdings"), \
             patch("scheduling.scheduler_jobs.score_quantile_predictions"), \
             patch("ml.predicted_movers_engine.backfill_actual_outcomes", return_value=0), \
             patch("ml.predicted_movers_engine.log_predictions", return_value=0), \
             patch("ml.ml_score_log.log_liquid_scores", return_value=0), \
             patch("ml.ml_score_log.warn_about_missing_scores"), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_ml_inference()
        score.assert_called_once_with(["AAPL"])
        self._assert_line(notify, job_label("ml_inference_job"), scan_finished)


class TestRunWeekendEarningsScanSchedulesRetry:
    def test_schedules_retry_when_tickers_failed(self):
        with patch("scheduling.scheduler_jobs.DataEngine") as mock_engine_cls, \
             patch("scheduling.scheduler_jobs.run_earnings_vol_scan", return_value={"GOOGL": "a", "INTC": "b"}) as mock_scan, \
             patch("scheduling.scheduler_jobs._schedule_earnings_vol_retry") as mock_schedule, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            mock_engine_cls.return_value.get_all_tickers.return_value = ["GOOGL", "INTC", "AAPL"]
            scheduler_jobs.run_weekend_earnings_scan()

        mock_scan.assert_called_once_with(["GOOGL", "INTC", "AAPL"])
        mock_schedule.assert_called_once_with(["GOOGL", "INTC"])

    def test_no_retry_scheduled_when_nothing_failed(self):
        with patch("scheduling.scheduler_jobs.DataEngine") as mock_engine_cls, \
             patch("scheduling.scheduler_jobs.run_earnings_vol_scan", return_value={}), \
             patch("scheduling.scheduler_jobs._schedule_earnings_vol_retry") as mock_schedule, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            mock_engine_cls.return_value.get_all_tickers.return_value = ["AAPL"]
            scheduler_jobs.run_weekend_earnings_scan()

        mock_schedule.assert_called_once_with([])


class TestScheduleEarningsVolRetry:
    def test_noop_when_no_failed_tickers(self):
        with patch("scheduling.scheduler_jobs.scheduler") as mock_scheduler:
            scheduler_jobs._schedule_earnings_vol_retry([])
        mock_scheduler.add_job.assert_not_called()

    def test_schedules_one_off_job_with_failed_tickers(self):
        with patch("scheduling.scheduler_jobs.scheduler") as mock_scheduler:
            scheduler_jobs._schedule_earnings_vol_retry(["GOOGL", "INTC"])

        mock_scheduler.add_job.assert_called_once()
        call = mock_scheduler.add_job.call_args
        assert call.args[0] is scheduler_jobs._run_earnings_vol_retry_job
        assert call.kwargs["id"] == "earnings_vol_retry_job"
        assert call.kwargs["kwargs"] == {"tickers": ["GOOGL", "INTC"]}
        assert call.kwargs["replace_existing"] is True


class TestRunMacroDataUpdate:
    def test_failure_is_logged_with_a_traceback_and_notified(self, caplog):
        with caplog.at_level("ERROR"), \
             patch("scheduling.scheduler_jobs.update_macro_indicators", side_effect=ValueError("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify:
            scheduler_jobs.run_macro_data_update()

        failure = [r for r in caplog.records if "Macro Data Update Failed: boom" in r.getMessage()]
        assert len(failure) == 1
        assert failure[0].exc_info is not None
        assert any(call.args[0] == "Error" and "boom" in call.args[1] for call in mock_notify.call_args_list)


class TestRunMacroCalendarUpdate:
    def test_runs_every_calendar_step_and_records_the_run(self):
        calls = []
        engine = "macro.macro_calendar_engine."
        with patch(engine + "fetch_and_process_calendar", side_effect=lambda: calls.append("fetch") or []), \
             patch(engine + "upsert_calendar_events", side_effect=lambda _: calls.append("upsert")), \
             patch(engine + "mark_passed_events", side_effect=lambda: calls.append("passed")), \
             patch(engine + "fill_released_actuals", side_effect=lambda: calls.append("actuals")), \
             patch(engine + "backfill_release_history", side_effect=lambda: calls.append("backfill")), \
             patch(engine + "reconcile_past_events", side_effect=lambda: calls.append("reconcile")), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_macro_calendar_update()

        assert calls == ["fetch", "upsert", "passed", "actuals", "backfill", "reconcile"]
        assert notify.call_args.args[0] == "Success"
        record.assert_called_once_with("macro_calendar_job")

    def test_a_failure_is_notified_and_the_run_is_still_recorded(self):
        with patch("scheduling.scheduler_jobs.update_macro_calendar", side_effect=ValueError("feed down")), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_macro_calendar_update()

        assert notify.call_args.args[0] == "Error" and "feed down" in notify.call_args.args[1]
        record.assert_called_once_with("macro_calendar_job")


class TestRunMacroActualsFill:
    def test_fills_actuals_only_records_the_run_and_notifies_the_count(self):
        with patch("scheduling.scheduler_jobs.fill_released_actuals", return_value=2) as fill, \
             patch("scheduling.scheduler_jobs.update_macro_calendar") as calendar, \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_macro_actuals_fill()

        fill.assert_called_once_with()
        calendar.assert_not_called()
        record.assert_called_once_with("macro_actuals_job")
        notify.assert_called_once_with("Success", "Macro Actuals Fill stored 2 actual(s).")

    def test_a_run_with_nothing_to_fill_is_quiet(self):
        with patch("scheduling.scheduler_jobs.fill_released_actuals", return_value=0), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_macro_actuals_fill()

        notify.assert_not_called()
        record.assert_called_once_with("macro_actuals_job")

    def test_a_failure_is_reported_as_an_error_and_the_run_is_still_recorded(self):
        with patch("scheduling.scheduler_jobs.fill_released_actuals", side_effect=ValueError("fred down")), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            scheduler_jobs.run_macro_actuals_fill()

        assert notify.call_args.args[0] == "Error"
        record.assert_called_once_with("macro_actuals_job")


class TestRunEarningsVolRetryJob:
    def test_calls_run_earnings_vol_scan_with_given_tickers(self):
        with patch("scheduling.scheduler_jobs.run_earnings_vol_scan", return_value={}) as mock_scan, \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs._run_earnings_vol_retry_job(tickers=["GOOGL", "INTC"])
        mock_scan.assert_called_once_with(["GOOGL", "INTC"])

    def test_logs_warning_when_tickers_still_fail(self):
        with patch("scheduling.scheduler_jobs.run_earnings_vol_scan",
                   return_value={"INTC": "Yahoo returned no earnings dates"}), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify:
            scheduler_jobs._run_earnings_vol_retry_job(tickers=["GOOGL", "INTC"])
        warnings = [call.args[1] for call in mock_notify.call_args_list if call.args[0] == "Warning"]
        assert len(warnings) == 1
        assert "INTC: Yahoo returned no earnings dates" in warnings[0]


def _manual_tracker(fn):
    from scheduling.scheduler_engine import run_manual_job
    return run_manual_job("quant_analysis_job", fn)


def _scheduled_tracker(fn):
    from scheduling.scheduler_engine import _with_job_source
    return _with_job_source("quant_analysis_job", fn)()


class TestRunUpdatePipelineUniverseTail:
    def _run(self, order, regime=None, child_side_effect=None, srm_enabled=True, srm_side_effect=None, tracker=None, drip_side_effect=None, on_quant=None, on_notify=None, on_caps=None, real_gate=False):
        engine = MagicMock()
        engine.get_all_tickers.return_value = ["AAPL"]
        engine.get_universe_history_pool.return_value = ["NVDA", "VOD.L"]
        engine.update_all_data.side_effect = lambda **k: order.append(("update_all_data", k))
        engine.drip_feed_fundamentals.side_effect = drip_side_effect or (lambda tickers: order.append(("drip", tickers)))
        quant = MagicMock()
        quant.run_all.side_effect = lambda **k: (order.append(("quant", k)), on_quant and on_quant())
        child = MagicMock(side_effect=child_side_effect or (lambda job, **k: order.append(("child", job))))
        with patch("scheduling.scheduler_jobs.DataEngine", return_value=engine), \
             patch("scheduling.scheduler_jobs.QuantEngine", return_value=quant), \
             patch("scheduling.scheduler_jobs.run_child_job", child), \
             patch("macro.regime_engine.calculate_systemic_macro_threat"), \
             patch("macro.regime_engine.calculate_market_regime", return_value=regime or {}), \
             patch("universe.universe_fundamentals_engine.sync_etf_holdings_cache",
                   side_effect=lambda t: order.append("etf_holdings")), \
             patch("universe.universe_fundamentals_engine.refresh_due_fundamentals") as refresh, \
             patch("universe.universe_fundamentals_engine.refresh_universe_market_caps", side_effect=on_caps or (lambda: order.append("market_caps"))), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, \
             patch("scheduling.scheduler_jobs.notify", side_effect=on_notify) as notify, \
             (nullcontext() if real_gate else patch("scheduling.scheduler_jobs.IntradayOrchestrator")) as orch, \
             (nullcontext() if real_gate else patch("scheduling.scheduler_jobs.get_connection")), \
             patch("scheduling.scheduler_jobs.load_config", return_value={"SCHEDULING": {"SECTOR_RELATIVE_MOMENTUM": {"ENABLED": srm_enabled}}}), \
             patch("scheduling.scheduler_jobs.run_sector_relative_momentum_job", side_effect=srm_side_effect or (lambda: order.append("srm"))) as self.srm, \
             patch("scheduling.scheduler_jobs.run_candidate_returns_job", side_effect=lambda: order.append("candidates")) as self.candidates, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as log:
            if not real_gate:
                orch.return_value._evaluate_alert_gate.return_value = False
            (tracker or _manual_tracker)(scheduler_jobs.run_update_pipeline)
        return engine, refresh, record, log, notify

    @pytest.mark.restore_tables("alert_state", "system_notifications", "scheduler_run_history", "scheduler_run_log")
    def test_a_vix_episode_over_several_nights_alerts_once(self):
        regime = {"vix": {"date": "2026-03-03", "close": 41.3, "percentile": 0.97, "alert": True}}
        sent = []
        for _night in range(3):
            *_, notify = self._run([], regime=regime, real_gate=True)
            sent += [c.args for c in notify.call_args_list if c.args[0] == "market_stress_alert"]
            conn = get_connection()
            conn.execute("UPDATE alert_state SET last_fired_utc = '2000-01-01 00:00:00' WHERE engine = 'MarketStress'")
            conn.commit()
            conn.close()

        [(_, alert_type, message)] = sent
        assert alert_type == "VIX Percentile"
        assert message.startswith("VIX PERCENTILE: the VIX closed at 41.3")

    @pytest.mark.parametrize("vix", [{}, {"date": "2026-03-03", "close": 20.0, "percentile": 0.5, "alert": False}])
    def test_no_vix_alert_without_the_alert_flag(self, vix):
        *_, notify = self._run([], regime={"vix": vix})
        assert not [c for c in notify.call_args_list if c.args[0] == "market_stress_alert"]

    def test_universe_tail_runs_in_the_child_and_not_in_the_parent(self):
        """The parent keeps update_all_data, the fundamentals drip-feed, its own quant pass and the ETF holdings sync;
        the pool download, fundamentals refresh and pool quant pass belong to the update_pipeline_universe child."""
        order = []
        engine, refresh, record, _log, _notify = self._run(order)

        pool = frozenset({"NVDA", "VOD.L"})
        parent_steps = [x for x in order if not (isinstance(x, tuple) and x[0] == "child")]
        assert parent_steps == [("update_all_data", {"drip_feed": False}), ("drip", ["AAPL"]), ("quant", {"exclude": pool}), "etf_holdings", "market_caps", "srm", "candidates"]
        assert order.index("market_caps") > order.index(("child", "update_pipeline_universe"))
        assert order.count(("child", "update_pipeline_universe")) == 1
        engine.bulk_download_historical.assert_not_called()
        refresh.assert_not_called()
        record.assert_called_once_with("quant_analysis_job")

    def test_a_failed_market_cap_step_does_not_fail_the_run(self):
        order = []
        _engine, _refresh, record, log, _notify = self._run(order, on_caps=MagicMock(side_effect=RuntimeError("db locked")))
        assert order[-2:] == ["srm", "candidates"]
        assert not [c for c in log.call_args_list if c.args[0] == "Error"]
        record.assert_called_once_with("quant_analysis_job")

    def test_the_parent_scan_and_the_alerts_run_while_the_child_is_still_running(self):
        import threading
        order = []
        child_started, release_child = threading.Event(), threading.Event()
        hmm = {"state": 1, "previous_state": 0, "label": "Bull", "previous_label": "Bear", "probability": 0.8, "date": "2026-01-02"}

        def child(job, **k):
            child_started.set()
            assert release_child.wait(5)
            order.append("child_done")

        def drip(tickers):
            assert child_started.wait(5)
            order.append("drip_done")

        def alert(*a, **k):
            order.append("alert")
            release_child.set()

        _engine, _r, _rec, _log, notify = self._run(
            order, regime={"hmm": hmm}, child_side_effect=child, drip_side_effect=drip, on_notify=alert)

        quant_at = next(i for i, x in enumerate(order) if isinstance(x, tuple) and x[0] == "quant")
        etf_at = order.index("etf_holdings")
        assert order.index("drip_done") < quant_at < etf_at < order.index("alert") < order.index("child_done")
        assert order[-2:] == ["srm", "candidates"]

    def test_a_drip_feed_error_is_reported_as_an_error_and_skips_the_parent_quant_pass(self):
        order = []

        def drip(tickers):
            raise RuntimeError("fundamentals store unreadable")

        _engine, _refresh, record, log, _notify = self._run(order, drip_side_effect=drip)

        errors = [c.args[1] for c in log.call_args_list if c.args[0] == "Error"]
        assert len(errors) == 1 and "fundamentals store unreadable" in errors[0]
        assert not any(isinstance(x, tuple) and x[0] == "quant" for x in order)
        record.assert_called_once_with("quant_analysis_job")
        self.srm.assert_not_called()

    def test_a_failed_child_does_not_stop_the_parent_quant_pass(self):
        order = []
        self._run(order, child_side_effect=scheduler_jobs.ChildJobFailed("killed"))
        assert any(isinstance(x, tuple) and x[0] == "quant" for x in order)

    def test_hmm_regime_alert_fires_before_the_child_is_joined(self):
        import threading
        order = []
        alert_fired = threading.Event()
        hmm = {"state": 1, "previous_state": 0, "label": "Bull", "previous_label": "Bear", "probability": 0.8, "date": "2026-01-02"}

        def child(job, **k):
            assert alert_fired.wait(5)
            order.append(("child", job))

        _engine, _refresh, _record, _log, notify = self._run(order, regime={"hmm": hmm}, child_side_effect=child, on_notify=lambda *a, **k: alert_fired.set())

        notify.assert_called_once()
        assert notify.call_args.args[0] == "hmm_regime_alert"
        assert ("child", "update_pipeline_universe") in order

    def test_a_parent_side_error_waits_for_the_child_and_logs_the_childs_own_error(self, caplog):
        import logging
        order = []

        def drip(tickers):
            raise RuntimeError("fundamentals store unreadable")

        with caplog.at_level(logging.ERROR, logger="scheduling.scheduler_jobs"):
            _e, _r, _rec, log, _n = self._run(order, drip_side_effect=drip, child_side_effect=scheduler_jobs.ChildJobFailed("killed"))

        assert any("The universe child also failed: killed" in r.getMessage() for r in caplog.records)
        assert [c.args[1] for c in log.call_args_list if c.args[0] == "Error"][0].endswith("fundamentals store unreadable")

    def test_a_failed_child_is_reported_as_an_error_and_the_job_run_is_still_recorded(self):
        order = []
        failure = scheduler_jobs.ChildJobFailed("Quant Analysis process was killed (signal 9)")
        _engine, _refresh, record, log, _notify = self._run(order, child_side_effect=failure)

        errors = [c.args[1] for c in log.call_args_list if c.args[0] == "Error"]
        assert len(errors) == 1
        assert errors[0].startswith("Quantamental Analysis Engine failed")
        assert "signal 9" in errors[0]
        record.assert_called_once_with("quant_analysis_job")
        self.srm.assert_not_called()
        self.candidates.assert_not_called()

    def test_sector_relative_momentum_runs_after_a_successful_universe_child_as_its_own_tracked_job(self):
        from scheduling.scheduler_engine import get_job_run_history
        order = []
        before = len(get_job_run_history("sector_relative_momentum_job"))
        _engine, _refresh, record, _log, _notify = self._run(order)

        self.srm.assert_called_once_with()
        assert order.index("srm") > order.index(("child", "update_pipeline_universe"))
        record.assert_called_once_with("quant_analysis_job")
        assert len(get_job_run_history("sector_relative_momentum_job")) == before + 1

    def test_chained_run_inherits_a_manual_trigger_source(self):
        from scheduling.scheduler_engine import get_job_run_history
        self._run([])
        assert get_job_run_history("sector_relative_momentum_job")[0]["trigger_source"] == "manual"

    def test_chained_run_inherits_a_scheduled_trigger_source(self):
        from scheduling.scheduler_engine import get_job_run_history
        self._run([], tracker=_scheduled_tracker)
        assert get_job_run_history("sector_relative_momentum_job")[0]["trigger_source"] == "scheduled"
        assert get_job_run_history("quant_analysis_job")[0]["trigger_source"] == "scheduled"

    def test_the_parent_run_is_closed_and_recorded_before_the_chained_job_starts(self):
        from scheduling.scheduler_engine import get_job_run_history, is_job_running
        seen = {}

        def srm():
            seen["parent_running"] = is_job_running("quant_analysis_job")
            seen["parent_rows"] = get_job_run_history("quant_analysis_job")

        before = len(get_job_run_history("quant_analysis_job"))
        self._run([], srm_side_effect=srm)

        assert seen["parent_running"] is False
        assert len(seen["parent_rows"]) == before + 1
        assert seen["parent_rows"][0]["status"] == "success"

    def test_the_chained_job_is_not_started_when_the_pipeline_raises(self):
        from scheduling.scheduler_engine import run_manual_job
        started = MagicMock()

        def failing():
            from scheduling.scheduler_engine import chain_after_run
            chain_after_run(started)
            raise RuntimeError("pipeline crashed")

        with pytest.raises(RuntimeError, match="pipeline crashed"):
            run_manual_job("quant_analysis_job", failing)
        started.assert_not_called()

    def test_sector_relative_momentum_does_not_run_when_its_switch_is_off(self):
        self._run([], srm_enabled=False)
        self.srm.assert_not_called()
        self.candidates.assert_called_once_with()

    def test_candidate_returns_runs_as_its_own_tracked_job(self):
        from scheduling.scheduler_engine import get_job_run_history
        before = len(get_job_run_history("candidate_returns_job"))
        self._run([])
        history = get_job_run_history("candidate_returns_job")
        assert len(history) == before + 1 and (history[0]["trigger_source"], history[0]["status"]) == ("manual", "success")

    def test_sector_relative_momentum_is_skipped_while_it_is_already_running(self):
        with patch("scheduling.scheduler_jobs.is_job_running", return_value=True):
            self._run([])
        self.srm.assert_not_called()


class TestRunCandidateReturnsJob:
    @pytest.mark.parametrize("not_converted, text", [
        (0, "Candidate Returns complete — 3200 ticker(s) stored through 2026-01-02."),
        (4, "Candidate Returns complete — 3200 ticker(s) stored through 2026-01-02, 4 without an exchange rate left out."),
    ])
    def test_it_runs_in_the_child_and_reports_the_counts(self, not_converted, text):
        with patch("scheduling.scheduler_jobs.run_child_job", return_value={"tickers": 3200, "not_converted": not_converted, "through": "2026-01-02"}) as child, \
             patch("scheduling.scheduler_jobs.record_job_run") as record, patch("scheduling.scheduler_jobs.log_sched_notification") as log:
            scheduler_jobs.run_candidate_returns_job()
        child.assert_called_once_with("candidate_returns")
        log.assert_called_once_with("Success", text)
        record.assert_called_once_with("candidate_returns_job")

    def test_a_failed_child_is_an_error(self):
        from job_process import ChildJobFailed
        with patch("scheduling.scheduler_jobs.run_child_job", side_effect=ChildJobFailed("the process was killed")), \
             patch("scheduling.scheduler_jobs.record_job_run") as record, patch("scheduling.scheduler_jobs.log_sched_notification") as log:
            scheduler_jobs.run_candidate_returns_job()
        log.assert_called_once_with("Error", "Candidate Returns failed: the process was killed")
        record.assert_called_once_with("candidate_returns_job")


class TestChainedSectorRelativeMomentumFailure:
    def test_a_failed_run_is_its_own_error_and_leaves_the_pipeline_run_successful(self):
        from scheduling.scheduler_engine import chain_after_run, get_job_run_history, run_manual_job
        with patch("quant.sector_relative_momentum_engine.run_sector_relative_momentum", side_effect=RuntimeError("boom")), \
             patch("scheduling.scheduler_engine.notify"), \
             patch("scheduling.scheduler_jobs.load_config", return_value={"SCHEDULING": {"SECTOR_RELATIVE_MOMENTUM": {"ENABLED": True}}}):
            run_manual_job("quant_analysis_job", lambda: chain_after_run(scheduler_jobs._run_chained_sector_relative_momentum))
        assert get_job_run_history("sector_relative_momentum_job")[0]["status"] == "error"
        assert get_job_run_history("quant_analysis_job")[0]["status"] == "success"


class TestRunForensicScoresJobAltmanThreshold:
    @pytest.mark.restore_tables("stock_signals", "data_provenance", "alert_state")
    def test_alerts_once_and_only_inside_the_distress_zone(self, tmp_path):
        from db.database import get_connection

        conn = get_connection()
        try:
            conn.execute("DELETE FROM alert_state WHERE engine = 'Forensic'")
            conn.execute("INSERT INTO alert_state (engine, ticker, armed, fire_count) VALUES ('Forensic', 'baseline', 0, 1)")
            conn.commit()
        finally:
            conn.close()

        for ticker in ("ZZALTGREY", "ZZALTDISTRESS"):
            (tmp_path / f"{ticker}.json").write_text("{}")
        z_by_ticker = {"ZZALTGREY": 1.5, "ZZALTDISTRESS": 0.9}
        engine = MagicMock()
        engine.get_all_tickers.return_value = list(z_by_ticker)
        try:
            with patch("scheduling.scheduler_jobs.DataEngine", return_value=engine), \
                 patch("universe.forensic_engine.FORENSIC_DIR", tmp_path), \
                 patch("universe.universe_fundamentals_engine._fetch_info", side_effect=lambda t: {"ticker": t, "sector": "Technology", "industry": "Semiconductors"}), \
                 patch("universe.forensic_engine.calculate_piotroski_f_score", return_value=(6, 9)), \
                 patch("universe.forensic_engine.calculate_beneish_m_score", return_value=-2.5), \
                 patch("universe.forensic_engine.calculate_altman_z_score",
                       side_effect=lambda info, bs, fin: z_by_ticker[info["ticker"]]), \
                 patch("scheduling.scheduler_jobs.notify") as mock_notify, \
                 patch("scheduling.scheduler_jobs.record_job_run"), \
                 patch("scheduling.scheduler_jobs.log_sched_notification"):
                scheduler_jobs.run_forensic_scores_job()
                scheduler_jobs.run_forensic_scores_job()
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM stock_signals WHERE ticker IN ('ZZALTGREY', 'ZZALTDISTRESS')")
                conn.commit()
            finally:
                conn.close()

        assert mock_notify.call_count == 1
        message = mock_notify.call_args.args[2]
        assert "ZZALTDISTRESS" in message
        assert "distress zone" in message
        assert "ZZALTGREY" not in message


class TestRunCentralBankNlpCheck:

    def _seed(self, rows):
        from db.database import get_connection
        now = datetime.now(timezone.utc)
        when = max(now - timedelta(seconds=30), now.replace(hour=0, minute=0, second=0, microsecond=0)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_connection()
        try:
            for event_id, name, impact in rows:
                conn.execute(
                    "INSERT INTO macro_calendar (event_id, event_date, currency, impact, event_name, alert_dispatched) VALUES (?, ?, 'USD', ?, ?, 0)",
                    (event_id, when, impact, name),
                )
            conn.commit()
        finally:
            conn.close()

    def test_alerts_a_high_impact_central_bank_event_and_ignores_a_medium_one(self):
        self._seed([("zz-cb-high", "FOMC Meeting Minutes", "High"), ("zz-cb-medium", "BOE Gov Bailey Speaks", "Medium")])
        with patch("scheduling.scheduler_jobs.run_central_bank_nlp_alert", return_value=True) as alert, \
                patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_central_bank_nlp_check()
        assert [call.args[0] for call in alert.call_args_list] == ["FOMC Meeting Minutes"]

    def test_alerts_each_rate_decision_once_under_the_names_the_calendar_stores(self):
        self._seed([("zz-cb-fed", "Federal Funds Rate", "High"), ("zz-cb-boe", "Official Bank Rate", "High"),
                    ("zz-cb-statement", "FOMC Statement", "High"), ("zz-cb-votes", "MPC Official Bank Rate Votes", "High")])
        with patch("scheduling.scheduler_jobs.run_central_bank_nlp_alert", return_value=True) as alert, \
                patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_central_bank_nlp_check()
            scheduler_jobs.run_central_bank_nlp_check()
        assert sorted(call.args[0] for call in alert.call_args_list) == ["Federal Funds Rate", "Official Bank Rate"]
        assert all(call.args[2].tzinfo is not None for call in alert.call_args_list)


class TestFreetradeEnrichmentRunners:
    @pytest.fixture(autouse=True)
    def _reset_flag(self):
        scheduler_jobs._freetrade_enrichment_running = False
        yield
        scheduler_jobs._freetrade_enrichment_running = False

    def test_run_freetrade_enrichment_warns_on_early_stop_and_clears_the_flag(self):
        scheduler_jobs._freetrade_enrichment_running = True
        summary = {"queued": 10, "enriched": 3, "resolved": 2, "unresolved": 0, "missing": 0, "failed": 0, "stopped": "Freetrade answered HTTP 429"}
        with patch("scheduling.scheduler_jobs.enrich_freetrade_instruments", return_value=summary) as enrich, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as record:
            scheduler_jobs.run_freetrade_enrichment({"A": ("US", "A")})

        enrich.assert_called_once_with({"A": ("US", "A")})
        assert notify.call_args.args[0] == "Warning"
        assert "HTTP 429" in notify.call_args.args[1] and "3 and resolving 2 EU instruments of 10" in notify.call_args.args[1]
        record.assert_called_once_with("freetrade_enrichment_source")
        assert scheduler_jobs.freetrade_enrichment_running() is False

    def test_run_freetrade_enrichment_is_quiet_on_a_clean_run(self):
        summary = {"queued": 2, "enriched": 2, "resolved": 0, "unresolved": 0, "missing": 0, "failed": 0, "stopped": None}
        with patch("scheduling.scheduler_jobs.enrich_freetrade_instruments", return_value=summary), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as record:
            scheduler_jobs.run_freetrade_enrichment()

        notify.assert_not_called()
        record.assert_called_once_with("freetrade_enrichment_source")

    def test_run_freetrade_enrichment_tells_the_operator_about_unresolved_eu_instruments(self):
        summary = {"queued": 4, "enriched": 1, "resolved": 0, "unresolved": 3, "missing": 0, "failed": 0, "stopped": None}
        with patch("scheduling.scheduler_jobs.enrich_freetrade_instruments", return_value=summary), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_freetrade_enrichment()

        notify.assert_called_once()
        assert notify.call_args.args[0] == "Info"
        assert "3 EU instruments" in notify.call_args.args[1]

    def test_run_freetrade_enrichment_reports_an_exception_and_still_clears_the_flag(self):
        scheduler_jobs._freetrade_enrichment_running = True
        with patch("scheduling.scheduler_jobs.enrich_freetrade_instruments", side_effect=RuntimeError("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run") as record:
            scheduler_jobs.run_freetrade_enrichment()

        assert notify.call_args.args[0] == "Error" and "boom" in notify.call_args.args[1]
        record.assert_called_once_with("freetrade_enrichment_source")
        assert scheduler_jobs.freetrade_enrichment_running() is False

    def test_start_freetrade_enrichment_runs_once_and_refuses_while_running(self):
        started = []
        with patch("scheduling.scheduler_jobs.run_freetrade_enrichment", side_effect=started.append):
            assert scheduler_jobs.start_freetrade_enrichment({"A": ("US", "A")}) is True
            assert scheduler_jobs.start_freetrade_enrichment() is False
        for t in __import__("threading").enumerate():
            if t.name == "freetrade-enrichment":
                t.join(timeout=5)
        assert started == [{"A": ("US", "A")}]

    @pytest.mark.parametrize("enabled,starts", [(True, 1), (False, 0)])
    def test_run_freetrade_sync_starts_enrichment_only_when_enabled(self, enabled, starts):
        result = {"listed": 5, "new": 1, "pages": {"A": ("US", "A")}}
        cfg = {"SCHEDULING": {"FREETRADE_SYNC": {"ENRICH_ENABLED": enabled}}}
        with patch("scheduling.scheduler_jobs.sync_freetrade_universe", return_value=result), \
             patch("scheduling.scheduler_jobs.load_config", return_value=cfg), \
             patch("scheduling.scheduler_jobs.start_freetrade_enrichment") as start, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_freetrade_sync()

        assert start.call_count == starts
        if starts:
            start.assert_called_once_with(result["pages"])
        assert "5 instruments listed, 1 newly listed" in notify.call_args_list[-1].args[1]

    def test_run_freetrade_sync_failure_does_not_start_enrichment(self):
        cfg = {"SCHEDULING": {"FREETRADE_SYNC": {"ENRICH_ENABLED": True}}}
        with patch("scheduling.scheduler_jobs.sync_freetrade_universe", side_effect=RuntimeError("bad")), \
             patch("scheduling.scheduler_jobs.load_config", return_value=cfg), \
             patch("scheduling.scheduler_jobs.start_freetrade_enrichment") as start, \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
             patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_freetrade_sync()

        start.assert_not_called()
        assert notify.call_args.args[0] == "Error"


class TestRunExtendedHoursQuoteRefresh:
    def test_the_stale_quote_sweep_runs_before_the_held_ticker_refresh(self):
        order = MagicMock()
        with patch.object(scheduler_jobs, "clear_stale_extended_quotes", order.sweep), \
             patch.object(scheduler_jobs, "held_tickers_lightweight", order.held), \
             patch.object(scheduler_jobs, "tickers_needing_refresh", return_value=["AAPL"]), \
             patch.object(scheduler_jobs, "fetch_and_save_pulse", order.fetch), \
             patch.object(scheduler_jobs, "record_job_run"):
            scheduler_jobs.run_extended_hours_quote_refresh()
        names = [c[0] for c in order.mock_calls]
        assert names.index("sweep") < names.index("held") < names.index("fetch")


class TestRunTreasuryAuctionCheck:
    def _run(self, **engine_kwargs):
        with patch.object(scheduler_jobs, "check_auction_results", **engine_kwargs), \
             patch.object(scheduler_jobs, "log_sched_notification") as log, \
             patch.object(scheduler_jobs, "_mark_job_started"), \
             patch.object(scheduler_jobs, "_mark_job_done"), \
             patch.object(scheduler_jobs, "record_job_run") as record:
            scheduler_jobs.run_treasury_auction_check("am")
        return log, record

    def test_success_is_logged_with_the_new_count(self):
        log, record = self._run(return_value=2)
        kinds = [c.args[0] for c in log.call_args_list]
        assert "Success" in kinds and "Error" not in kinds
        assert "2 new result(s)" in log.call_args_list[-1].args[1]
        record.assert_called_once_with("macro_auction_job_am")

    def test_a_failing_check_logs_an_error_and_no_success(self):
        import requests
        log, record = self._run(side_effect=requests.ConnectionError("down"))
        kinds = [c.args[0] for c in log.call_args_list]
        assert "Error" in kinds and "Success" not in kinds
        record.assert_called_once_with("macro_auction_job_am")


class TestTriggerSentimentReport:
    def _run(self, result):
        with patch.object(scheduler_jobs, "run_nextcloud_alert", return_value=result), \
                patch.object(scheduler_jobs, "log_sched_notification") as notify, \
                patch.object(scheduler_jobs, "record_job_run") as record:
            scheduler_jobs.trigger_sentiment_report()
        return notify, record

    def test_failure_logs_error_with_job_label(self):
        notify, record = self._run((False, "Chart rendering failed."))
        notify.assert_called_once()
        level, text = notify.call_args.args
        assert level == "Error"
        assert text.startswith(scheduler_jobs.job_label("market_sentiment_job"))
        assert "Chart rendering failed." in text
        record.assert_called_once_with("market_sentiment_job")

    def test_success_does_not_notify(self):
        notify, record = self._run((True, "sent"))
        notify.assert_not_called()
        record.assert_called_once_with("market_sentiment_job")


class TestRunScheduledDependencyUpdate:
    CHANGES = {"scikit-learn": {"from_version": "1.9.0", "to_version": "1.9.1"}}

    @pytest.fixture(autouse=True)
    def _clean(self):
        from ops import dependency_update
        from scheduling.scheduler_engine import scheduler

        dependency_update.clear()
        yield
        dependency_update.clear()
        while scheduler.get_job(dependency_update.JOB_ID) is not None:
            scheduler.remove_job(dependency_update.JOB_ID)

    def _plan(self):
        from ops import dependency_update

        at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
        dependency_update.schedule(self.CHANGES, at)
        return at

    def test_without_a_plan_nothing_happens(self):
        with patch("api.routes_system.git_pull_update") as pull, patch("scheduling.scheduler_engine.get_active_jobs") as active:
            scheduler_jobs.run_scheduled_dependency_update()
        pull.assert_not_called()
        active.assert_not_called()

    def test_a_running_job_moves_the_update_back_by_the_retry_wait(self):
        from constants import SCHEDULED_UPDATE_RETRY_SEC
        from ops import dependency_update

        planned = self._plan()
        before = datetime.now(timezone.utc)
        with patch("api.routes_system.git_pull_update") as pull, patch("scheduling.scheduler_engine.get_active_jobs", return_value={"Global Model Training": 1.0}):
            scheduler_jobs.run_scheduled_dependency_update()
        pull.assert_not_called()
        retry = dependency_update.pending()
        assert retry["changes"] == self.CHANGES
        assert abs((retry["scheduled_for"] - before).total_seconds() - SCHEDULED_UPDATE_RETRY_SEC) < 30
        assert retry["scheduled_for"] != planned

    def test_idle_service_pulls_with_apply_now_and_runs_the_restart_tasks(self):
        from fastapi.responses import JSONResponse

        ran = []

        def fake_pull(tasks, apply_now=False):
            tasks.add_task(ran.append, "restart")
            return JSONResponse(content={"status": "success", "restarting": True, "message": "ok"})

        self._plan()
        with patch("api.routes_system.git_pull_update", side_effect=fake_pull) as pull, \
             patch("scheduling.scheduler_engine.get_active_jobs", return_value={}), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notified:
            scheduler_jobs.run_scheduled_dependency_update()
        assert pull.call_args.kwargs["apply_now"] is True
        assert ran == ["restart"]
        assert "restarting" in notified.call_args.args[1]

    def test_a_pull_that_does_not_restart_leaves_the_tasks_unrun_and_warns(self):
        from fastapi.responses import JSONResponse

        ran = []

        def fake_pull(tasks, apply_now=False):
            tasks.add_task(ran.append, "restart")
            return JSONResponse(content={"status": "success", "restarting": False, "message": "Already up to date."})

        self._plan()
        with patch("api.routes_system.git_pull_update", side_effect=fake_pull), \
             patch("scheduling.scheduler_engine.get_active_jobs", return_value={}), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notified:
            scheduler_jobs.run_scheduled_dependency_update()
        assert ran == []
        assert notified.call_args.args[0] == "Warning"

    def test_a_failed_pull_plans_the_update_again(self):
        from fastapi.responses import JSONResponse
        from ops import dependency_update

        self._plan()
        later = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=9)
        with patch("api.routes_system.git_pull_update", return_value=JSONResponse(status_code=500, content={"status": "error"})), \
             patch("scheduling.scheduler_engine.get_active_jobs", return_value={}), \
             patch("ops.dependency_update.plan_start", return_value=later), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notified:
            scheduler_jobs.run_scheduled_dependency_update()
        assert dependency_update.pending()["scheduled_for"] == later
        assert notified.call_args.args[0] == "Error"


def _marker_rows():
    from db.database import get_connection
    conn = get_connection()
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT scan_date, status FROM quant_scan_states WHERE scan_type = 'universe_routine'").fetchall()]
    finally:
        conn.close()


def _seed_marker(started: str, status: str = "IN_PROGRESS"):
    from db.database import get_connection
    conn = get_connection()
    conn.execute("DELETE FROM quant_scan_states WHERE scan_type = 'universe_routine'")
    conn.execute("INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) "
                 "VALUES (?, 'universe_routine', '', ?)", (started, status))
    conn.commit()
    conn.close()


def _universe_runs():
    from db.database import get_connection
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT started_at, status, error_detail FROM scheduler_run_history WHERE job_id = 'universe_routine_job'").fetchall()]
    finally:
        conn.close()


@pytest.fixture
def london(monkeypatch):
    from zoneinfo import ZoneInfo
    monkeypatch.setattr("time_engine.get_user_tz", lambda: ZoneInfo("Europe/London"))


class TestWeekendUniverseRoutineMarker:
    def _run(self, **overrides):
        with patch("scheduling.scheduler_jobs.update_market_universe"), \
             patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["AAPL"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan"), \
             patch("scheduling.scheduler_jobs.update_all_sentiment", **overrides), \
             patch("scheduling.scheduler_jobs.run_historical_backfill"), \
             patch("scheduling.scheduler_jobs.log_sched_notification"):
            scheduler_jobs.run_weekend_universe_routine()

    def test_marker_is_in_progress_while_running_and_cleared_on_finish(self):
        seen = []
        self._run(side_effect=lambda tickers: seen.append(_marker_rows()))
        assert [status for _, status in seen[0]] == ["IN_PROGRESS"]
        assert [status for _, status in _marker_rows()] == ["COMPLETED"]

    def test_marker_is_cleared_when_the_routine_fails(self):
        self._run(side_effect=RuntimeError("boom"))
        assert [status for _, status in _marker_rows()] == ["COMPLETED"]

    def test_resumed_run_keeps_the_original_start(self):
        _seed_marker("2026-12-12 04:00:00")
        self._run()
        assert _marker_rows() == [("2026-12-12 04:00:00", "COMPLETED")]


class TestResumeInterruptedWeekendUniverseRoutine:
    def _resume(self, now, running=False):
        with patch("scheduling.scheduler_jobs._threading.Thread") as thread, \
             patch("scheduling.scheduler_jobs.is_job_running", return_value=running), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
            result = scheduler_jobs.resume_interrupted_weekend_universe_routine(now)
        return result, thread, notify

    def test_no_marker_does_nothing(self, london):
        result, thread, _ = self._resume(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc))
        assert result is False
        thread.assert_not_called()

    def test_saturday_run_resumes_on_saturday_through_the_tracked_path(self, london):
        _seed_marker("2026-12-19 04:00:00")
        result, thread, notify = self._resume(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc))
        assert result is True
        kwargs = thread.call_args.kwargs
        assert kwargs["args"] == ("universe_routine_job", "scheduled", scheduler_jobs.run_weekend_universe_routine)
        thread.return_value.start.assert_called_once()
        assert notify.call_args.args[0] == "Info"
        assert [status for _, status in _marker_rows()] == ["IN_PROGRESS"]
        assert _universe_runs() == []

    def test_saturday_run_still_resumes_on_sunday_morning(self, london):
        _seed_marker("2026-12-19 04:00:00")
        result, _, _ = self._resume(datetime(2026, 12, 20, 17, 59, tzinfo=timezone.utc))
        assert result is True

    def test_sunday_after_cutoff_records_an_interrupted_run_and_clears_the_marker(self, london):
        _seed_marker("2026-12-19 04:00:00")
        result, thread, notify = self._resume(datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc))
        assert result is False
        thread.assert_not_called()
        assert notify.call_args.args[0] == "Warning"
        runs = _universe_runs()
        assert [(r["started_at"], r["status"]) for r in runs] == [("2026-12-19 04:00:00", "error")]
        assert "not resumed" in runs[0]["error_detail"]
        assert [status for _, status in _marker_rows()] == ["COMPLETED"]

    def test_marker_from_an_earlier_week_is_recorded_not_resumed(self, london):
        _seed_marker("2026-12-12 04:00:00")
        result, thread, _ = self._resume(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc))
        assert result is False
        thread.assert_not_called()
        assert len(_universe_runs()) == 1

    def test_weekday_start_is_never_resumed(self, london):
        _seed_marker("2026-12-18 10:00:00")
        result, thread, _ = self._resume(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
        assert result is False
        thread.assert_not_called()

    def test_no_resume_while_the_routine_is_running(self, london):
        _seed_marker("2026-12-19 04:00:00")
        result, thread, _ = self._resume(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc), running=True)
        assert result is False
        thread.assert_not_called()
        assert [status for _, status in _marker_rows()] == ["IN_PROGRESS"]
        assert _universe_runs() == []

    def test_completed_marker_does_nothing(self, london):
        _seed_marker("2026-12-19 04:00:00", status="COMPLETED")
        result, thread, _ = self._resume(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc))
        assert result is False
        thread.assert_not_called()


@pytest.mark.parametrize("error, expected", [
    (None, ("Success", "ETF Price Predictor #7 (post-close): actuals filled.")),
    (RuntimeError("boom"), ("Error", "ETF Price Predictor #7 (post-close) fill-actuals failed: boom")),
], ids=["success", "failure"])
def test_etf_fill_actuals_job_messages_name_the_predictor(error, expected):
    with patch("ml.etf_predictor_engine.fill_actuals_for_config", side_effect=error), \
            patch("scheduling.scheduler_jobs.log_sched_notification") as notify:
        scheduler_jobs.run_etf_predictor_fill_actuals_job(7)

    notify.assert_called_once_with(*expected)


@pytest.mark.parametrize("overdue_error", [None, RuntimeError("db down")])
def test_run_system_check_job_checks_overdue_providers_and_still_checks_the_config(overdue_error):
    with patch.object(scheduler_jobs, "check_overdue", side_effect=overdue_error) as overdue, \
         patch.object(scheduler_jobs, "run_system_checks", return_value=[]) as checks:
        scheduler_jobs.run_system_check_job()
    overdue.assert_called_once_with()
    checks.assert_called_once_with()


class TestRiskOrchestratorCriticalAlertGate:
    """The Heat Index alerts with the real dedup gate."""

    pytestmark = pytest.mark.restore_tables("alert_state", "system_notifications")

    @staticmethod
    def _row(**overrides):
        row = {
            "scope": "acct:777", "scope_label": "Test scope", "phi_score": 80.0, "raw_tier": "RED", "var_pct_of_equity": 3.2,
            "weighted_correlation": 0.8, "correlation_tier": "RED", "fund_contents_unknown": None,
        }
        return {**row, **overrides}

    @staticmethod
    def _fire(row):
        config = {"NOTIFICATIONS": {"RISK_ORCHESTRATOR_ALERTS": {"ENABLED": True}}}
        with patch("scheduling.scheduler_jobs.load_config", return_value=config), \
             patch("scheduling.scheduler_jobs.notify", return_value=True) as notify:
            scheduler_jobs._fire_risk_orchestrator_critical_alerts([row])
        return [c.args[1] for c in notify.call_args_list]

    def test_the_scans_own_red_fires_even_while_a_cooler_colour_would_not(self):
        assert self._fire(self._row(correlation_tier="YELLOW")) == ["PhiCritical"]

    def test_a_held_red_with_a_cooler_scan_is_silent(self):
        assert self._fire(self._row(raw_tier="YELLOW", tier="RED", correlation_tier="YELLOW")) == []

    def test_correlation_alert_is_silent_while_fund_contents_are_unknown(self):
        assert self._fire(self._row(fund_contents_unknown="FUND.L")) == ["PhiCritical"]

    def test_state_of_the_earlier_method_does_not_suppress_the_first_alert(self):
        orchestrator = scheduler_jobs.IntradayOrchestrator()
        conn = get_connection()
        try:
            orchestrator.record_alert_fired("PhiCritical", "acct:777", 80.0, "PHI_RED_acct:777", conn)
            orchestrator.record_alert_fired("CorrelationSpike", "acct:777", 0.99, "CORRELATION_SPIKE_acct:777", conn)
            conn.commit()
        finally:
            conn.close()
        assert self._fire(self._row()) == ["PhiCritical", "CorrelationSpike"]
        assert self._fire(self._row()) == []
