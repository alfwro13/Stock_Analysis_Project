"""Tests for scheduling.scheduler_engine pure-function helpers and DB utilities."""
import ast
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from db import database as _db_module
from scheduling.scheduler_engine import (
    _build_contagion_feed_text,
    _build_contagion_message,
    log_sched_notification,
    record_job_run,
    get_all_job_last_runs,
    get_job_run_history,
    get_active_job_average_durations,
    _record_job_duration,
    run_manual_job,
    resume_interrupted_scans,
    _mark_job_started,
    _mark_job_done,
    get_active_jobs,
    is_job_running,
    _with_job_source,
)
from scheduling import scheduler_engine as _sched_module


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_tables():
    """Wipe scheduler-related rows before each test."""
    conn = _db_module.get_connection()
    conn.execute("DELETE FROM system_notifications")
    conn.execute("DELETE FROM scheduler_run_log")
    conn.execute("DELETE FROM scheduler_run_history")
    conn.execute("DELETE FROM quant_scan_states")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# _build_contagion_feed_text
# ---------------------------------------------------------------------------

class TestBuildContagionFeedText:
    def _event(self, n_leaders=1, n_etfs=0, vol_spikes=None, severity=0.5):
        leaders = [{"ticker": f"NVDA{i}", "intraday_pct": -4.5 - i} for i in range(n_leaders)]
        etfs = [{"ticker": f"SMH{i}", "intraday_pct": -2.1} for i in range(n_etfs)]
        return {
            "leader_shocks": leaders,
            "etf_hits": etfs,
            "volume_spikes": vol_spikes or [],
            "severity_score": severity,
        }

    def test_singular_leader_no_s(self):
        text = _build_contagion_feed_text(self._event(n_leaders=1))
        assert "1 leader down" in text

    def test_plural_leaders_with_s(self):
        text = _build_contagion_feed_text(self._event(n_leaders=3))
        assert "3 leaders down" in text

    def test_volume_spike_marker_present(self):
        event = self._event(n_leaders=1, vol_spikes=["NVDA0"])
        text = _build_contagion_feed_text(event)
        assert "⚡" in text

    def test_no_volume_spike_no_marker(self):
        text = _build_contagion_feed_text(self._event(n_leaders=1))
        assert "⚡" not in text

    def test_etf_section_absent_when_empty(self):
        text = _build_contagion_feed_text(self._event(n_leaders=1, n_etfs=0))
        assert "ETFs:" not in text

    def test_etf_section_present_when_provided(self):
        text = _build_contagion_feed_text(self._event(n_leaders=1, n_etfs=2))
        assert "ETFs:" in text

    def test_severity_formatted_as_percent(self):
        text = _build_contagion_feed_text(self._event(severity=0.75))
        assert "75%" in text

    def test_returns_string(self):
        assert isinstance(_build_contagion_feed_text(self._event()), str)


# ---------------------------------------------------------------------------
# _build_contagion_message
# ---------------------------------------------------------------------------

class TestBuildContagionMessage:
    def _event(self, vol_spike=False):
        return {
            "leader_shocks": [{"ticker": "NVDA", "intraday_pct": -5.0}],
            "etf_hits": [{"ticker": "SMH", "intraday_pct": -2.5}],
            "volume_spikes": ["NVDA"] if vol_spike else [],
        }

    def test_volume_spike_annotation_present(self):
        msg = _build_contagion_message(self._event(vol_spike=True), {})
        assert "volume spike" in msg

    def test_no_volume_spike_no_annotation(self):
        msg = _build_contagion_message(self._event(vol_spike=False), {})
        assert "volume spike" not in msg

    def test_etf_section_present(self):
        msg = _build_contagion_message(self._event(), {})
        assert "ETF Contagion" in msg

    def test_leader_ticker_in_output(self):
        msg = _build_contagion_message(self._event(), {})
        assert "NVDA" in msg

    def test_returns_string(self):
        assert isinstance(_build_contagion_message(self._event(), {}), str)


# ---------------------------------------------------------------------------
# log_sched_notification / record_job_run / get_all_job_last_runs
# ---------------------------------------------------------------------------

class TestDbHelpers:
    def test_log_sched_notification_inserts_row(self):
        log_sched_notification("TestType", "Hello world")
        conn = _db_module.get_connection()
        row = conn.execute(
            "SELECT message_type, message_text FROM system_notifications LIMIT 1"
        ).fetchone()
        conn.close()
        assert row["message_type"] == "TestType"
        assert row["message_text"] == "Hello world"

    def test_record_job_run_inserts_row(self):
        record_job_run("test_job")
        conn = _db_module.get_connection()
        row = conn.execute(
            "SELECT job_id, last_run FROM scheduler_run_log WHERE job_id = 'test_job'"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["job_id"] == "test_job"

    def test_record_job_run_upserts_on_conflict(self):
        record_job_run("test_job")
        record_job_run("test_job")
        conn = _db_module.get_connection()
        count = conn.execute(
            "SELECT COUNT(*) FROM scheduler_run_log WHERE job_id = 'test_job'"
        ).fetchone()[0]
        conn.close()
        assert count == 1

    def test_get_all_job_last_runs_returns_dict(self):
        record_job_run("job_a")
        record_job_run("job_b")
        result = get_all_job_last_runs()
        assert isinstance(result, dict)
        assert "job_a" in result
        assert "job_b" in result

    def test_get_all_job_last_runs_empty_db(self):
        result = get_all_job_last_runs()
        assert result == {}


# ---------------------------------------------------------------------------
# Active-jobs tracking: _mark_job_started / _mark_job_done / get_active_jobs
# ---------------------------------------------------------------------------

class TestActiveJobsTracking:
    def setup_method(self):
        """Reset the shared _active_jobs dict before each test."""
        with _sched_module._active_jobs_lock:
            _sched_module._active_jobs.clear()

    def test_mark_job_started_adds_entry(self):
        _mark_job_started("my_job")
        jobs = get_active_jobs()
        assert "my_job" in jobs

    def test_mark_job_started_stores_utc_iso_timestamp(self):
        _mark_job_started("ts_job")
        ts = get_active_jobs()["ts_job"]
        # Must parse as a valid ISO datetime string (no timezone suffix — stored as naive UTC)
        from datetime import datetime
        parsed = datetime.fromisoformat(ts)
        assert parsed.year >= 2024

    def test_mark_job_done_removes_entry(self):
        _mark_job_started("remove_me")
        _mark_job_done("remove_me")
        assert "remove_me" not in get_active_jobs()

    def test_mark_job_done_on_missing_key_does_not_raise(self):
        _mark_job_done("never_started")  # must not raise

    def test_get_active_jobs_returns_snapshot_copy(self):
        _mark_job_started("snap_job")
        snapshot = get_active_jobs()
        # Mutating the returned dict must not affect internal state
        snapshot["snap_job"] = "tampered"
        assert get_active_jobs()["snap_job"] != "tampered"

    def test_multiple_jobs_tracked_independently(self):
        _mark_job_started("job_a")
        _mark_job_started("job_b")
        _mark_job_done("job_a")
        jobs = get_active_jobs()
        assert "job_a" not in jobs
        assert "job_b" in jobs

    def test_get_active_jobs_empty_when_no_jobs_running(self):
        assert get_active_jobs() == {}


class TestSchedulerQuiesced:
    def setup_method(self):
        self._reset()

    def teardown_method(self):
        self._reset()

    @staticmethod
    def _reset():
        with _sched_module._active_jobs_lock:
            _sched_module._active_jobs.clear()
            _sched_module._running_job_runs.clear()
            _sched_module._running_job_since.clear()
            _sched_module._restore_in_progress = False
            _sched_module._pending_restarts = 0

    @pytest.fixture
    def live_scheduler(self):
        from apscheduler.schedulers.background import BackgroundScheduler
        sched = BackgroundScheduler()
        sched.start()
        with patch.object(_sched_module, "scheduler", sched):
            yield sched
        if sched.running:
            sched.shutdown(wait=False)

    def test_firing_is_paused_inside_the_block_and_resumed_after(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING
        with _sched_module.scheduler_quiesced() as running:
            assert live_scheduler.state == STATE_PAUSED
            assert running == {}
        assert live_scheduler.state == STATE_RUNNING

    def test_a_refused_claim_touches_nothing(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_RUNNING
        _mark_job_started("Busy Job")
        with _sched_module.scheduler_quiesced() as running:
            assert list(running) == ["Busy Job"]
            assert live_scheduler.state == STATE_RUNNING
            assert not _sched_module.restore_in_progress()
        assert live_scheduler.state == STATE_RUNNING

    def test_resumes_when_the_block_raises(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_RUNNING
        with pytest.raises(KeyError):
            with _sched_module.scheduler_quiesced():
                raise KeyError("boom")
        assert live_scheduler.state == STATE_RUNNING

    def test_does_not_resume_a_scheduler_that_was_already_paused(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_PAUSED
        live_scheduler.pause()
        with _sched_module.scheduler_quiesced():
            pass
        assert live_scheduler.state == STATE_PAUSED

    def test_a_scheduler_shut_down_inside_the_block_is_not_resumed(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_STOPPED
        with _sched_module.scheduler_quiesced():
            live_scheduler.shutdown(wait=False)
        assert live_scheduler.state == STATE_STOPPED

    def test_a_stopped_scheduler_still_reports_the_running_jobs(self):
        from apscheduler.schedulers.background import BackgroundScheduler
        _mark_job_started("Busy Job")
        with patch.object(_sched_module, "scheduler", BackgroundScheduler()):
            with _sched_module.scheduler_quiesced() as running:
                assert list(running) == ["Busy Job"]

    def test_restore_in_progress_is_set_only_inside_the_block(self, live_scheduler):
        assert not _sched_module.restore_in_progress()
        with _sched_module.scheduler_quiesced() as running:
            assert running == {}
            assert _sched_module.restore_in_progress()
        assert not _sched_module.restore_in_progress()

    def test_restore_in_progress_is_cleared_when_the_block_raises(self, live_scheduler):
        with pytest.raises(KeyError):
            with _sched_module.scheduler_quiesced():
                raise KeyError("boom")
        assert not _sched_module.restore_in_progress()

    def test_a_second_restore_is_refused_and_leaves_the_first_in_place(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_PAUSED
        with _sched_module.scheduler_quiesced():
            with _sched_module.scheduler_quiesced() as running:
                assert list(running) == [_sched_module.RESTORE_ACTIVITY_NAME]
            assert _sched_module.restore_in_progress()
            assert live_scheduler.state == STATE_PAUSED
        assert not _sched_module.restore_in_progress()

    def test_a_queued_restart_blocks_the_claim_and_touches_nothing(self, live_scheduler):
        from apscheduler.schedulers.base import STATE_RUNNING
        assert _sched_module.claim_restart()
        with _sched_module.scheduler_quiesced() as running:
            assert list(running) == [_sched_module.RESTART_ACTIVITY_NAME]
            assert not _sched_module.restore_in_progress()
            assert live_scheduler.state == STATE_RUNNING
        _sched_module.release_restart()
        with _sched_module.scheduler_quiesced() as running:
            assert running == {}

    def test_a_restart_cannot_be_claimed_during_a_restore(self, live_scheduler):
        with _sched_module.scheduler_quiesced():
            assert not _sched_module.claim_restart()
        assert _sched_module.claim_restart()

    def test_every_queued_restart_must_be_released(self, live_scheduler):
        assert _sched_module.claim_restart() and _sched_module.claim_restart()
        _sched_module.release_restart()
        with _sched_module.scheduler_quiesced() as running:
            assert list(running) == [_sched_module.RESTART_ACTIVITY_NAME]
        _sched_module.release_restart()
        _sched_module.release_restart()
        with _sched_module.scheduler_quiesced() as running:
            assert running == {}

    def test_a_held_mcp_write_claim_refuses_the_restore_until_it_ends(self, live_scheduler):
        with _sched_module.mcp_write_claim() as claimed:
            assert claimed
            with _sched_module.scheduler_quiesced() as running:
                assert list(running) == [_sched_module.MCP_WRITE_ACTIVITY_NAME]
                assert not _sched_module.restore_in_progress()
        with _sched_module.scheduler_quiesced() as running:
            assert running == {}

    def test_the_mcp_write_claim_holds_nothing_while_a_restore_runs(self, live_scheduler):
        with _sched_module.scheduler_quiesced():
            with _sched_module.mcp_write_claim() as claimed:
                assert claimed is False
                assert _sched_module._mcp_writes == 0
        assert _sched_module._mcp_writes == 0

    def test_a_job_run_that_has_not_reached_the_active_list_blocks_the_claim(self, live_scheduler):
        with _sched_module._active_jobs_lock:
            _sched_module._running_job_runs["backup_job"] = 1
        with _sched_module.scheduler_quiesced() as running:
            assert list(running) == [_sched_module.job_label("backup_job")]
            assert not _sched_module.restore_in_progress()

    def test_manual_and_scheduled_runs_are_skipped_while_restoring(self, live_scheduler):
        ran = []
        with _sched_module.scheduler_quiesced():
            assert run_manual_job("restore_guard_job", lambda: ran.append("manual")) is None
            assert _sched_module._run_tracked_job("restore_guard_job", "scheduled", lambda: ran.append("scheduled")) is None
            assert not is_job_running("restore_guard_job")
        assert ran == []
        assert run_manual_job("restore_guard_job", lambda: "ran") == "ran"


def _record_runs(job_id, durations, status="success", first_minute=0):
    for offset, duration in enumerate(durations):
        started = f"2026-01-01 10:{first_minute + offset:02d}:00"
        _record_job_duration(job_id, started, started, duration, status, "scheduled")


class TestAverageDuration:
    def test_average_is_plain_mean_of_successful_runs(self):
        _record_runs("avg_job", [10.0, 20.0, 60.0])
        assert get_all_job_last_runs()["avg_job"]["avg_duration_sec"] == pytest.approx(30.0)

    def test_failed_runs_do_not_move_the_average(self):
        _record_runs("avg_err_job", [10.0, 30.0])
        _record_runs("avg_err_job", [1.0], status="error", first_minute=10)
        runs = get_all_job_last_runs()["avg_err_job"]
        assert runs["avg_duration_sec"] == pytest.approx(20.0)
        assert runs["last_status"] == "error"

    def test_job_that_only_failed_has_no_average(self):
        _record_runs("avg_never_ok_job", [5.0], status="error")
        assert get_all_job_last_runs()["avg_never_ok_job"]["avg_duration_sec"] is None

    def test_average_covers_only_the_last_twenty_runs(self):
        _record_runs("avg_window_job", [1000.0] * 5 + [10.0] * 20)
        assert get_all_job_last_runs()["avg_window_job"]["avg_duration_sec"] == pytest.approx(10.0)

    def test_average_is_per_job(self):
        _record_runs("avg_job_a", [10.0])
        _record_runs("avg_job_b", [50.0])
        runs = get_all_job_last_runs()
        assert runs["avg_job_a"]["avg_duration_sec"] == pytest.approx(10.0)
        assert runs["avg_job_b"]["avg_duration_sec"] == pytest.approx(50.0)

    def test_migration_replaces_a_legacy_moving_average(self):
        from db.database import get_connection
        from db.helpers import refresh_job_average_duration

        _record_runs("avg_legacy_job", [10.0, 30.0])
        conn = get_connection()
        try:
            conn.execute("UPDATE scheduler_run_log SET avg_duration_sec = 999 WHERE job_id = 'avg_legacy_job'")
            refresh_job_average_duration(conn.cursor())
            conn.commit()
        finally:
            conn.close()
        assert get_all_job_last_runs()["avg_legacy_job"]["avg_duration_sec"] == pytest.approx(20.0)


class TestActiveJobAverageDurations:
    def setup_method(self):
        with _sched_module._active_jobs_lock:
            _sched_module._active_jobs.clear()
            _sched_module._active_job_ids.clear()

    def test_scheduled_job_average_resolved_from_its_label(self):
        from scheduling.scheduler_manifest import job_label

        _record_runs("ml_training_job", [100.0, 200.0])
        name = job_label("ml_training_job")
        _mark_job_started(name)
        assert get_active_job_average_durations() == {name: pytest.approx(150.0)}

    def test_manual_universe_scan_shows_no_average(self):
        from scheduling.scheduler_manifest import job_label

        _record_runs("universe_routine_job", [100.0, 200.0])
        seen = {}

        def _fake_scan(tickers, scan_type):
            seen["averages"] = get_active_job_average_durations()

        with patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["VOD.L"]), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan", _fake_scan):
            _sched_module.run_universe_quant_scan()
        assert seen["averages"] == {f"{job_label('universe_routine_job')} (Quant Scan step)": None}

    def test_dynamic_job_average_resolved_from_explicit_job_id(self):
        _record_runs("account_scraper_7_job", [4.0, 6.0])
        _mark_job_started("Account Price Scraper — Pension", "account_scraper_7_job")
        assert get_active_job_average_durations() == {"Account Price Scraper — Pension": pytest.approx(5.0)}

    def test_job_without_history_has_no_average(self):
        _mark_job_started("Unregistered Job")
        assert get_active_job_average_durations() == {"Unregistered Job": None}

    def test_finished_job_is_no_longer_reported(self):
        _record_runs("account_scraper_8_job", [4.0])
        _mark_job_started("Account Price Scraper — House", "account_scraper_8_job")
        _mark_job_done("Account Price Scraper — House")
        assert get_active_job_average_durations() == {}

    def test_label_lookup_ignores_unknown_label(self):
        from scheduling.scheduler_manifest import job_id_for_label

        assert job_id_for_label("Not A Job") is None


# ---------------------------------------------------------------------------
# resume_interrupted_scans
# ---------------------------------------------------------------------------

def _today_str():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def _seed_scan_state(scan_type: str, status: str, last_ticker: str = '', scan_date: str = None):
    conn = _db_module.get_connection()
    conn.execute(
        "INSERT INTO quant_scan_states (scan_date, scan_type, last_processed_ticker, status) VALUES (?, ?, ?, ?)",
        (scan_date or _today_str(), scan_type, last_ticker, status),
    )
    conn.commit()
    conn.close()


def _wait_for_call(mock_fn, timeout: float = 5.0):
    """Polls until the daemon thread calls mock_fn; a fixed sleep flakes once the shared
    test DB has accumulated enough accounts/transactions to slow real pre-mock work down."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if mock_fn.called:
            return
        time.sleep(0.01)


class TestResumeInterruptedScans:

    @pytest.fixture(autouse=True)
    def untracked(self):
        """The real wrapper writes run history from the daemon thread, possibly after the tables are restored."""
        with patch("scheduling.scheduler_jobs._run_tracked_job", side_effect=lambda job_id, source, fn, *a, **k: fn(*a, **k)):
            yield

    @pytest.mark.parametrize("scan_type, job_id, runner", [
        ("deep_sync_s4", "universe_deep_sync_job", "run_universe_deep_sync_job"),
        ("daily", "overnight_quant_scan_job", "run_overnight_quant_scan"),
        ("ml_backfill", "ml_backfill_job", "run_ml_backfill"),
    ])
    def test_a_resumed_job_runs_as_a_tracked_scheduled_run(self, scan_type, job_id, runner):
        _seed_scan_state(scan_type, 'IN_PROGRESS')
        with patch(f"scheduling.scheduler_jobs.{runner}") as mock_fn, \
             patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            resume_interrupted_scans()
            _wait_for_call(tracked)
        tracked.assert_called_once_with(job_id, "scheduled", mock_fn)
        assert job_id in _sched_module.JOB_GRAPH

    def test_no_interrupted_scans_dispatches_nothing(self):
        threads_before = threading.active_count()
        resume_interrupted_scans()
        assert threading.active_count() == threads_before

    def test_in_progress_daily_dispatches_overnight_scan(self):
        _seed_scan_state('daily', 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.run_overnight_quant_scan") as mock_fn:
            resume_interrupted_scans()
            # Wait briefly for daemon thread to call the function
            import time; time.sleep(0.1)
            mock_fn.assert_called_once()

    def test_resume_check_hands_the_weekend_routine_to_its_own_marker(self):
        _seed_scan_state('universe', 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.resume_interrupted_weekend_universe_routine", return_value=False) as marker_check, \
             patch("scheduling.scheduler_jobs._run_tracked_job"), \
             patch("scheduling.scheduler_jobs.run_weekend_universe_routine") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.05)
            marker_check.assert_called_once_with()
            mock_fn.assert_not_called()

    def test_interrupted_manual_universe_scan_resumes_without_the_routine(self):
        _seed_scan_state('universe', 'IN_PROGRESS', last_ticker='VOD.L')
        with patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=['VOD.L', 'ZTS']), \
             patch("scheduling.scheduler_jobs.run_weekend_universe_routine") as routine, \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan") as scan:
            resume_interrupted_scans()
            _wait_for_call(scan)
        scan.assert_called_once_with(['VOD.L', 'ZTS'], scan_type='universe')
        routine.assert_not_called()

    @pytest.mark.parametrize("routine_resumes", [True, False], ids=["routine resumed", "routine past its window"])
    def test_a_scan_that_belongs_to_the_routine_is_not_resumed_on_its_own(self, routine_resumes):
        _seed_scan_state('universe', 'IN_PROGRESS')
        _seed_scan_state('universe_routine', 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.resume_interrupted_weekend_universe_routine", return_value=routine_resumes), \
             patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            resume_interrupted_scans()
            time.sleep(0.05)
        tracked.assert_not_called()

    def test_a_declined_routine_scan_stays_unresumed_on_a_second_restart(self):
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        _seed_scan_state('universe', 'IN_PROGRESS')
        _seed_scan_state('universe_routine', 'IN_PROGRESS', scan_date=f"{today} 00:00:00")
        with patch("scheduling.scheduler_jobs._universe_routine_resume_cutoff", return_value=None), \
             patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            resume_interrupted_scans()
            resume_interrupted_scans()
            time.sleep(0.05)
        tracked.assert_not_called()

    def test_a_failed_scan_step_of_a_finished_routine_is_not_resumed(self):
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        _seed_scan_state('universe', 'IN_PROGRESS')
        _seed_scan_state('universe_routine', 'COMPLETED', scan_date=f"{today} 00:00:00")
        with patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            resume_interrupted_scans()
            time.sleep(0.05)
        tracked.assert_not_called()

    @pytest.mark.parametrize("tickers", [["VOD.L"], []], ids=["filled universe", "empty universe"])
    def test_universe_quant_scan_runner_scans_only_a_filled_universe(self, tickers):
        with patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=tickers), \
             patch("scheduling.scheduler_jobs.run_daily_quant_scan") as scan:
            _sched_module.run_universe_quant_scan()
        assert [c.args[0] for c in scan.call_args_list] == ([tickers] if tickers else [])

    def test_a_manual_universe_scan_is_an_active_job_beside_the_routine(self):
        routine = _sched_module.job_label("universe_routine_job")
        seen = {}

        def _fake_scan(tickers, scan_type):
            seen["active"] = dict(get_active_jobs())

        _sched_module._mark_job_started(routine)
        try:
            with patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["VOD.L"]), \
                 patch("scheduling.scheduler_jobs.run_daily_quant_scan", _fake_scan):
                _sched_module.run_universe_quant_scan()
            assert set(seen["active"]) == {routine, f"{routine} (Quant Scan step)"}
            assert set(get_active_jobs()) == {routine}
        finally:
            _sched_module._mark_job_done(routine)

    def test_a_manual_universe_scan_that_fails_leaves_active_jobs_and_is_recorded_as_error(self):
        with patch("scheduling.scheduler_jobs.get_universe_tickers", return_value=["VOD.L"]), \
             patch("quant.quant_engine.download_spy_benchmark", side_effect=RuntimeError("scan boom")):
            run_manual_job("universe_routine_job", _sched_module.run_universe_quant_scan)
        row = get_job_run_history("universe_routine_job")[0]
        assert row["status"] == "error"
        assert "scan boom" in row["error_detail"]
        assert get_active_jobs() == {}
        conn = None
        try:
            conn = _db_module.get_connection()
            errors = conn.execute("SELECT COUNT(*) FROM system_notifications WHERE message_type = 'Error'").fetchone()[0]
        finally:
            if conn:
                conn.close()
        assert errors == 1

    def test_completed_universe_scan_is_not_resumed(self):
        _seed_scan_state('universe', 'COMPLETED')
        with patch("scheduling.scheduler_jobs._run_tracked_job") as tracked:
            resume_interrupted_scans()
            time.sleep(0.05)
        tracked.assert_not_called()

    def test_deep_sync_stage_present_dispatches_deep_sync(self):
        _seed_scan_state('deep_sync_s1', 'COMPLETED')
        _seed_scan_state('deep_sync_s4', 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.run_universe_deep_sync_job") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.1)
            mock_fn.assert_called_once()

    def test_completed_deep_sync_does_not_redispatch(self):
        _seed_scan_state('deep_sync_s5', 'COMPLETED')
        with patch("scheduling.scheduler_jobs.run_universe_deep_sync_job") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.05)
            mock_fn.assert_not_called()

    def test_standalone_ml_backfill_dispatches_when_no_deep_sync(self):
        _seed_scan_state('ml_backfill', 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.run_ml_backfill") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.1)
            mock_fn.assert_called_once()

    @pytest.mark.parametrize("scan_type", ["ml_backfill_universe", "ml_backfill_routine"])
    def test_a_list_backfill_position_does_not_start_a_standalone_run(self, scan_type):
        _seed_scan_state(scan_type, 'IN_PROGRESS')
        with patch("scheduling.scheduler_jobs.run_ml_backfill") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.1)
            mock_fn.assert_not_called()

    def test_ml_backfill_not_dispatched_standalone_when_deep_sync_active(self):
        """ml_backfill IN_PROGRESS during a deep sync should not trigger a standalone resume."""
        _seed_scan_state('deep_sync_s1', 'COMPLETED')
        _seed_scan_state('ml_backfill', 'IN_PROGRESS')
        with (
            patch("scheduling.scheduler_jobs.run_ml_backfill") as mock_ml,
            patch("scheduling.scheduler_jobs.run_universe_deep_sync_job"),
        ):
            resume_interrupted_scans()
            import time; time.sleep(0.1)
            mock_ml.assert_not_called()

    def test_completed_daily_does_not_redispatch(self):
        _seed_scan_state('daily', 'COMPLETED')
        with patch("scheduling.scheduler_jobs.run_overnight_quant_scan") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.05)
            mock_fn.assert_not_called()

    def test_tail_risk_daily_in_progress_dispatches_when_daily_completed(self):
        _seed_scan_state('daily', 'COMPLETED')
        _seed_scan_state('tail_risk_daily', 'IN_PROGRESS', last_ticker='AAPL')
        with patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_fn:
            resume_interrupted_scans()
            _wait_for_call(mock_fn)
            mock_fn.assert_called_once()
            _, kwargs = mock_fn.call_args
            assert kwargs.get('scan_type') == 'tail_risk_daily'

    def test_tail_risk_daily_not_dispatched_when_daily_in_progress(self):
        """If the parent quant scan is still IN_PROGRESS, its own resume will handle tail risk."""
        _seed_scan_state('daily', 'IN_PROGRESS')
        _seed_scan_state('tail_risk_daily', 'IN_PROGRESS', last_ticker='AAPL')
        with (
            patch("scheduling.scheduler_jobs.run_overnight_quant_scan"),
            patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_tr,
        ):
            resume_interrupted_scans()
            import time; time.sleep(0.1)
            mock_tr.assert_not_called()

    def test_tail_risk_universe_in_progress_dispatches_when_universe_completed(self):
        _seed_scan_state('universe', 'COMPLETED')
        _seed_scan_state('tail_risk_universe', 'IN_PROGRESS', last_ticker='VOD.L')
        with patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_fn:
            resume_interrupted_scans()
            _wait_for_call(mock_fn)
            mock_fn.assert_called_once()
            _, kwargs = mock_fn.call_args
            assert kwargs.get('scan_type') == 'tail_risk_universe'
            assert kwargs.get('stored_only') is True

    def test_tail_risk_universe_resumes_beside_an_interrupted_universe_quant_scan(self):
        """The universe Quant Scan runs no Tail Risk scan, so its own resume leaves an interrupted one behind."""
        _seed_scan_state('universe', 'IN_PROGRESS', last_ticker='VOD.L')
        _seed_scan_state('tail_risk_universe', 'IN_PROGRESS', last_ticker='VOD.L')
        with (
            patch("scheduling.scheduler_jobs._run_tracked_job") as mock_scan,
            patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_tr,
        ):
            resume_interrupted_scans()
            _wait_for_call(mock_tr)
            _wait_for_call(mock_scan)
            mock_scan.assert_called_once()
            mock_tr.assert_called_once()
            assert mock_tr.call_args.kwargs == {'scan_type': 'tail_risk_universe', 'stored_only': True}

    def test_tail_risk_universe_is_left_to_a_resuming_deep_sync(self):
        """The Deep Sync job runs the same Tail Risk scan as its last step, so a second resume could finish it before the earlier stages ran again."""
        _seed_scan_state('deep_sync_s4', 'COMPLETED')
        _seed_scan_state('tail_risk_universe', 'IN_PROGRESS', last_ticker='VOD.L')
        with (
            patch("scheduling.scheduler_jobs.run_universe_deep_sync_job") as mock_sync,
            patch("scheduling.scheduler_jobs.run_tail_risk_scan"),
            patch("scheduling.scheduler_jobs.log_sched_notification") as mock_notify,
        ):
            resume_interrupted_scans()
            _wait_for_call(mock_sync)
            mock_sync.assert_called_once()
        # The notice is sent before the scan's thread starts, so it cannot race the assertion.
        assert not any("Tail Risk" in str(call) for call in mock_notify.call_args_list)

    def test_tail_risk_universe_resumes_after_a_completed_deep_sync(self):
        _seed_scan_state('deep_sync_s5', 'COMPLETED')
        _seed_scan_state('tail_risk_universe', 'IN_PROGRESS', last_ticker='VOD.L')
        with (
            patch("scheduling.scheduler_jobs.run_universe_deep_sync_job") as mock_sync,
            patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_tr,
        ):
            resume_interrupted_scans()
            _wait_for_call(mock_tr)
            mock_tr.assert_called_once()
            mock_sync.assert_not_called()

    def test_tail_risk_daily_completed_does_not_redispatch(self):
        _seed_scan_state('daily', 'COMPLETED')
        _seed_scan_state('tail_risk_daily', 'COMPLETED')
        with patch("scheduling.scheduler_jobs.run_tail_risk_scan") as mock_fn:
            resume_interrupted_scans()
            import time; time.sleep(0.05)
            mock_fn.assert_not_called()


# ---------------------------------------------------------------------------
# Workflow Monitor: manifest, graph, conflicts, status, duration listener
# ---------------------------------------------------------------------------

from scheduling.scheduler_engine import (
    JOB_GRAPH,
    CONFIG_KEY_TO_JOB,
    job_label,
    display_name_for_config_key,
    scheduler_display_names,
    build_workflow_graph,
    detect_workflow_conflicts,
    reload_scheduler,
    _resolve_manifest,
    _job_status,
    _on_job_event,
)
from scheduling.scheduler_monitor import _derive_edges, classify_dependency_gap
import config as _config_module
from apscheduler.events import EVENT_JOB_EXECUTED

pytestmark = pytest.mark.restore_tables("account_benchmark_tickers", "quant_scan_states", "scheduler_run_history", "scheduler_run_log", "system_notifications")


def _weekdays_at(minute_of_day):
    return {"weekdays": [0, 1, 2, 3, 4], "minute_of_day": minute_of_day}


def _wf_graph(*nodes):
    return {"nodes": list(nodes), "edges": _derive_edges(list(nodes))}


def _wf_node(**kw):
    base = {
        "id": "x", "label": "X", "category": "quant", "engine": "e",
        "produces": [], "consumes": [], "enabled": True,
        "last_run": None, "last_status": None, "avg_duration_sec": None, "planned_duration_sec": None,
        "next_run": None, "schedule": None, "status": "green", "status_reason": "ok",
    }
    base.update(kw)
    return base


class _Evt:
    def __init__(self, code, job_id, exception=None):
        self.code = code
        self.job_id = job_id
        self.exception = exception


class TestWorkflowManifest:
    def test_every_static_entry_has_required_keys(self):
        for job_id, meta in JOB_GRAPH.items():
            for key in ("label", "category", "engine", "produces", "consumes"):
                assert key in meta, f"{job_id} missing {key}"

    def test_every_registered_job_is_in_manifest(self):
        reload_scheduler()
        live_ids = {j.id for j in _sched_module.scheduler.get_jobs()}
        unmapped = [jid for jid in live_ids if _resolve_manifest(jid) is None]
        assert unmapped == [], f"Scheduler jobs missing a JOB_GRAPH entry: {unmapped}"

    def test_sector_relative_momentum_job_is_chained_not_scheduled_and_keeps_its_canonical_label(self):
        reload_scheduler()
        assert _sched_module.scheduler.get_job("sector_relative_momentum_job") is None
        node = next(n for n in build_workflow_graph()["nodes"] if n["id"] == "sector_relative_momentum_job")
        assert node["label"] == "Sector-Relative Momentum"
        assert node["produces"] == ["sector_relative_momentum_results"]
        assert node["chained_from"] == "quant_analysis_job" and node["chained_from_label"] == "Quantamental Analysis Engine"
        assert node["enabled"] is True and node["schedule"] is None and node["status"] != "disabled"
        assert display_name_for_config_key("SECTOR_RELATIVE_MOMENTUM") == "Sector-Relative Momentum"

    def test_chained_job_node_follows_its_settings_switch(self):
        from config import load_config
        cfg = load_config()
        cfg["SCHEDULING"]["SECTOR_RELATIVE_MOMENTUM"]["ENABLED"] = False
        with patch("config.load_config", return_value=cfg):
            node = next(n for n in build_workflow_graph()["nodes"] if n["id"] == "sector_relative_momentum_job")
        assert node["enabled"] is False and node["status"] == "disabled"

    def test_stable_shortlist_job_is_registered_with_canonical_label(self):
        reload_scheduler()
        job = _sched_module.scheduler.get_job("stable_shortlist_job")
        assert job is not None
        from config import load_config
        configured_day = load_config()["SCHEDULING"]["STABLE_SHORTLIST"]["DAYS"][0]
        assert f"day_of_week='{configured_day}'" in str(job.trigger)
        node = next(n for n in build_workflow_graph()["nodes"] if n["id"] == "stable_shortlist_job")
        assert node["label"] == "Stable Shortlist"
        assert node["produces"] == ["stable_shortlist_snapshots"]
        assert display_name_for_config_key("STABLE_SHORTLIST") == "Stable Shortlist"

    @pytest.mark.parametrize("anomaly, expected", [({"TIME": "23:15"}, ("23", "15")), ({}, ("18", "30")), ({"TIME": ""}, ("18", "30"))], ids=["configured", "config without a time", "cleared time field"])
    def test_anomaly_training_job_runs_weekdays_at_the_configured_time(self, anomaly, expected):
        cfg = {"NOTIFICATIONS": {"ANOMALY_ALERTS": {"ENABLED": True, **anomaly}}}
        with patch("scheduling.scheduler_engine.load_config", return_value=cfg):
            reload_scheduler()
            trigger = _sched_module.scheduler.get_job("anomaly_training_job").trigger
        fields = {f.name: str(f) for f in trigger.fields}
        assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", *expected)
        reload_scheduler()

    def test_macro_calendar_job_runs_daily_and_again_on_sunday_evening(self):
        cfg = {"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True, "CALENDAR_TIME": "04:00", "CALENDAR_SUNDAY_TIME": "22:30", "DATA_DAY": "sat", "DATA_TIME": "05:00"}}}
        with patch("scheduling.scheduler_engine.load_config", return_value=cfg):
            reload_scheduler()
            triggers = _sched_module.scheduler.get_job("macro_calendar_job").trigger.triggers
        described = [{f.name: str(f) for f in t.fields} for t in triggers]
        assert any(d["day_of_week"] == "mon-sun" and d["hour"] == "4" and d["minute"] == "0" for d in described)
        assert any(d["day_of_week"] == "sun" and d["hour"] == "22" and d["minute"] == "30" for d in described)
        reload_scheduler()

    def test_there_is_no_macro_model_training_job(self):
        reload_scheduler()
        assert _sched_module.scheduler.get_job("macro_model_training_job") is None
        assert "macro_model_training_job" not in _sched_module.JOB_GRAPH

    def test_macro_actuals_job_runs_weekdays_at_two_eastern_times(self):
        cfg = {"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True, "ACTUALS_ENABLED": True, "ACTUALS_AM_TIME": "09:15", "ACTUALS_PM_TIME": "11:00"}}}
        with patch("scheduling.scheduler_engine.load_config", return_value=cfg):
            reload_scheduler()
            triggers = _sched_module.scheduler.get_job("macro_actuals_job").trigger.triggers
        described = [({f.name: str(f) for f in t.fields}, str(t.timezone)) for t in triggers]
        assert [(d["day_of_week"], d["hour"], d["minute"], tz) for d, tz in described] == [
            ("mon-fri", "9", "15", "America/New_York"), ("mon-fri", "11", "0", "America/New_York"),
        ]
        assert _sched_module.job_label("macro_actuals_job") == "Macro Actuals Fill"
        reload_scheduler()

    def test_macro_actuals_job_follows_the_configured_times(self):
        cfg = {"SCHEDULING": {"MACRO_ENGINE": {"ENABLED": True, "ACTUALS_AM_TIME": "09:30", "ACTUALS_PM_TIME": "12:45"}}}
        with patch("scheduling.scheduler_engine.load_config", return_value=cfg):
            reload_scheduler()
            triggers = _sched_module.scheduler.get_job("macro_actuals_job").trigger.triggers
        assert [(str(t.fields[5]), str(t.fields[6])) for t in triggers] == [("9", "30"), ("12", "45")]
        reload_scheduler()

    def test_macro_actuals_job_is_not_scheduled_when_its_switch_or_the_macro_engine_is_off(self):
        for macro in ({"ENABLED": True, "ACTUALS_ENABLED": False}, {"ENABLED": False}):
            with patch("scheduling.scheduler_engine.load_config", return_value={"SCHEDULING": {"MACRO_ENGINE": macro}}):
                reload_scheduler()
                assert _sched_module.scheduler.get_job("macro_actuals_job") is None
        reload_scheduler()

    def test_model_retraining_queue_reuses_the_scheduled_ml_training_job(self):
        reload_scheduler()
        job = _sched_module.scheduler.get_job("ml_training_job")
        assert job is not None
        with patch.object(_sched_module.scheduler, "modify_job") as modify, \
             patch.object(_sched_module.scheduler, "add_job") as add, \
             patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, {"ml_training_job": lambda: None}):
            _sched_module._model_retraining_queue.append("ml_training_job")
            try:
                _sched_module._dispatch_next_model_retraining()
            finally:
                _sched_module._model_retraining_current = None
        modify.assert_called_once()
        add.assert_not_called()

    def test_next_run_epoch_is_none_for_an_unscheduled_job(self):
        from scheduling.scheduler_engine import next_run_epoch
        assert next_run_epoch("no_such_job_id") is None

    def test_dynamic_etf_job_resolves(self):
        assert _resolve_manifest("etf_predictor_7_pre_job") is not None
        assert _resolve_manifest("etf_predictor_12_post_job") is not None

    def test_dynamic_template_not_resolved_as_static(self):
        assert _resolve_manifest("etf_predictor_dynamic") is None

    def test_dynamic_account_scraper_job_resolves(self):
        assert _resolve_manifest("account_scraper_7_job") is not None
        assert _resolve_manifest("account_scraper_dynamic") is None

    @pytest.mark.db
    def test_scraper_enabled_account_registers_a_live_resolvable_job(self):
        from db.database import create_account, update_account
        aid = create_account("ManifestScraperAcc", "GBP", account_type="House")
        update_account(
            aid, scraper_url="http://example.test/x.html", scraper_selector="#gf-price",
            scraper_enabled=True,
        )
        reload_scheduler()
        job_id = f"account_scraper_{aid}_job"
        live_ids = {j.id for j in _sched_module.scheduler.get_jobs()}
        assert job_id in live_ids
        assert _resolve_manifest(job_id) is not None


class TestWindowSchedules:
    def _times(self, scheduling, job_id):
        with patch("scheduling.scheduler_engine.load_config", return_value={"SCHEDULING": scheduling}):
            reload_scheduler()
            job = _sched_module.scheduler.get_job(job_id)
        reload_scheduler()
        return job and job.trigger.times

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_intraday_scan_runs_whatever_the_alert_switches_say(self, enabled):
        """It also checks Position Targets and ATR stops."""
        scheduling = {
            "CRASH_ALERTS": {"ENABLED": enabled}, "MOONSHOT_ALERTS": {"ENABLED": enabled},
            "INTRADAY_SCAN": {"START_TIME": "08:16", "END_TIME": "21:45", "INTERVAL_MINUTES": 10},
        }
        assert self._times(scheduling, "intraday_orchestrator_job") == "every 10 min, 08:22–21:42"

    @pytest.mark.parametrize("key, job_id, minutes, expected", [
        ("INTRADAY_SCAN", "intraday_orchestrator_job", 60, "every hour, 09:02–20:02"),
        ("AI_CONTAGION", "ai_contagion_job", 60, "every hour, 09:06–20:06"),
        ("TRAP_MONITORS", "trap_monitor_job", 120, "every 2 hours, 09:04–19:04"),
    ])
    def test_the_longest_interval_settings_allow_is_scheduled(self, key, job_id, minutes, expected):
        block = {"ENABLED": True, "START_TIME": "09:00", "END_TIME": "21:00", "INTERVAL_MINUTES": minutes}
        assert self._times({key: block}, job_id) == expected

    def _planned(self, scheduling, job_id):
        with patch("scheduling.scheduler_engine.load_config", return_value={"SCHEDULING": scheduling}):
            reload_scheduler()
            trigger = _sched_module.scheduler.get_job(job_id).trigger
        reload_scheduler()
        fire, times = trigger.get_next_fire_time(None, datetime(2026, 7, 6, tzinfo=trigger.timezone)), []
        while fire.day == 6:
            times.append(f"{fire:%H:%M}")
            fire = trigger.get_next_fire_time(fire, fire + timedelta(microseconds=1))
        return times

    @pytest.mark.parametrize("key, job_id, expected", [
        ("SENTIMENT_ENGINE", "sentiment_scan_job", ["08:57", "12:57", "16:57"]),
        ("NEWS_FEED", "news_feed_job", ["08:45", "12:45", "16:45"]),
    ])
    def test_hourly_jobs_use_the_configured_minutes(self, key, job_id, expected):
        block = {"ENABLED": True, "START_TIME": "08:45", "END_TIME": "17:30", "INTERVAL_HOURS": 4}
        assert self._planned({key: block}, job_id) == expected

    @pytest.mark.parametrize("key, job_id, expected", [
        ("SENTIMENT_ENGINE", "sentiment_scan_job", ["08:12", "13:12", "18:12"]),
        ("NEWS_FEED", "news_feed_job", [f"{hour:02d}:00" for hour in range(6, 22)]),
    ])
    def test_the_default_config_schedules_the_hourly_jobs(self, key, job_id, expected):
        assert self._planned({key: _config_module.DEFAULT_CONFIG["SCHEDULING"][key]}, job_id) == expected

    @pytest.mark.parametrize("key, job_id", [("SENTIMENT_ENGINE", "sentiment_scan_job"), ("NEWS_FEED", "news_feed_job")])
    @pytest.mark.parametrize("unset", [{}, {"START_TIME": "", "END_TIME": None, "INTERVAL_HOURS": None}])
    def test_unset_hourly_fields_fall_back_to_the_default_config(self, key, job_id, unset):
        default = _config_module.DEFAULT_CONFIG["SCHEDULING"][key]
        assert self._planned({key: {"ENABLED": True, **unset}}, job_id) == self._planned({key: default}, job_id)


class TestXrayRiskCacheSchedule:
    def _fields(self):
        job = _sched_module.scheduler.get_job("xray_risk_cache_job")
        return {f.name: str(f) for f in job.trigger.fields}

    def test_runs_at_the_configured_time_on_the_configured_days(self):
        config = _config_module.load_config()
        config["SCHEDULING"]["XRAY_RISK_CACHE"] = {"DAYS": ["mon", "wed"], "TIME": "23:05"}
        with patch("scheduling.scheduler_engine.load_config", return_value=config):
            reload_scheduler()
            fields = self._fields()
        reload_scheduler()
        assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon,wed", "23", "5")

    def test_default_time_is_19_00_on_weekdays(self):
        config = _config_module.load_config()
        config["SCHEDULING"].pop("XRAY_RISK_CACHE", None)
        with patch("scheduling.scheduler_engine.load_config", return_value=config):
            reload_scheduler()
            fields = self._fields()
        reload_scheduler()
        assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon,tue,wed,thu,fri", "19", "0")

    def test_default_config_carries_the_key(self):
        assert _config_module.DEFAULT_CONFIG["SCHEDULING"]["XRAY_RISK_CACHE"] == {"DAYS": ["mon", "tue", "wed", "thu", "fri"], "TIME": "23:05"}


class TestBuildWorkflowGraph:
    def test_returns_nodes_and_edges(self):
        graph = build_workflow_graph()
        assert isinstance(graph["nodes"], list) and graph["nodes"]
        assert isinstance(graph["edges"], list) and graph["edges"]

    def test_edges_derive_from_produces_consumes(self):
        graph = build_workflow_graph()
        pairs = {(e["from"], e["to"], e["via"]) for e in graph["edges"]}
        assert ("overnight_quant_scan_job", "ml_inference_job", "quant_signals") in pairs
        assert ("ml_training_job", "ml_inference_job", "ml_model") in pairs

    def test_no_self_edges(self):
        graph = build_workflow_graph()
        assert all(e["from"] != e["to"] for e in graph["edges"])

    def test_trading_accounts_node_feeds_same_consumers_as_ghostfolio_sync(self):
        graph = build_workflow_graph()
        pairs = {(e["from"], e["to"], e["via"]) for e in graph["edges"]}
        ghostfolio_consumers = {to for (frm, to, via) in pairs if frm == "ghostfolio_sync_job" and via == "portfolio"}
        trading_consumers = {to for (frm, to, via) in pairs if frm == "trading_accounts_node" and via == "portfolio"}
        assert ghostfolio_consumers
        assert trading_consumers == ghostfolio_consumers

    def test_manual_entry_feeds_trading_pension_house_nodes(self):
        graph = build_workflow_graph()
        pairs = {(e["from"], e["to"]) for e in graph["edges"]}
        for target in ("trading_accounts_node", "pension_accounts_node", "house_accounts_node"):
            assert ("manual_account_entry_source", target) in pairs

    def test_manual_nodes_carry_manual_status(self):
        graph = build_workflow_graph()
        nodes = {n["id"]: n for n in graph["nodes"]}
        for node_id in ("manual_account_entry_source", "trading_accounts_node", "pension_accounts_node", "house_accounts_node"):
            assert nodes[node_id]["status"] == "manual"
            assert nodes[node_id]["enabled"] is True

    def test_position_targets_node_feeds_the_intraday_scan_and_the_mcp_server(self):
        graph = build_workflow_graph()
        node = next(n for n in graph["nodes"] if n["id"] == "position_targets_source")
        assert node["label"] == "Position Targets"
        assert node["status"] == "manual"
        assert node["produces"] == ["holding_price_limits", "watchlist_target_changes"]
        pairs = {(e["from"], e["to"], e["via"]) for e in graph["edges"]}
        assert ("position_targets_source", "intraday_orchestrator_job", "holding_price_limits") in pairs
        assert ("position_targets_source", "mcp_server_source", "holding_price_limits") in pairs
        assert ("trading_accounts_node", "position_targets_source", "portfolio") in pairs

    def test_mcp_server_feeds_the_intraday_monitors_to_the_dip_scan(self):
        graph = build_workflow_graph()
        pairs = {(e["from"], e["to"], e["via"]) for e in graph["edges"]}
        assert "intraday_monitors" in JOB_GRAPH["mcp_server_source"]["produces"]
        assert "intraday_monitors" in JOB_GRAPH["intraday_dip_scan_job"]["consumes"]
        assert ("mcp_server_source", "intraday_dip_scan_job", "intraday_monitors") in pairs

    @pytest.mark.db
    def test_pension_scraper_job_labelled_and_linked_to_pension_node(self):
        from db.database import create_account, update_account
        aid = create_account("ManifestPensionAcc", "GBP", account_type="Pension")
        update_account(aid, scraper_url="http://example.test/x.html", scraper_selector="#price", scraper_enabled=True)
        reload_scheduler()
        graph = build_workflow_graph()
        node = next(n for n in graph["nodes"] if n["id"] == f"account_scraper_{aid}_job")
        assert node["label"] == "Account Price Scraper — ManifestPensionAcc"
        assert node["consumes"] == ["pension_account_data"]
        pairs = {(e["from"], e["to"]) for e in graph["edges"]}
        assert ("pension_accounts_node", f"account_scraper_{aid}_job") in pairs

    @pytest.mark.db
    def test_autotopup_job_labelled_and_linked_to_trading_accounts_node(self):
        from db.database import create_account, update_account
        aid = create_account("ManifestTopupAcc", "GBP", account_type="Trading")
        update_account(
            aid, autotopup_enabled=True, autotopup_amount=100.0,
            autotopup_frequency="monthly", autotopup_day_of_month=1,
        )
        reload_scheduler()
        graph = build_workflow_graph()
        job_id = f"account_autotopup_{aid}_job"
        node = next((n for n in graph["nodes"] if n["id"] == job_id), None)
        assert node is not None
        assert node["label"] == "Account Auto Top-up — ManifestTopupAcc"
        pairs = {(e["from"], e["to"]) for e in graph["edges"]}
        assert (job_id, "trading_accounts_node") in pairs


class TestWorkflowGraphMermaidLimits:
    """The job graph must stay well inside the Mermaid limits set in workflow_monitor.js.

    Past either limit Mermaid draws an error instead of the graph, so this fails at half of each.
    """

    def test_manifest_graph_is_below_half_of_the_mermaid_limits(self):
        js = (Path(__file__).resolve().parents[2] / "static/js/workflow_monitor.js").read_text()
        max_edges = int(re.search(r"\bmaxEdges:\s*(\d+)", js).group(1))
        max_text = int(re.search(r"\bmaxTextSize:\s*(\d+)", js).group(1))
        nodes = [
            {"id": job_id, "produces": meta.get("produces", []), "consumes": meta.get("consumes", [])}
            for job_id, meta in JOB_GRAPH.items()
        ]
        pairs = {(e["from"], e["to"]) for e in _derive_edges(nodes)}
        lines = [f'  {job_id}["{meta["label"]}"]:::disabled' for job_id, meta in JOB_GRAPH.items()]
        lines += [f"  {source} --> {target}" for source, target in pairs]

        assert len(pairs) < max_edges / 2
        assert len("\n".join(lines)) < max_text / 2


class TestWorkflowConflicts:
    def test_backwards_ordering_flagged(self):
        # Weekly producer fires 60 min AFTER the weekly consumer on the same day:
        # the consumer can never use the same cycle's output (mirrors ml_backfill
        # being mis-scheduled to run after ml_training).
        graph = {
            "nodes": [
                _wf_node(id="P", label="Producer", produces=["a"], schedule={"weekdays": [6], "minute_of_day": 300}),
                _wf_node(id="C", label="Consumer", consumes=["a"], schedule={"weekdays": [6], "minute_of_day": 240}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        types = {c["type"] for c in detect_workflow_conflicts(graph)}
        assert "backwards_ordering" in types

    @pytest.mark.parametrize("consumer, flagged", [
        ({"weekdays": [6], "minute_of_day": 6 * 60}, True),
        ({"weekdays": [5], "minute_of_day": 20 * 60}, True),
        ({"weekdays": [5], "minute_of_day": 18 * 60}, False),
        ({"weekdays": [6], "minute_of_day": 20 * 60 + 30}, False),
    ])
    def test_weekly_consumer_up_to_a_day_before_its_weekly_producer_is_flagged(self, consumer, flagged):
        """A weekly consumer on Sunday at 06:00 on data fetched at 19:00 read last week's data."""
        graph = _wf_graph(
            _wf_node(id="P", label="Macro Data", produces=["a"], planned_duration_sec=60, schedule={"weekdays": [6], "minute_of_day": 19 * 60}),
            _wf_node(id="C", label="Weekly Consumer", consumes=["a"], schedule=consumer),
        )
        found = [c for c in detect_workflow_conflicts(graph) if c["type"] == "backwards_ordering"]
        assert [(c["job_id"], c["related"]) for c in found] == ([("C", "P")] if flagged else [])

    def test_output_older_than_a_week_is_not_a_weekly_pair(self):
        """The timeline passes its 8-day lookback when a monthly producer has no earlier run in it."""
        assert classify_dependency_gap(8 * 24 * 60, 600, None)[1] is False
        assert classify_dependency_gap(6 * 24 * 60, 600, None)[1] is True

    def test_normal_overnight_to_morning_not_flagged(self):
        # Producer runs daily 18:00; consumer daily 07:15 next morning uses the prior
        # evening's output (~13h old). This is intended and must NOT be flagged.
        graph = {
            "nodes": [
                _wf_node(id="P", label="Evening Quant", produces=["a"], planned_duration_sec=600,
                         schedule={"weekdays": [0, 1, 2, 3, 4], "minute_of_day": 18 * 60}),
                _wf_node(id="C", label="Morning Briefing", consumes=["a"],
                         schedule={"weekdays": [0, 1, 2, 3, 4], "minute_of_day": 7 * 60 + 15}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        types = {c["type"] for c in detect_workflow_conflicts(graph)}
        assert "backwards_ordering" not in types
        assert "overlap_risk" not in types

    def test_overlap_risk_flagged_with_known_duration(self):
        graph = {
            "nodes": [
                _wf_node(id="P", produces=["a"], planned_duration_sec=1800, schedule={"weekdays": [0], "minute_of_day": 60}),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 70}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        conflicts = detect_workflow_conflicts(graph)
        assert any(c["type"] == "overlap_risk" and c["severity"] == "warning" for c in conflicts)

    def test_overlap_unknown_duration_info(self):
        graph = {
            "nodes": [
                _wf_node(id="P", produces=["a"], planned_duration_sec=None, schedule={"weekdays": [0], "minute_of_day": 60}),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 70}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        assert any(c["type"] == "overlap_risk" and c["severity"] == "info" for c in detect_workflow_conflicts(graph))

    def test_wide_gap_no_overlap(self):
        graph = {
            "nodes": [
                _wf_node(id="P", produces=["a"], planned_duration_sec=600, schedule={"weekdays": [0], "minute_of_day": 60}),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 600}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        assert not [c for c in detect_workflow_conflicts(graph) if c["type"] == "overlap_risk"]

    def test_disabled_upstream_flagged(self):
        graph = {
            "nodes": [
                _wf_node(id="P", produces=["a"], enabled=False, status="disabled", status_reason="disabled"),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 70}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        assert any(c["type"] == "disabled_upstream" for c in detect_workflow_conflicts(graph))

    def test_disabled_upstream_suppressed_when_another_enabled_producer_exists(self):
        graph = {
            "nodes": [
                _wf_node(id="P_disabled", produces=["a"], enabled=False, status="disabled", status_reason="disabled"),
                _wf_node(id="P_enabled", produces=["a"]),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 70}),
            ],
            "edges": [
                {"from": "P_disabled", "to": "C", "via": "a"},
                {"from": "P_enabled", "to": "C", "via": "a"},
            ],
        }
        assert not any(c["type"] == "disabled_upstream" for c in detect_workflow_conflicts(graph))

    def test_last_run_error_flagged(self):
        graph = {"nodes": [_wf_node(id="E", status="red", status_reason="error")], "edges": []}
        assert any(c["type"] == "last_run_error" for c in detect_workflow_conflicts(graph))

    def test_overdue_flagged_as_stale(self):
        graph = {"nodes": [_wf_node(id="S", status="red", status_reason="overdue", last_run="2020-01-01 00:00")], "edges": []}
        assert any(c["type"] == "stale_never_run" for c in detect_workflow_conflicts(graph))

    def test_no_conflict_when_no_shared_weekday(self):
        graph = {
            "nodes": [
                _wf_node(id="P", produces=["a"], planned_duration_sec=3600, schedule={"weekdays": [5], "minute_of_day": 120}),
                _wf_node(id="C", consumes=["a"], schedule={"weekdays": [0], "minute_of_day": 60}),
            ],
            "edges": [{"from": "P", "to": "C", "via": "a"}],
        }
        assert not [c for c in detect_workflow_conflicts(graph) if c["type"] in ("overlap_risk", "backwards_ordering")]

    def test_daily_consumer_just_before_its_daily_producer_is_flagged(self):
        """Risk Orchestrator at 23:10 reading the X-ray cache written at 23:50 uses the previous day's cache."""
        graph = _wf_graph(
            _wf_node(id="P", label="X-ray", produces=["a"], planned_duration_sec=60, schedule=_weekdays_at(23 * 60 + 50)),
            _wf_node(id="C", label="Risk", consumes=["a"], schedule=_weekdays_at(23 * 60 + 10)),
        )
        found = [c for c in detect_workflow_conflicts(graph) if c["type"] == "backwards_ordering"]
        assert [(c["job_id"], c["related"]) for c in found] == [("C", "P")]

    def test_weekly_producer_feeding_a_daily_consumer_is_not_flagged(self):
        """The daily job picks up the weekly output on its next run; no start time on the same days does better."""
        graph = _wf_graph(
            _wf_node(id="P", produces=["a"], planned_duration_sec=600, schedule={"weekdays": [5], "minute_of_day": 10}),
            _wf_node(id="C", consumes=["a"], schedule=_weekdays_at(21 * 60 + 20)),
        )
        assert not [c for c in detect_workflow_conflicts(graph) if c["type"] == "backwards_ordering"]

    def test_edge_closing_a_cycle_is_not_flagged_backwards_but_overlap_still_is(self):
        graph = _wf_graph(
            _wf_node(id="A", produces=["a"], consumes=["b"], planned_duration_sec=3600, schedule=_weekdays_at(21 * 60)),
            _wf_node(id="B", produces=["b"], consumes=["a"], planned_duration_sec=600, schedule=_weekdays_at(21 * 60 + 30)),
        )
        found = detect_workflow_conflicts(graph)
        assert not [c for c in found if c["type"] == "backwards_ordering"]
        assert [(c["job_id"], c["related"]) for c in found if c["type"] == "overlap_risk"] == [("B", "A")]

    def test_artifact_another_producer_wrote_shortly_before_is_not_stale(self):
        graph = _wf_graph(
            _wf_node(id="LATE", produces=["a"], planned_duration_sec=60, schedule=_weekdays_at(23 * 60 + 50)),
            _wf_node(id="FRESH", produces=["a"], planned_duration_sec=60, schedule=_weekdays_at(21 * 60)),
            _wf_node(id="C", consumes=["a"], schedule=_weekdays_at(23 * 60 + 10)),
        )
        assert not [c for c in detect_workflow_conflicts(graph) if c["type"] == "backwards_ordering"]

    def test_artifact_another_producer_wrote_long_before_is_still_stale(self):
        graph = _wf_graph(
            _wf_node(id="LATE", produces=["a"], planned_duration_sec=60, schedule=_weekdays_at(23 * 60 + 50)),
            _wf_node(id="OLD", produces=["a"], planned_duration_sec=60, schedule=_weekdays_at(12 * 60)),
            _wf_node(id="C", consumes=["a"], schedule=_weekdays_at(23 * 60 + 10)),
        )
        found = [c for c in detect_workflow_conflicts(graph) if c["type"] == "backwards_ordering"]
        assert [(c["job_id"], c["related"]) for c in found] == [("C", "LATE")]

    def test_crons_firing_more_than_once_a_day_take_no_part(self):
        graph = _wf_graph(
            _wf_node(id="P", produces=["a"], planned_duration_sec=600, schedule={"weekdays": [0, 1, 2, 3, 4], "minute_of_day": None}),
            _wf_node(id="C", consumes=["a"], schedule=_weekdays_at(4 * 60)),
        )
        assert not [c for c in detect_workflow_conflicts(graph) if c["type"] in ("overlap_risk", "backwards_ordering")]

    def test_one_conflict_per_job_pair_naming_every_artifact(self):
        graph = _wf_graph(
            _wf_node(id="P", label="Prod", produces=["a", "b"], planned_duration_sec=1800, schedule=_weekdays_at(60)),
            _wf_node(id="C", label="Cons", consumes=["a", "b"], schedule=_weekdays_at(70)),
        )
        found = [c for c in detect_workflow_conflicts(graph) if c["type"] == "overlap_risk"]
        assert len(found) == 1 and "a, b" in found[0]["message"]

    def test_overlap_is_judged_by_the_latest_run_not_the_mean(self):
        graph = _wf_graph(
            _wf_node(id="P", label="Prod", produces=["a"], avg_duration_sec=600, planned_duration_sec=1800, schedule=_weekdays_at(60)),
            _wf_node(id="C", label="Cons", consumes=["a"], schedule=_weekdays_at(80)),
        )
        found = [c for c in detect_workflow_conflicts(graph) if c["type"] == "overlap_risk"]
        assert found and "latest run took ~30 min" in found[0]["message"]


class TestJobStatus:
    def test_disabled(self):
        assert _job_status(_wf_node(enabled=False))[0] == "disabled"

    def test_error_is_red(self):
        assert _job_status(_wf_node(enabled=True, last_status="error"))[0] == "red"

    def test_never_run_is_amber(self):
        status, reason = _job_status(_wf_node(enabled=True, last_run=None))
        assert status == "amber" and reason == "never_run"

    def test_recent_run_is_green(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        status, _ = _job_status(_wf_node(enabled=True, last_run=now, schedule={"weekdays": [0, 1, 2, 3, 4], "minute_of_day": 60}))
        assert status == "green"

    def test_overdue_is_red(self):
        status, reason = _job_status(_wf_node(enabled=True, last_run="2020-01-01 00:00", schedule={"weekdays": [0, 1, 2, 3, 4], "minute_of_day": 60}))
        assert status == "red" and reason == "overdue"

    def test_monthly_job_no_schedule_is_green_despite_age(self):
        old_run = "2026-06-01 06:00:00"
        status, _ = _job_status(_wf_node(enabled=True, last_run=old_run, schedule=None))
        assert status == "green"


def _utc_ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _chained_node(last_run, parent_success, avg_duration_sec=None):
    return _wf_node(enabled=True, last_run=last_run, chained_from="quant_analysis_job",
                    chained_from_label="Quantamental Analysis Engine",
                    chained_from_last_success=parent_success, avg_duration_sec=avg_duration_sec)


class TestChainedJobStatus:
    def test_parent_success_after_last_run_beyond_grace_is_overdue(self):
        node = _chained_node(_utc_ago(days=1), _utc_ago(hours=2))
        assert _job_status(node) == ("red", "overdue")

    def test_parent_success_within_grace_is_green(self):
        node = _chained_node(_utc_ago(days=1), _utc_ago(minutes=30))
        assert _job_status(node) == ("green", "ok")

    def test_no_parent_success_is_green(self):
        assert _job_status(_chained_node(_utc_ago(days=3), None)) == ("green", "ok")

    def test_parent_success_before_last_run_is_green(self):
        assert _job_status(_chained_node(_utc_ago(hours=3), _utc_ago(hours=5))) == ("green", "ok")

    def test_long_average_duration_widens_the_grace(self):
        parent = _utc_ago(hours=2)
        assert _job_status(_chained_node(_utc_ago(days=1), parent, avg_duration_sec=1800)) == ("red", "overdue")
        assert _job_status(_chained_node(_utc_ago(days=1), parent, avg_duration_sec=4000)) == ("green", "ok")

    def test_never_run_is_still_amber(self):
        assert _job_status(_chained_node(None, _utc_ago(hours=5))) == ("amber", "never_run")

    def test_graph_takes_the_parent_success_time_only_from_a_successful_parent_run(self):
        ok_time, err_time = _utc_ago(hours=2), _utc_ago(hours=1)
        conn = _db_module.get_connection()
        try:
            for status, ran in (("success", ok_time), ("error", err_time)):
                conn.execute(
                    "INSERT INTO scheduler_run_log (job_id, last_run, last_status) VALUES ('quant_analysis_job', ?, ?) "
                    "ON CONFLICT(job_id) DO UPDATE SET last_run = excluded.last_run, last_status = excluded.last_status",
                    (ran, status))
                conn.commit()
                node = next(n for n in build_workflow_graph()["nodes"] if n["id"] == "sector_relative_momentum_job")
                assert node["chained_from_last_success"] == (ok_time if status == "success" else None)
        finally:
            conn.close()


class TestChainedJobConflictText:
    def test_overdue_names_the_parents_last_successful_run(self):
        node = _chained_node("2026-01-01 00:00:00", "2026-01-02 00:00:00")
        node.update(status="red", status_reason="overdue", id="C", label="Sector-Relative Momentum")
        found = [c for c in detect_workflow_conflicts({"nodes": [node], "edges": []}) if c["type"] == "stale_never_run"]
        assert len(found) == 1 and found[0]["severity"] == "warning"
        assert "did not run after Quantamental Analysis Engine's last successful run (2026-01-02 00:00:00)" in found[0]["message"]
        assert "2026-01-01 00:00:00" in found[0]["message"]

    def test_never_run_says_it_runs_after_the_parent(self):
        node = _chained_node(None, None)
        node.update(status="amber", status_reason="never_run", id="C", label="Sector-Relative Momentum")
        found = [c for c in detect_workflow_conflicts({"nodes": [node], "edges": []}) if c["type"] == "stale_never_run"]
        assert found[0]["message"] == "Sector-Relative Momentum is enabled and runs after Quantamental Analysis Engine but has never recorded a run."

    def test_never_run_scheduled_job_keeps_the_scheduled_text(self):
        node = _wf_node(id="S", label="Sched", status="amber", status_reason="never_run")
        found = [c for c in detect_workflow_conflicts({"nodes": [node], "edges": []}) if c["type"] == "stale_never_run"]
        assert "is enabled and scheduled but has never recorded a run" in found[0]["message"]


class TestScheduledRunHistory:
    def test_successful_scheduled_run_is_recorded(self):
        assert _with_job_source("dur_job", lambda: "done")() == "done"
        runs = get_all_job_last_runs()
        assert runs["dur_job"]["last_status"] == "success"
        assert runs["dur_job"]["last_duration_sec"] is not None
        assert runs["dur_job"]["avg_duration_sec"] is not None
        assert get_job_run_history("dur_job")[0]["trigger_source"] == "scheduled"

    def test_logged_error_marks_scheduled_run_as_failed(self):
        def report_failure():
            log_sched_notification("Error", "scheduled failure")

        _with_job_source("err_job", report_failure)()
        history = get_job_run_history("err_job")
        assert history[0]["status"] == "error"
        assert history[0]["error_detail"] == "scheduled failure"

    def test_listener_finishes_model_retraining(self):
        with patch("scheduling.scheduler_engine._finish_model_retraining") as finish:
            _on_job_event(_Evt(EVENT_JOB_EXECUTED, "model_job"))
        finish.assert_called_once_with("model_job")


class TestManualRunHistory:
    def test_successful_manual_run_is_recorded(self):
        assert run_manual_job("manual_job", lambda value: value + 1, 4) == 5
        history = get_job_run_history("manual_job")
        assert len(history) == 1
        assert history[0]["trigger_source"] == "manual"
        assert history[0]["status"] == "success"
        assert history[0]["error_detail"] is None

    def test_failed_manual_run_records_error_and_reraises(self):
        def fail():
            raise RuntimeError("manual failure")

        with pytest.raises(RuntimeError, match="manual failure"):
            run_manual_job("manual_error_job", fail)

        history = get_job_run_history("manual_error_job")
        assert history[0]["status"] == "error"
        assert history[0]["error_detail"] == "manual failure"

    def test_history_limit_is_capped_at_twenty(self):
        for _ in range(25):
            run_manual_job("limited_job", lambda: None)
        assert len(get_job_run_history("limited_job", limit=100)) == 20


class TestManualRunGuard:
    def _hold(self, job_id, source_runner):
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            release.wait(5)
            return "done"

        result = {}
        thread = threading.Thread(target=lambda: result.update(value=source_runner(job_id, work)))
        thread.start()
        assert started.wait(5)
        return thread, release, result

    def test_manual_run_is_refused_while_a_manual_run_is_in_progress(self):
        thread, release, _ = self._hold("guard_manual", lambda jid, fn: run_manual_job(jid, fn))
        try:
            assert is_job_running("guard_manual")
            assert "guard_manual" in _sched_module._running_job_since
            ran = []
            assert run_manual_job("guard_manual", lambda: ran.append(1)) is None
            assert ran == []
        finally:
            release.set()
            thread.join(5)
        assert not is_job_running("guard_manual")
        assert "guard_manual" not in _sched_module._running_job_since
        assert len(get_job_run_history("guard_manual")) == 1

    def test_manual_run_is_refused_while_a_scheduled_run_is_in_progress(self):
        thread, release, _ = self._hold("guard_sched", lambda jid, fn: _with_job_source(jid, fn)())
        try:
            assert is_job_running("guard_sched")
            assert run_manual_job("guard_sched", lambda: "x") is None
        finally:
            release.set()
            thread.join(5)

    def test_scheduled_run_is_not_blocked_by_a_manual_run(self):
        thread, release, _ = self._hold("guard_sched_2", lambda jid, fn: run_manual_job(jid, fn))
        try:
            since = _sched_module._running_job_since["guard_sched_2"]
            assert _with_job_source("guard_sched_2", lambda: "ran")() == "ran"
            assert is_job_running("guard_sched_2")
            assert _sched_module._running_job_since["guard_sched_2"] == since
        finally:
            release.set()
            thread.join(5)
        assert not is_job_running("guard_sched_2")
        assert "guard_sched_2" not in _sched_module._running_job_since

    def test_guard_is_released_when_the_job_raises(self):
        def fail():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            run_manual_job("guard_fail", fail)
        assert not is_job_running("guard_fail")
        assert run_manual_job("guard_fail", lambda: "again") == "again"

    def test_guard_is_released_when_the_memory_reading_raises(self, monkeypatch):
        def unreadable():
            raise OSError("no /proc")

        log_memory = MagicMock()
        monkeypatch.setattr(_sched_module.memory_helpers, "log_job_memory", log_memory)
        ran = []
        with monkeypatch.context() as broken:
            broken.setattr(_sched_module.memory_helpers, "rss_mib", unreadable)
            with pytest.raises(OSError):
                _sched_module._run_tracked_job("guard_rss", "scheduled", lambda: ran.append("scheduled"))
        assert ran == []
        assert not is_job_running("guard_rss")
        assert _sched_module.current_job_source() is None
        [record] = get_job_run_history("guard_rss")
        assert (record["status"], record["trigger_source"], record["error_detail"]) == ("error", "scheduled", "no /proc")
        log_memory.assert_not_called()
        assert run_manual_job("guard_rss", lambda: "again") == "again"
        log_memory.assert_called_once()

    def test_an_exception_without_a_message_is_recorded_as_an_error(self):
        def silent():
            raise MemoryError()

        with pytest.raises(MemoryError):
            _sched_module._run_tracked_job("guard_silent", "scheduled", silent)
        [record] = get_job_run_history("guard_silent")
        assert (record["status"], record["error_detail"]) == ("error", "MemoryError")

    def test_other_jobs_are_unaffected(self):
        thread, release, _ = self._hold("guard_a", lambda jid, fn: run_manual_job(jid, fn))
        try:
            assert run_manual_job("guard_b", lambda: "b") == "b"
        finally:
            release.set()
            thread.join(5)


class TestModelRetrainingQueue:
    def setup_method(self):
        _sched_module._model_retraining_queue.clear()
        _sched_module._model_retraining_queued.clear()
        _sched_module._model_retraining_current = None

    def teardown_method(self):
        _sched_module._model_retraining_queue.clear()
        _sched_module._model_retraining_queued.clear()
        _sched_module._model_retraining_current = None

    def test_jobs_are_deduplicated_and_dispatched_sequentially(self):
        runners = {
            "ml_training_job": MagicMock(),
            "anomaly_training_job": MagicMock(),
        }
        with (
            patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, runners, clear=True),
            patch.object(_sched_module.scheduler, "get_job", return_value=MagicMock()),
            patch.object(_sched_module.scheduler, "modify_job") as modify_job,
            patch.object(_sched_module.scheduler, "pause_job") as pause_job,
            patch.object(_sched_module, "notify"),
        ):
            _sched_module.queue_model_retraining(
                "ml_training_job",
                "/tmp/ml_ensemble.joblib",
                "1.9.0",
            )
            _sched_module.queue_model_retraining(
                "anomaly_training_job",
                "/tmp/AAPL.joblib",
                "1.9.0",
            )
            _sched_module.queue_model_retraining(
                "anomaly_training_job",
                "/tmp/MSFT.joblib",
                "1.9.0",
            )

            assert _sched_module._model_retraining_current == "ml_training_job"
            assert _sched_module._model_retraining_queue == ["anomaly_training_job"]
            assert modify_job.call_count == 1
            pause_job.assert_called_once_with("anomaly_training_job")

            _sched_module._finish_model_retraining("ml_training_job")

            assert _sched_module._model_retraining_current == "anomaly_training_job"
            assert _sched_module._model_retraining_queue == []
            assert modify_job.call_count == 2


    def test_quant_analysis_is_only_notified_never_queued_or_paused(self):
        with (
            patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, {"quant_analysis_job": MagicMock()}, clear=True),
            patch.object(_sched_module.scheduler, "get_job", return_value=MagicMock()),
            patch.object(_sched_module.scheduler, "modify_job") as modify_job,
            patch.object(_sched_module.scheduler, "pause_job") as pause_job,
            patch.object(_sched_module, "notify") as notify,
        ):
            _sched_module.queue_model_retraining("quant_analysis_job", "/tmp/stress.joblib", "1.9.0")

        assert _sched_module._model_retraining_queue == []
        assert _sched_module._model_retraining_current is None
        modify_job.assert_not_called()
        pause_job.assert_not_called()
        assert notify.call_count == 1
        assert "next scheduled run" in notify.call_args.args[2]

    def test_held_dispatch_waits_then_runs_the_shortest_family_first(self):
        durations = {"ml_training_job": {"avg_duration_sec": 9000.0}, "anomaly_training_job": {"avg_duration_sec": 120.0}, "ml_backfill_job": {}}
        runners = {job_id: MagicMock() for job_id in durations}
        with (
            patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, runners, clear=True),
            patch.object(_sched_module, "get_all_job_last_runs", return_value=durations),
            patch.object(_sched_module.scheduler, "get_job", return_value=MagicMock()),
            patch.object(_sched_module.scheduler, "modify_job") as modify_job,
            patch.object(_sched_module.scheduler, "pause_job"),
            patch.object(_sched_module, "notify"),
            patch.object(_sched_module, "_model_retraining_held", True),
        ):
            for job_id in ("ml_training_job", "ml_backfill_job", "anomaly_training_job"):
                _sched_module.queue_model_retraining(job_id, "/tmp/m.joblib", "1.9.0")

            modify_job.assert_not_called()
            assert _sched_module._model_retraining_current is None
            assert _sched_module._model_retraining_queue == ["anomaly_training_job", "ml_training_job", "ml_backfill_job"]

        with (
            patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, runners, clear=True),
            patch.object(_sched_module.scheduler, "get_job", return_value=MagicMock()),
            patch.object(_sched_module.scheduler, "modify_job") as modify_job,
        ):
            _sched_module._dispatch_next_model_retraining()
            assert _sched_module._model_retraining_current == "anomaly_training_job"
            assert modify_job.call_args.args[0] == "anomaly_training_job"

    def test_startup_guard_holds_dispatch_until_the_scan_has_queued_everything(self):
        durations = {"ml_training_job": {"avg_duration_sec": 9000.0}, "anomaly_training_job": {"avg_duration_sec": 120.0}}
        runners = {job_id: MagicMock() for job_id in durations}
        seen_current = []

        def scan():
            _sched_module.queue_model_retraining("ml_training_job", "/tmp/a.joblib", "1.9.0")
            seen_current.append(_sched_module._model_retraining_current)
            _sched_module.queue_model_retraining("anomaly_training_job", "/tmp/b.joblib", "1.9.0")
            seen_current.append(_sched_module._model_retraining_current)

        with (
            patch.dict(_sched_module._MODEL_RETRAIN_RUNNERS, runners, clear=True),
            patch.object(_sched_module, "get_all_job_last_runs", return_value=durations),
            patch.object(_sched_module.scheduler, "get_job", return_value=MagicMock()),
            patch.object(_sched_module.scheduler, "modify_job"),
            patch.object(_sched_module.scheduler, "pause_job"),
            patch.object(_sched_module, "notify"),
            patch("ml.model_compatibility_engine.set_retraining_callback"),
            patch("ml.model_compatibility_engine.scan_model_compatibility", side_effect=scan),
        ):
            _sched_module.start_model_compatibility_guard()

        assert seen_current == [None, None]
        assert _sched_module._model_retraining_current == "anomaly_training_job"
        assert _sched_module._model_retraining_queue == ["ml_training_job"]
        assert _sched_module._model_retraining_held is False


# ---------------------------------------------------------------------------
# Canonical job naming — one name per job across all surfaces
# ---------------------------------------------------------------------------

# Code-style / title-cased variants that must NOT be a canonical display name.
_FORBIDDEN_DISPLAY_NAMES = {
    "Update Pipeline", "Intraday Orchestrator", "ML Global Training", "Anomaly Training",
    "Overnight Quant Scan", "Ml Training", "Ml Backfill",
    "Quant Engine", "Quant Analysis",
}


_OLD_MESSAGE_NAMES = (
    "Overnight Quant Scan", "ML Historical Backfill", "ML Global Training", "Fundamentals Profiler", "Index Scraper",
    "Freetrade Sync", "Macro Calendar Update", "Macro Data Update", "Anomaly Training",
)


def test_job_messages_do_not_spell_out_old_job_names():
    """Job messages take the name from job_label(), never from a literal."""
    source = Path(__file__).resolve().parents[2] / "scheduling" / "scheduler_jobs.py"
    calls = [
        node for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "log_sched_notification"
    ]
    assert calls
    leaked = [
        (const.lineno, const.value)
        for call in calls for const in ast.walk(call)
        if isinstance(const, ast.Constant) and isinstance(const.value, str)
        and any(name in const.value for name in _OLD_MESSAGE_NAMES)
    ]
    assert leaked == []


class TestCanonicalJobNames:
    def test_every_config_key_maps_to_a_known_job(self):
        bad = [k for k, jid in CONFIG_KEY_TO_JOB.items() if jid not in JOB_GRAPH]
        assert bad == [], f"CONFIG_KEY_TO_JOB points at unknown job ids: {bad}"

    def test_display_name_for_config_key_resolves(self):
        assert display_name_for_config_key("ML_TRAINING") == "Global Model Training (Walk-Forward)"
        assert display_name_for_config_key("QUANT_ENGINE") == "Daily Quant Screener (Portfolio & Watchlist)"
        assert display_name_for_config_key("CRASH_ALERTS") == "Crash & Moonshot Alerts"

    def test_scheduler_display_names_cover_all_scheduling_config_keys(self):
        """Every SCHEDULING key in config resolves to a canonical name (no title-case fallback)."""
        scheduling = _config_module.load_config().get("SCHEDULING", {})
        names = scheduler_display_names()
        unmapped = [k for k in scheduling if k not in names]
        assert unmapped == [], f"SCHEDULING keys with no canonical display name: {unmapped}"

    def test_no_forbidden_variant_is_a_canonical_label(self):
        labels = {m["label"] for m in JOB_GRAPH.values()}
        leaked = labels & _FORBIDDEN_DISPLAY_NAMES
        assert leaked == set(), f"Code-style variants used as canonical labels: {leaked}"

    def test_active_job_name_comes_from_job_graph(self):
        """The Active-Jobs panel must show the canonical label, not a code-style literal."""
        captured = {}

        def _fake_training():
            captured.update(get_active_jobs())

        with patch("scheduling.scheduler_jobs.run_ml_training_children", _fake_training):
            _sched_module.run_ml_training()
        assert "Global Model Training (Walk-Forward)" in captured
        assert "ML Global Training" not in captured

    def test_training_runner_reports_success_only_when_the_child_finished(self):
        with patch("scheduling.scheduler_jobs.run_ml_training_children") as child, patch("scheduling.scheduler_engine.notify") as notify:
            _sched_module.run_ml_training()
        child.assert_called_once_with()
        assert [c.args[1] for c in notify.call_args_list] == ["Scheduler", "Success"]

    def test_training_runner_records_a_failed_child_as_an_error_not_a_success(self):
        from job_process import ChildJobFailed

        with patch("scheduling.scheduler_jobs.run_ml_training_children", side_effect=ChildJobFailed("the training process was killed (signal 9)")), \
                patch("scheduling.scheduler_engine.notify") as notify:
            run_manual_job("ml_training_job", _sched_module.run_ml_training)
        row = get_job_run_history("ml_training_job")[0]
        assert row["status"] == "error"
        assert "signal 9" in row["error_detail"]
        texts = [c.args[2] for c in notify.call_args_list]
        assert not any("completed successfully" in t for t in texts)


class TestFormerlyUntrackedManualTriggers:
    """Pairs-spread universe, pattern-detection backfill, market-regime run and the ETF predictor run/fill-actuals
    triggers run through run_manual_job: guarded by a job id, listed in the manifest and written to run history."""

    def test_new_manual_entries_are_non_job_nodes_with_canonical_labels(self):
        nodes = {n["id"]: n for n in build_workflow_graph()["nodes"]}
        assert nodes["pattern_detection_backfill_source"]["label"] == "Pattern Detection (historical backfill)"
        assert nodes["market_regime_hmm_source"]["label"] == "Market Regime (HMM)"
        for node_id in ("pattern_detection_backfill_source", "market_regime_hmm_source"):
            assert nodes[node_id]["status"] == "manual"

    def test_dynamic_etf_ids_resolve_to_their_graph_label(self):
        assert job_label("etf_predictor_7_pre_job") == "ETF Price Predictor #7 (pre-open)"
        assert job_label("etf_predictor_12_post_job") == "ETF Price Predictor #12 (post-close)"

    def test_backfill_runner_is_guarded_named_and_recorded(self):
        seen = {}

        def _fake_backfill():
            seen["active"] = dict(get_active_jobs())
            seen["running"] = is_job_running("pattern_detection_backfill_source")
            return 3

        with patch("patterns.pattern_detection_engine.backfill_historical_patterns", _fake_backfill):
            run_manual_job("pattern_detection_backfill_source", _sched_module.run_pattern_detection_backfill_job)

        assert "Pattern Detection (historical backfill)" in seen["active"]
        assert seen["running"] is True
        assert not is_job_running("pattern_detection_backfill_source")
        row = get_job_run_history("pattern_detection_backfill_source")[0]
        assert (row["trigger_source"], row["status"]) == ("manual", "success")

    def test_backfill_runner_failure_is_recorded_as_error(self):
        with patch("patterns.pattern_detection_engine.backfill_historical_patterns", side_effect=RuntimeError("boom")):
            run_manual_job("pattern_detection_backfill_source", _sched_module.run_pattern_detection_backfill_job)
        row = get_job_run_history("pattern_detection_backfill_source")[0]
        assert row["status"] == "error"
        assert "boom" in row["error_detail"]

    def test_market_regime_runner_records_success(self):
        result = {"label": "Bull", "date": "2026-10-14", "state": 0, "probability": 0.9}
        with patch("macro.regime_engine.run_price_regime_hmm", return_value=result):
            run_manual_job("market_regime_hmm_source", _sched_module.run_market_regime_hmm_job)
        row = get_job_run_history("market_regime_hmm_source")[0]
        assert (row["trigger_source"], row["status"]) == ("manual", "success")

    def test_market_regime_runner_records_an_empty_result_as_error(self):
        with patch("macro.regime_engine.run_price_regime_hmm", return_value={}):
            run_manual_job("market_regime_hmm_source", _sched_module.run_market_regime_hmm_job)
        row = get_job_run_history("market_regime_hmm_source")[0]
        assert row["status"] == "error"
        assert "no result" in row["error_detail"]

    def test_universe_csv_import_is_a_non_job_node_with_the_settings_label(self):
        node = {n["id"]: n for n in build_workflow_graph()["nodes"]}["universe_csv_import_source"]
        assert node["label"] == "Manual Local File Import"
        assert node["status"] == "manual"

    def test_universe_csv_import_runner_is_guarded_named_and_recorded(self):
        seen = {}

        def _fake_scan(tickers, scan_type="daily"):
            seen["active"] = dict(get_active_jobs())
            seen["running"] = is_job_running("universe_csv_import_source")
            seen["args"] = (list(tickers), scan_type)

        with patch("scheduling.scheduler_jobs.run_daily_quant_scan", _fake_scan):
            run_manual_job("universe_csv_import_source", _sched_module.run_universe_csv_import_scan, ["AAA", "BBB"])

        assert "Manual Local File Import" in seen["active"]
        assert seen["running"] is True
        assert seen["args"] == (["AAA", "BBB"], "sideload")
        assert not is_job_running("universe_csv_import_source")
        row = get_job_run_history("universe_csv_import_source")[0]
        assert (row["trigger_source"], row["status"]) == ("manual", "success")

    def test_universe_csv_import_runner_failure_is_recorded_as_error(self):
        with patch("scheduling.scheduler_jobs.run_daily_quant_scan", side_effect=RuntimeError("scan boom")):
            run_manual_job("universe_csv_import_source", _sched_module.run_universe_csv_import_scan, ["AAA"])
        row = get_job_run_history("universe_csv_import_source")[0]
        assert row["status"] == "error"
        assert "scan boom" in row["error_detail"]
        assert not is_job_running("universe_csv_import_source")

    def test_etf_run_uses_the_scheduled_pre_job_id_and_name(self):
        seen = {}

        def _fake_prediction(config_id):
            seen["active"] = dict(get_active_jobs())
            seen["running"] = is_job_running("etf_predictor_41_pre_job")
            return {"status": "success", "predicted_price": 10.0, "predicted_change_pct": 1.0,
                    "signal_source": "basket", "next_open_date": "2026-10-16", "etf_info": {"name": "TST"}}

        with patch("ml.etf_predictor_engine.run_prediction", _fake_prediction):
            run_manual_job("etf_predictor_41_pre_job", _sched_module.run_etf_predictor_job, 41, False)

        assert "ETF Price Predictor #41 (pre-open)" in seen["active"]
        assert seen["running"] is True
        row = get_job_run_history("etf_predictor_41_pre_job")[0]
        assert (row["trigger_source"], row["status"]) == ("manual", "success")

    def test_etf_fill_actuals_runner_only_fills_and_uses_the_post_job_id(self):
        seen = {}

        def _fake_fill(config_id):
            seen["running"] = is_job_running("etf_predictor_42_post_job")

        with patch("ml.etf_predictor_engine.fill_actuals_for_config", _fake_fill), \
             patch("ml.etf_predictor_engine.run_prediction") as run_prediction:
            run_manual_job("etf_predictor_42_post_job", _sched_module.run_etf_predictor_fill_actuals_job, 42)

        run_prediction.assert_not_called()
        assert seen["running"] is True
        assert get_job_run_history("etf_predictor_42_post_job")[0]["status"] == "success"

    def test_etf_fill_actuals_failure_is_recorded_as_error(self):
        with patch("ml.etf_predictor_engine.fill_actuals_for_config", side_effect=RuntimeError("no rows")):
            run_manual_job("etf_predictor_43_post_job", _sched_module.run_etf_predictor_fill_actuals_job, 43)
        row = get_job_run_history("etf_predictor_43_post_job")[0]
        assert row["status"] == "error"
        assert "no rows" in row["error_detail"]


class TestExtendedHoursQuoteRefreshJob:
    """The scheduled refresh of held tickers in a US pre/post-market session, which no page load or poll does on a schedule."""

    def test_runner_fetches_the_extended_hours_tickers_and_records_the_run(self):
        calls = {}

        def fake_select(tickers, refresh_rate, extended_hours_only=False):
            calls["select"] = (list(tickers), refresh_rate, extended_hours_only)
            return ["ZZEXTJOB"]

        with patch("scheduling.scheduler_jobs.held_tickers_lightweight", return_value=["ZZEXTJOB", "ZZOTHER"]), \
             patch("scheduling.scheduler_jobs.tickers_needing_refresh", fake_select), \
             patch("scheduling.scheduler_jobs.fetch_and_save_pulse") as fetch:
            _sched_module.run_extended_hours_quote_refresh()

        assert calls["select"][0] == ["ZZEXTJOB", "ZZOTHER"] and calls["select"][2] is True
        fetch.assert_called_once_with(["ZZEXTJOB"])
        assert _sched_module.get_all_job_last_runs()["extended_hours_quote_refresh_job"]["last_run"]

    def test_runner_does_not_fetch_when_nothing_is_due(self):
        with patch("scheduling.scheduler_jobs.held_tickers_lightweight", return_value=["ZZEXTJOB"]), \
             patch("scheduling.scheduler_jobs.tickers_needing_refresh", return_value=[]), \
             patch("scheduling.scheduler_jobs.fetch_and_save_pulse") as fetch:
            _sched_module.run_extended_hours_quote_refresh()
        fetch.assert_not_called()

    def test_runner_reports_a_failure_under_its_canonical_label_and_still_records_the_run(self):
        seen = []
        with patch("scheduling.scheduler_jobs.held_tickers_lightweight", side_effect=RuntimeError("db locked")), \
             patch("scheduling.scheduler_jobs.log_sched_notification", lambda kind, text: seen.append((kind, text))):
            _sched_module.run_extended_hours_quote_refresh()
        assert seen == [("Error", "Extended-Hours Quote Refresh failed: db locked")]
        assert _sched_module.get_all_job_last_runs()["extended_hours_quote_refresh_job"]["last_run"]

    def test_job_is_scheduled_every_ten_minutes_on_weekdays_in_utc_with_its_canonical_label(self):
        reload_scheduler()
        job = _sched_module.scheduler.get_job("extended_hours_quote_refresh_job")
        assert job is not None
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "8-23", "4-59/10")
        assert str(job.trigger.timezone) == "UTC"
        assert job_label("extended_hours_quote_refresh_job") == "Extended-Hours Quote Refresh"
        node = next(n for n in build_workflow_graph()["nodes"] if n["id"] == "extended_hours_quote_refresh_job")
        assert node["label"] == "Extended-Hours Quote Refresh"


class TestLastSuccessFinishedAt:
    def _run(self, job_id, finished_at, status):
        conn = _db_module.get_connection()
        conn.execute(
            "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, 'scheduled', ?)",
            (job_id, finished_at, finished_at, status),
        )
        conn.commit()
        conn.close()

    def test_the_latest_success_is_returned_and_error_rows_are_ignored(self):
        self._run("freshness_job", "2026-11-27 10:00:00", "success")
        self._run("freshness_job", "2026-11-28 10:00:00", "success")
        self._run("freshness_job", "2026-11-29 10:00:00", "error")
        self._run("other_job", "2026-11-30 10:00:00", "success")
        assert _sched_module.last_success_finished_at("freshness_job") == "2026-11-28 10:00:00"

    def test_a_job_with_only_errors_or_no_history_is_none(self):
        self._run("freshness_job", "2026-11-29 10:00:00", "error")
        assert _sched_module.last_success_finished_at("freshness_job") is None
        assert _sched_module.last_success_finished_at("never_ran_job") is None


class TestLastDueRunEpoch:
    def _schedule(self, monkeypatch, trigger):
        monkeypatch.setattr(_sched_module.scheduler, "get_job", lambda job_id: MagicMock(trigger=trigger) if job_id == "due_job" else None)

    def _epoch(self, *moment):
        return datetime(*moment, tzinfo=timezone.utc).timestamp()

    def test_an_interval_trigger_gives_its_latest_fire_at_or_before_now(self, monkeypatch):
        from apscheduler.triggers.interval import IntervalTrigger
        self._schedule(monkeypatch, IntervalTrigger(hours=4, start_date=datetime(2026, 11, 1, tzinfo=timezone.utc)))
        now = datetime(2026, 11, 29, 10, 30, tzinfo=timezone.utc)
        assert _sched_module.last_due_run_epoch("due_job", now=now) == self._epoch(2026, 11, 29, 8)
        assert _sched_module.last_due_run_epoch("due_job", now=datetime(2026, 11, 29, 12, tzinfo=timezone.utc)) == self._epoch(2026, 11, 29, 12)

    def test_a_windowed_weekday_cron_skips_the_weekend_and_stops_at_the_window_end(self, monkeypatch):
        from apscheduler.triggers.cron import CronTrigger
        self._schedule(monkeypatch, CronTrigger(day_of_week="mon-fri", hour="8-20/4", minute=0, timezone="Europe/London"))
        saturday = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        assert _sched_module.last_due_run_epoch("due_job", now=saturday) == self._epoch(2026, 11, 27, 20)
        wednesday = datetime(2026, 11, 25, 13, tzinfo=timezone.utc)
        assert _sched_module.last_due_run_epoch("due_job", now=wednesday) == self._epoch(2026, 11, 25, 12)

    def test_an_hourly_window_trigger_gives_its_latest_run_with_its_minutes(self, monkeypatch):
        from scheduling.window_trigger import hourly_window_trigger
        self._schedule(monkeypatch, hourly_window_trigger("mon-fri", "08:00", "18:00", 5, 12, "Europe/London"))
        now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        assert _sched_module.last_due_run_epoch("due_job", now=now) == self._epoch(2026, 11, 27, 18, 12)

    def test_the_trigger_timezone_decides_the_utc_time(self, monkeypatch):
        from apscheduler.triggers.cron import CronTrigger
        self._schedule(monkeypatch, CronTrigger(hour=8, minute=0, timezone="Europe/London"))
        summer = datetime(2026, 7, 1, 12, tzinfo=timezone.utc)
        assert _sched_module.last_due_run_epoch("due_job", now=summer) == self._epoch(2026, 7, 1, 7)

    def test_a_jittered_trigger_gives_the_same_unjittered_slot_on_every_call(self, monkeypatch):
        """Google News Fetcher (jitter=120, mon-fri): on a Sunday every call must name Friday's 22:41 slot exactly,
        or a run that finished 54 s after the slot is randomly reported as behind; the live trigger keeps its jitter."""
        from apscheduler.triggers.cron import CronTrigger
        trigger = CronTrigger(day_of_week="mon-fri", hour="5-22", minute="11-59/30", timezone="Europe/London", jitter=120)
        self._schedule(monkeypatch, trigger)
        sunday = datetime(2026, 11, 29, 21, 11, tzinfo=timezone.utc)
        assert {_sched_module.last_due_run_epoch("due_job", now=sunday) for _ in range(50)} == {self._epoch(2026, 11, 27, 22, 41)}
        assert trigger.jitter == 120

    def test_not_scheduled_or_nothing_due_in_the_lookback_is_none(self, monkeypatch):
        from apscheduler.triggers.cron import CronTrigger
        now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        self._schedule(monkeypatch, CronTrigger(month=1, day=1, hour=8, timezone="UTC"))
        assert _sched_module.last_due_run_epoch("due_job", now=now) is None
        assert _sched_module.last_due_run_epoch("unscheduled_job", now=now) is None


class TestJobsBlockingRestart:
    def test_the_job_that_asks_does_not_block_itself_and_other_tracked_runs_do(self):
        seen = []

        def asking():
            seen.append(_sched_module.jobs_blocking_restart())
            run_manual_job("backup_job", lambda: seen.append(_sched_module.jobs_blocking_restart()))

        with patch.object(_sched_module, "_record_job_duration"):
            run_manual_job("scheduled_dependency_update_job", asking)

        assert seen[0] == []
        assert _sched_module.job_label("scheduled_dependency_update_job") in seen[1]
