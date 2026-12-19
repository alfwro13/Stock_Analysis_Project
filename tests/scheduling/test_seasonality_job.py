"""Seasonal Windows job: long-history download, statistics rows, notifications, registration and the extended-history writer."""
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import daily_history_writer
from constants import SEASONAL_INDICES
from db.database import get_connection
from markets import seasonality_engine as eng
from scheduling import scheduler_engine as sched
from scheduling import scheduler_jobs
from scheduling.scheduler_manifest import JOB_GRAPH, display_name_for_config_key

pytestmark = pytest.mark.restore_tables("seasonal_window_stats", "seasonal_window_years", "seasonal_window_paths",
                                        "scheduler_run_log", "system_notifications")


def frame(seed, start="1990-01-01", end="2020-03-31"):
    dates = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(dates))))
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Volume": 1_000_000.0}, index=dates)


def answers(tickers=SEASONAL_INDICES):
    return {t: frame(i) for i, t in enumerate(tickers)}


@pytest.fixture
def history_dir(tmp_path, monkeypatch, offline_yahoo):
    monkeypatch.setattr(eng, "SEASONAL_HISTORY_DIR", tmp_path)
    return tmp_path


def run_job(frames=None, raises=None):
    kwargs = {"side_effect": raises} if raises else {"return_value": frames}
    with patch("daily_history_writer.yahoo_engine.get_price_history", **kwargs) as fetch, \
         patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run") as recorded:
        scheduler_jobs.run_seasonality_job()
    return fetch, notify, recorded


def stat_rows():
    conn = get_connection()
    try:
        return conn.execute("SELECT index_ticker, window_id, badge FROM seasonal_window_stats ORDER BY 1, 2").fetchall()
    finally:
        conn.close()


class TestRunSeasonalityJob:
    def test_a_run_downloads_stores_history_and_statistics_and_notifies_success(self, history_dir):
        fetch, notify, recorded = run_job(answers())
        assert fetch.call_args.args[0] == list(SEASONAL_INDICES)
        assert fetch.call_args.kwargs["period"] == "max" and fetch.call_args.kwargs["interval"] == "1d"
        assert sorted(p.name for p in history_dir.glob("*.parquet")) == sorted(f"{t}.parquet" for t in SEASONAL_INDICES)
        assert {r[0] for r in stat_rows()} == set(SEASONAL_INDICES)
        recorded.assert_called_once_with("seasonality_job")
        assert notify.call_count == 1 and notify.call_args.args[0] == "Success"
        assert "Seasonal Windows complete" in notify.call_args.args[1]

    def test_an_index_with_no_answer_keeps_its_stored_file_and_rows_and_warns(self, history_dir):
        run_job(answers())
        before = {p.name: p.read_bytes() for p in history_dir.glob("*.parquet")}
        rows_before = stat_rows()
        _, notify, recorded = run_job({t: f for t, f in answers().items() if t != "^NDX"})
        assert {p.name: p.read_bytes() for p in history_dir.glob("*.parquet")}["^NDX.parquet"] == before["^NDX.parquet"]
        assert stat_rows() == rows_before
        assert notify.call_args.args[0] == "Warning" and "^NDX" in notify.call_args.args[1]
        recorded.assert_called_once_with("seasonality_job")

    @pytest.mark.parametrize("failure", [{"frames": {}}, {"raises": RuntimeError("Yahoo is down")}], ids=["empty answer", "exception"])
    def test_a_failed_download_keeps_stored_files_and_rows_and_warns(self, history_dir, failure):
        run_job(answers())
        before = {p.name: p.read_bytes() for p in history_dir.glob("*.parquet")}
        rows_before = stat_rows()
        _, notify, recorded = run_job(**failure)
        assert {p.name: p.read_bytes() for p in history_dir.glob("*.parquet")} == before
        assert stat_rows() == rows_before
        assert notify.call_args.args[0] == "Warning" and "not refreshed" in notify.call_args.args[1]
        recorded.assert_called_once_with("seasonality_job")

    def test_a_first_run_with_no_answer_stores_nothing_and_warns_about_missing_indices(self, history_dir):
        _, notify, _ = run_job({})
        assert stat_rows() == [] and list(history_dir.glob("*.parquet")) == []
        assert notify.call_args.args[0] == "Warning" and "No history for" in notify.call_args.args[1]

    def test_a_crash_is_an_error_notification_and_still_recorded(self, history_dir):
        with patch("markets.seasonality_engine.run_seasonality", side_effect=RuntimeError("boom")), \
             patch("scheduling.scheduler_jobs.log_sched_notification") as notify, patch("scheduling.scheduler_jobs.record_job_run") as recorded:
            scheduler_jobs.run_seasonality_job()
        notify.assert_called_once_with("Error", "Seasonal Windows failed: boom")
        recorded.assert_called_once_with("seasonality_job")


class TestWriteExtendedHistory:
    def test_a_ticker_with_an_unsafe_file_name_counts_as_failed_and_writes_nothing(self, tmp_path, offline_yahoo):
        with patch("daily_history_writer.yahoo_engine.get_price_history", return_value={"../evil": frame(1), "^GSPC": frame(2)}):
            prepared, failed = daily_history_writer.write_extended_history(["../evil", "^GSPC"], "max", tmp_path)
        assert prepared == ["^GSPC"] and failed == ["../evil"]
        assert [p.name for p in tmp_path.iterdir()] == ["^GSPC.parquet"]

    def test_timezone_aware_bars_are_stored_naive(self, tmp_path, offline_yahoo):
        df = frame(1, "2019-01-01", "2020-03-31")
        df.index = df.index.tz_localize("America/New_York")
        with patch("daily_history_writer.yahoo_engine.get_price_history", return_value={"^GSPC": df}):
            daily_history_writer.write_extended_history(["^GSPC"], "max", tmp_path)
        assert pd.read_parquet(tmp_path / "^GSPC.parquet").index.tz is None

    def test_the_unsafe_ticker_has_no_history_path(self):
        assert eng.history_path("../evil") is None


class TestRegistration:
    def test_the_job_is_registered_with_its_canonical_label(self):
        sched.reload_scheduler()
        job = sched.scheduler.get_job("seasonality_job")
        assert job is not None
        from config import load_config
        configured_day = load_config()["SCHEDULING"]["SEASONALITY"]["DAYS"][0]
        assert f"day_of_week='{configured_day}'" in str(job.trigger)
        node = next(n for n in sched.build_workflow_graph()["nodes"] if n["id"] == "seasonality_job")
        assert node["label"] == "Seasonal Windows"
        assert JOB_GRAPH["seasonality_job"]["label"] == "Seasonal Windows"
        assert display_name_for_config_key("SEASONALITY") == "Seasonal Windows"

    def test_the_seasonal_calendar_page_is_a_manual_node(self):
        assert JOB_GRAPH["seasonal_calendar_source"]["label"] == "Seasonal Calendar"

    def test_a_disabled_job_is_not_scheduled(self):
        cfg = {"SCHEDULING": {"SEASONALITY": {"ENABLED": False, "DAYS": ["sun"], "TIME": "07:30"}}}
        with patch("scheduling.scheduler_engine.load_config", return_value=cfg):
            sched.reload_scheduler()
            assert sched.scheduler.get_job("seasonality_job") is None
        sched.reload_scheduler()
