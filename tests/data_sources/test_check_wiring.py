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
    @pytest.mark.parametrize("time, days", [("23:55", "mon-fri"), ("12:00", "mon-fri"), ("11:59", "tue-sat"), ("00:15", "tue-sat")])
    def test_a_time_after_midnight_runs_the_day_after_each_trading_day(self, time, days):
        config = {"SCHEDULING": {"DATA_SOURCE_CHECK": {"ENABLED": True, "TIME": time}}}
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=config), patch("data_sources.check.unavailable", return_value=None):
                scheduler_engine.reload_scheduler()
                fields = {f.name: str(f) for f in scheduler_engine.scheduler.get_job("data_source_check_job").trigger.fields}
            assert fields["day_of_week"] == days
        finally:
            scheduler_engine.reload_scheduler()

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


def _chain_config(after_collector, collector_enabled=True, finviz_enabled=True, check_enabled=True):
    return {"SCHEDULING": {"DATA_SOURCE_COLLECTOR": {"ENABLED": collector_enabled, "TIME": "21:45"},
                           "DATA_SOURCE_CHECK": {"ENABLED": check_enabled, "TIME": "21:55", "AFTER_COLLECTOR": after_collector}},
            "DATA_SOURCES": {"finviz": {"enabled": finviz_enabled}}}


class TestAfterCollector:
    def test_the_default_is_on(self):
        import config as _config
        assert _config.DEFAULT_CONFIG["SCHEDULING"]["DATA_SOURCE_CHECK"]["AFTER_COLLECTOR"] is True

    def test_the_default_config_own_time(self):
        import config as _config
        assert _config.DEFAULT_CONFIG["SCHEDULING"]["DATA_SOURCE_CHECK"]["TIME"] == "23:55"

    def test_without_a_time_the_check_runs_at_the_default_time(self):
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value={"SCHEDULING": {"DATA_SOURCE_CHECK": {"ENABLED": True}}}), patch("data_sources.check.unavailable", return_value=None):
                scheduler_engine.reload_scheduler()
                fields = {f.name: str(f) for f in scheduler_engine.scheduler.get_job("data_source_check_job").trigger.fields}
            assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "23", "55")
        finally:
            scheduler_engine.reload_scheduler()

    @pytest.mark.parametrize("after, finviz_on, collector_on, unavailable, check_cron", [
        (True, True, True, None, False),
        (True, False, True, None, True),
        (True, True, False, None, True),
        (True, False, True, "finviz and LSE Data are both switched off", False),
        (False, True, True, None, True),
    ])
    def test_the_check_has_its_own_cron_unless_it_follows_a_scheduled_collector(self, after, finviz_on, collector_on, unavailable, check_cron):
        cfg = _chain_config(after, collector_enabled=collector_on, finviz_enabled=finviz_on)
        try:
            with patch("scheduling.scheduler_engine.load_config", return_value=cfg), patch("data_sources.check.unavailable", return_value=unavailable):
                scheduler_engine.reload_scheduler()
                job = scheduler_engine.scheduler.get_job("data_source_check_job")
                collector_job = scheduler_engine.scheduler.get_job("data_source_collector_job")
            assert (job is not None) is check_cron
            assert (collector_job is not None) is (finviz_on and collector_on)
            if job:
                fields = {f.name: str(f) for f in job.trigger.fields}
                assert (fields["hour"], fields["minute"]) == ("21", "55")
        finally:
            scheduler_engine.reload_scheduler()

    @pytest.mark.parametrize("counts_update, chained", [
        ({"ran": True, "tickers": 3, "stored": 3}, True),
        ({"ran": True, "tickers": 0}, True),
        ({"ran": True, "tickers": 0, "finviz_off": "Finviz is switched off", "lsedata_tickers": 2}, True),
        ({"tickers": 0, "stopped": "Finviz is switched off, and LSE Data is switched off"}, False),
        ({"ran": True, "tickers": 2, "stopped": "Finviz refused requests and is cooling down"}, True),
    ])
    def test_the_collector_queues_the_check_only_when_it_ran(self, counts_update, chained):
        from data_sources import collector
        counts = {**collector.empty_counts(), **counts_update}
        with patch("scheduling.scheduler_jobs.run_child_job", return_value=counts), patch("scheduling.scheduler_jobs.log_sched_notification"), \
             patch("scheduling.scheduler_jobs.record_job_run"), patch("scheduling.scheduler_jobs.chain_after_run") as chain:
            scheduler_jobs.run_data_source_collector_job()
        if chained:
            chain.assert_called_once_with(scheduler_jobs._run_chained_data_source_check)
        else:
            chain.assert_not_called()

    def test_a_collector_crash_does_not_queue_the_check(self):
        with patch("scheduling.scheduler_jobs.run_child_job", side_effect=RuntimeError("boom")), patch("scheduling.scheduler_jobs.log_sched_notification"), \
             patch("scheduling.scheduler_jobs.record_job_run"), patch("scheduling.scheduler_jobs.chain_after_run") as chain:
            scheduler_jobs.run_data_source_collector_job()
        chain.assert_not_called()

    @pytest.mark.parametrize("check_enabled, after, running, runs", [
        (True, True, False, True), (False, True, False, False), (True, False, False, False), (True, True, True, False),
    ])
    def test_the_chained_runner_respects_both_switches_and_a_running_check(self, check_enabled, after, running, runs):
        cfg = _chain_config(after, check_enabled=check_enabled)
        with patch("scheduling.scheduler_jobs.load_config", return_value=cfg), patch("scheduling.scheduler_jobs.is_job_running", return_value=running), \
             patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            scheduler_jobs._run_chained_data_source_check("scheduled")
        if runs:
            tracked.assert_called_once_with("data_source_check_job", "scheduled", scheduler_jobs.run_data_source_check_job)
        else:
            tracked.assert_not_called()

    def test_a_collector_run_now_does_not_chain_a_check_that_keeps_its_own_time(self):
        """Collector schedule off but finviz on: the check has its own cron, so a collector Run Now must not add a second check run."""
        cfg = _chain_config(True, collector_enabled=False)
        with patch("scheduling.scheduler_jobs.load_config", return_value=cfg), patch("scheduling.scheduler_jobs.is_job_running", return_value=False), \
             patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            scheduler_jobs._run_chained_data_source_check("manual")
        tracked.assert_not_called()

    def test_the_workflow_node_is_chained_only_while_it_follows_a_scheduled_collector(self):
        from scheduling.scheduler_monitor import build_workflow_graph
        def node(cfg):
            with patch("config.load_config", return_value=cfg):
                return next(n for n in build_workflow_graph()["nodes"] if n["id"] == "data_source_check_job")
        chained = node(_chain_config(True))
        assert chained["chained_from"] == "data_source_collector_job" and chained["enabled"] is True and chained["schedule"] is None
        fallback = node(_chain_config(True, finviz_enabled=False))
        assert "chained_from" not in fallback
        assert "chained_from" not in node(_chain_config(False))


class TestSettingsAndRunNow:
    def test_settings_save_round_trips_the_block(self, client, step_up_headers):
        import config as _config
        block = {"ENABLED": False, "AFTER_COLLECTOR": False, "TIME": "22:15"}
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_CHECK": block}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["SCHEDULING"]["DATA_SOURCE_CHECK"] == block

    @pytest.mark.parametrize("after", [True, False])
    def test_after_collector_round_trips(self, client, step_up_headers, after):
        import config as _config
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_CHECK": {"AFTER_COLLECTOR": after}}}, headers=step_up_headers)
        assert resp.status_code == 200, resp.text
        assert _config.load_config()["SCHEDULING"]["DATA_SOURCE_CHECK"]["AFTER_COLLECTOR"] is after

    def test_a_non_bool_after_collector_is_refused(self, client, step_up_headers):
        resp = client.post("/api/settings", json={"SCHEDULING": {"DATA_SOURCE_CHECK": {"AFTER_COLLECTOR": "maybe"}}}, headers=step_up_headers)
        assert resp.status_code == 422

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
        for needle in ("DATA_SOURCE_CHECK_ENABLED", "DATA_SOURCE_CHECK_TIME", "DATA_SOURCE_CHECK_AFTER_COLLECTOR", "Run after Data Source Collector", "data-source-check-run", "diag-data-source-disagreements-body", "/data-sources/check-log"):
            assert needle in html


class TestLogAndPage:
    def test_the_page_renders(self, client):
        resp = client.get("/data-sources/check-log")
        assert resp.status_code == 200 and "Data Source Check Log" in resp.text and "LSE Data" in resp.text
        assert resp.text.count(">Daily close<") == 1 and ">Daily close (London)<" in resp.text

    def test_the_log_filters_rows_and_lists_the_runs(self, client):
        first = _add_run("2026-12-08", ticker="ZZA", verdict="agree")
        second = _add_run("2026-12-09", ticker="ZZB", verdict="disagree")
        body = client.get("/api/data-sources/check/log").json()
        assert body["status"] == "success" and [r["run_id"] for r in body["rows"]] == [second, first]
        assert body["rows"][0]["field_label"] == "Daily close" and [r["run_id"] for r in body["runs"]] == [second, first]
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
        assert [(r["ticker"], r["field_label"], r["opened_at"]) for r in rows] == [("ZZB", "Daily close", "2026-12-10 23:56:00")]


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
