"""Data Source Check wiring: the job, its schedule and settings, Run Now, the log and disagreement routes, the log page, notification source and pruning."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from starlette.background import BackgroundTasks

from data_sources import check
from db import data_source_checks as checks
from db.database import get_connection
from notifications.notification_engine import NOTIFICATION_SOURCES
from ops import maintenance_engine
from scheduling import scheduler_engine, scheduler_jobs
from scheduling.scheduler_manifest import JOB_GRAPH, display_name_for_config_key

pytestmark = pytest.mark.restore_tables("data_source_checks", "data_source_check_runs", "alert_state", "system_notifications", "scheduler_run_log")

COUNTS = {"tickers": 3, "agree": 10, "disagree": 1, "not_compared": 2, "opened": 0, "closed": 0, "stale_snapshots": 0, "uk_failed": 0, "stopped": None}


def _add_run(checked_on, ticker="ZZA", verdict="disagree", field="price"):
    run_id = checks.start_run(checked_on + " 23:55:00", checked_on)
    checks.save_rows([(run_id, checked_on, ticker, "finviz", field, "2026-12-09", 100.0, 120.0, 0.1667, 0.005, verdict, 1)])
    checks.finish_run(run_id, checked_on + " 23:56:00", {**COUNTS, "tickers": 1})
    return run_id


class TestJob:
    def test_the_runner_reports_the_summary(self):
        with patch("data_sources.check.run_data_source_check", return_value=COUNTS), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
                patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_data_source_check_job()
        notify.assert_called_once_with("Success", check.summary(COUNTS))
        recorded.assert_called_once_with("data_source_check_job")

    def test_a_stopped_run_is_a_warning(self):
        stopped = {**COUNTS, "stopped": "both off"}
        with patch("data_sources.check.run_data_source_check", return_value=stopped), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
                patch("scheduling.scheduler_jobs.record_job_run"):
            scheduler_jobs.run_data_source_check_job()
        assert notify.call_args.args[0] == "Warning"

    def test_a_crash_is_an_error_and_still_records_the_run(self):
        with patch("data_sources.check.run_data_source_check", side_effect=RuntimeError("boom")), patch("scheduling.scheduler_jobs.log_sched_notification") as notify, \
                patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_data_source_check_job()
        notify.assert_called_once_with("Error", "Data Source Check failed: boom")
        recorded.assert_called_once_with("data_source_check_job")

    def test_the_manifest_names_the_job_once_and_declares_the_artifacts(self):
        node = JOB_GRAPH["data_source_check_job"]
        assert node["label"] == "Data Source Check" and node["produces"] == ["data_source_checks"]
        assert "data_source_checks" in JOB_GRAPH["maintenance_job"]["consumes"]
        assert display_name_for_config_key("DATA_SOURCE_CHECK") == "Data Source Check"

    def test_the_notification_source_is_a_data_quality_notice_without_an_alert_type(self):
        meta = NOTIFICATION_SOURCES[check.NOTIFICATION_SOURCE]
        assert meta["label"] == "Data Source Disagreement" and meta["job_id"] == "data_source_check_job" and "alert_type" not in meta


def _config(check_enabled):
    return {"SCHEDULING": {"DATA_SOURCE_CHECK": {"ENABLED": check_enabled, "TIME": "21:55"}}}


class TestScheduling:
    @pytest.mark.parametrize("enabled, unavailable, registered", [(True, None, True), (True, "both off", False), (False, None, False)])
    def test_registered_only_while_enabled_and_a_source_is_on(self, enabled, unavailable, registered):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=_config(enabled)), patch("data_sources.check.unavailable", return_value=unavailable):
                scheduler_engine.reload_scheduler()
                job = scheduler_engine.scheduler.get_job("data_source_check_job")
            assert (job is not None) is registered
            if job:
                fields = {f.name: str(f) for f in job.trigger.fields}
                assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "21", "55")
        finally:
            scheduler_engine.reload_scheduler()


class TestSettingsAndRunNow:
    def test_settings_save_round_trips_the_block(self, client, step_up_headers):
        import config as _config
        block = {"ENABLED": False, "TIME": "22:15"}
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_CHECK": block}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["SCHEDULING"]["DATA_SOURCE_CHECK"] == block

    @pytest.mark.parametrize("time_value", ["7am", "25:00"])
    def test_a_bad_time_is_refused(self, client, step_up_headers, time_value):
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_CHECK": {"TIME": time_value}}}, headers=step_up_headers)
        assert resp.status_code == 422

    def test_run_now_is_busy_while_the_job_runs(self, client):
        with patch("scheduling.scheduler_engine.is_job_running", return_value=True), patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/check/run")
        assert resp.status_code == 409 and resp.json()["status"] == "busy"
        add_task.assert_not_called()

    def test_run_now_is_refused_while_both_sources_are_off(self, client):
        with patch("data_sources.check.unavailable", return_value="finviz and LSE Data are both switched off"), patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/check/run")
        assert resp.status_code == 409 and resp.json()["message"] == "finviz and LSE Data are both switched off."
        add_task.assert_not_called()

    def test_run_now_queues_the_job(self, client):
        with patch("data_sources.check.unavailable", return_value=None), patch.object(BackgroundTasks, "add_task") as add_task:
            resp = client.post("/api/data-sources/check/run")
        assert resp.status_code == 200 and resp.json()["status"] == "success"
        assert add_task.call_args.args[1:] == ("data_source_check_job", scheduler_jobs.run_data_source_check_job)

    def test_the_settings_page_renders_the_check_controls_and_the_diagnostics_table(self, client):
        html = client.get("/settings").text
        for needle in ("DATA_SOURCE_CHECK_ENABLED", "DATA_SOURCE_CHECK_TIME", "data-source-check-run", "diag-data-source-disagreements-body", "/data-sources/check-log"):
            assert needle in html


class TestLogAndPage:
    def test_the_page_renders(self, client):
        resp = client.get("/data-sources/check-log")
        assert resp.status_code == 200 and "Data Source Check Log" in resp.text and "LSE Data" in resp.text

    def test_the_log_filters_rows_and_lists_the_runs(self, client):
        first = _add_run("2026-12-08", ticker="ZZA", verdict="agree")
        second = _add_run("2026-12-09", ticker="ZZB", verdict="disagree")
        body = client.get("/api/data-sources/check/log").json()
        assert body["status"] == "success" and [r["run_id"] for r in body["rows"]] == [second, first]
        assert body["rows"][0]["field_label"] == "Price" and [r["run_id"] for r in body["runs"]] == [second, first]
        assert [r["ticker"] for r in client.get("/api/data-sources/check/log?ticker=ZZA").json()["rows"]] == ["ZZA"]
        assert [r["run_id"] for r in client.get(f"/api/data-sources/check/log?run_id={first}").json()["rows"]] == [first]
        assert [r["ticker"] for r in client.get("/api/data-sources/check/log?verdict=disagree&source=finviz&field=price").json()["rows"]] == ["ZZB"]
        assert client.get("/api/data-sources/check/log?field=beta").json()["rows"] == []

    @pytest.mark.parametrize("query", ["verdict=maybe", "source=nosuch", "run_id=abc", "ticker=" + "A" * 65, "field="])
    def test_an_invalid_filter_is_refused(self, client, query):
        assert client.get("/api/data-sources/check/log?" + query).status_code == 422

    def test_the_disagreements_route_lists_only_open_ones(self, client):
        _add_run("2026-12-09", ticker="ZZA")
        _add_run("2026-12-10", ticker="ZZB")
        assert client.get("/api/data-sources/check/disagreements").json()["rows"] == []
        checks.update_ledger(check.NOTIFICATION_SOURCE, ["finviz:ZZB:price"], [], [], "2026-12-10 23:56:00", "2026-12-10")
        rows = client.get("/api/data-sources/check/disagreements").json()["rows"]
        assert [(r["ticker"], r["field_label"], r["opened_at"]) for r in rows] == [("ZZB", "Price", "2026-12-10 23:56:00")]


class TestPruning:
    def test_old_rows_and_runs_are_removed_and_newer_ones_kept(self):
        old = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%d")
        recent = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
        old_run, new_run = _add_run(old, ticker="ZZOLD"), _add_run(recent, ticker="ZZNEW")
        maintenance_engine.MaintenanceEngine().prune_data_source_checks()
        assert [r["ticker"] for r in checks.check_log()] == ["ZZNEW"]
        assert [r["run_id"] for r in checks.recent_runs()] == [new_run] and old_run != new_run

    def test_the_maintenance_run_includes_the_prune(self):
        engine = maintenance_engine.MaintenanceEngine()
        with patch.object(maintenance_engine.MaintenanceEngine, "prune_data_source_checks") as prune:
            for name in ("ensure_pension_benchmarks_on_watchlist", "prune_database_logs", "prune_scheduler_run_history", "prune_mcp_audit_log", "prune_mcp_problem_log",
                         "prune_mcp_write_log", "prune_change_history", "prune_nextcloud_talk_stats", "prune_fundamentals_refresh_runs", "prune_pulse_cache",
                         "garbage_collect_files", "enforce_ghostfolio_disabled", "vacuum_database", "log_notification"):
                setattr(engine, name, lambda: None)
            engine.run()
        prune.assert_called_once_with()
