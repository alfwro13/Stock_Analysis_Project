"""Freshness verdict (MCP-23): envelope and dated-part status on weekends and holidays, schedule_behind against a job's own trigger, pending features and their live-since mark."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

from constants import JOB_HANG_MIN_SECONDS
from scheduling import scheduler_engine
from db import helpers as db_helpers
from db.database import get_connection
from mcp_server import freshness
from mcp_server.envelope import dated_part, envelope
from scheduling.scheduler_manifest import job_label
from time_engine import exchange_had_session

pytestmark = pytest.mark.restore_tables("data_migrations", "scheduler_run_history")

LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc


def _utc(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _neighbours(today):
    def judge(exchange):
        def had(day):
            return exchange_had_session(exchange, day)
        return {
            "today": today, "trading_day": had(today),
            "last_session": next(d for d in (today - timedelta(days=n) for n in range(1, 15)) if had(d)),
            "next_session": next(d for d in (today + timedelta(days=n) for n in range(1, 15)) if had(d)),
        }
    return judge


def _verdict_on(day, **kwargs):
    with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), \
         patch("mcp_server.envelope.session_neighbours", side_effect=_neighbours(day)):
        return envelope({}, as_of=1_700_000_000.0, units={}, missing=[], **kwargs)


class TestEnvelopeVerdict:
    def test_a_saturday_is_market_closed_naming_both_markets(self):
        result = _verdict_on(date(2026, 11, 28))
        assert result["freshness"]["status"] == "market_closed"
        assert "LSE and NYSE are closed today" in result["freshness"]["reason"]
        assert "2026-11-27" in result["freshness"]["reason"] and "2026-11-30" in result["freshness"]["reason"]
        assert result["stale"] is False

    def test_a_uk_only_bank_holiday_names_lse_only(self):
        assert exchange_had_session("NYSE", date(2026, 12, 28)) and not exchange_had_session("LSE", date(2026, 12, 28))
        result = _verdict_on(date(2026, 12, 28))
        assert result["freshness"]["status"] == "market_closed"
        assert "LSE is closed today" in result["freshness"]["reason"]
        assert "NYSE" not in result["freshness"]["reason"]
        assert result["stale"] is False

    def test_a_us_only_holiday_names_nyse_only(self):
        assert exchange_had_session("LSE", date(2026, 11, 26)) and not exchange_had_session("NYSE", date(2026, 11, 26))
        result = _verdict_on(date(2026, 11, 26))
        assert result["freshness"]["status"] == "market_closed"
        assert "NYSE is closed today" in result["freshness"]["reason"]
        assert "LSE" not in result["freshness"]["reason"]
        assert result["stale"] is False

    def test_a_normal_weekday_is_current(self):
        result = _verdict_on(date(2026, 11, 25))
        assert result["freshness"]["status"] == "current"
        assert result["stale"] is False

    def test_behind_carries_the_reason_and_sets_stale_even_on_a_weekend(self):
        result = _verdict_on(date(2026, 11, 28), behind=True, behind_reason="2 held ticker(s) have a quote older than their exchange's session")
        assert result["freshness"]["status"] == "behind"
        assert result["freshness"]["reason"] == "2 held ticker(s) have a quote older than their exchange's session"
        assert result["stale"] is True

    def test_behind_without_a_reason_has_a_default_one(self):
        result = _verdict_on(date(2026, 11, 25), behind=True)
        assert result["freshness"]["status"] == "behind" and result["freshness"]["reason"]

    def test_an_explicit_not_behind_overrides_age_while_a_market_is_open(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="open"):
            result = envelope({}, as_of=1_700_000_000.0, units={}, missing=[], behind=False)
        assert result["stale"] is False and result["freshness"]["status"] != "behind"

    def test_a_dated_part_on_a_weekend_is_market_closed_and_not_stale(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), \
             patch("mcp_server.envelope.session_neighbours", side_effect=_neighbours(date(2026, 11, 28))):
            part = dated_part(1_700_000_000.0, {"x": 1}, stale_after=10 ** 9)
        assert part["freshness"]["status"] == "market_closed" and part["stale"] is False

    def test_a_dated_part_judged_by_its_job_uses_the_schedule(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), \
             patch("mcp_server.envelope.session_neighbours", side_effect=_neighbours(date(2026, 11, 25))), \
             patch("mcp_server.freshness.schedule_behind", return_value=True) as judged:
            part = dated_part(1_700_000_000.0, {}, job_id="quant_analysis_job")
        judged.assert_called_once_with("quant_analysis_job", 1_700_000_000.0, date_only=False, opened_on=None)
        assert part["stale"] is True and part["freshness"]["status"] == "behind"

    def test_a_date_only_part_is_judged_as_a_date(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), \
             patch("mcp_server.freshness.schedule_behind", return_value=False) as judged:
            dated_part(1_700_000_000.0, {}, as_of="2026-11-27", job_id="quant_analysis_job")
        assert judged.call_args.kwargs == {"date_only": True, "opened_on": None}

    def test_an_unscheduled_job_falls_back_to_the_age_limit(self):
        with patch("mcp_server.envelope.get_exchange_session_state", return_value="closed"), \
             patch("mcp_server.freshness.schedule_behind", return_value=None):
            part = dated_part(1_700_000_000.0, {}, stale_after=10, job_id="quant_analysis_job")
        assert part["stale"] is True


@pytest.fixture
def jobs(monkeypatch):
    registry = {}
    monkeypatch.setattr(scheduler_engine.scheduler, "get_job", lambda job_id: registry.get(job_id))
    monkeypatch.setattr("time_engine.get_user_tz", lambda: LONDON)
    return registry


@pytest.fixture
def clock(monkeypatch):
    real = scheduler_engine.last_due_run_epoch

    def set_now(now):
        monkeypatch.setattr("mcp_server.freshness.time", SimpleNamespace(time=lambda: now.timestamp()))
        monkeypatch.setattr(scheduler_engine, "last_due_run_epoch", lambda job_id, now=None, lookback_days=8, _now=now: real(job_id, now=now or _now, lookback_days=lookback_days))
    return set_now


def _job(**cron):
    return SimpleNamespace(trigger=CronTrigger(timezone=LONDON, **cron), next_run_time=None)


class TestScheduleBehind:
    def test_monday_before_the_first_weekday_run_is_not_behind_on_fridays_data(self, jobs, clock):
        jobs["news"] = _job(day_of_week="mon-fri", hour=8, minute=0)
        clock(_utc(2026, 11, 30, 7, 30))
        assert freshness.schedule_behind("news", _utc(2026, 11, 27, 18).timestamp()) is False
        assert freshness.schedule_behind("news", _utc(2026, 11, 26, 18).timestamp()) is True

    def test_sunday_with_a_daily_trigger_is_behind_on_fridays_data(self, jobs, clock):
        jobs["news"] = _job(day_of_week="*", hour=8, minute=0)
        clock(_utc(2026, 11, 29, 12))
        assert freshness.schedule_behind("news", _utc(2026, 11, 27, 18).timestamp()) is True
        assert freshness.schedule_behind("news", _utc(2026, 11, 29, 8, 1).timestamp()) is False

    def test_sunday_with_a_weekday_trigger_is_not_behind_on_fridays_data(self, jobs, clock):
        jobs["news"] = _job(day_of_week="mon-fri", hour=8, minute=0)
        clock(_utc(2026, 11, 29, 12))
        assert freshness.schedule_behind("news", _utc(2026, 11, 27, 18).timestamp()) is False

    def test_data_dated_by_us_sessions_is_judged_by_the_session_open_when_the_run_was_due(self, jobs, clock):
        jobs["mood"] = _job(day_of_week="mon-fri", hour=9, minute=30)
        clock(_utc(2026, 12, 23, 12))
        monday, tuesday = (_utc(2026, 12, day).timestamp() for day in (21, 22))
        assert freshness.schedule_behind("mood", tuesday, date_only=True) is True
        assert freshness.schedule_behind("mood", tuesday, date_only=True, opened_on="NYSE") is False
        assert freshness.schedule_behind("mood", monday, date_only=True, opened_on="NYSE") is True

    def test_inside_the_grace_after_a_due_time_the_previous_due_time_is_used(self, jobs, clock):
        jobs["news"] = _job(day_of_week="mon-fri", hour=8, minute=0)
        clock(_utc(2026, 11, 30, 8, 10))
        assert freshness.schedule_behind("news", _utc(2026, 11, 27, 18).timestamp()) is False
        assert freshness.schedule_behind("news", _utc(2026, 11, 26, 18).timestamp()) is True

    def test_after_the_grace_the_latest_due_time_counts(self, jobs, clock):
        jobs["news"] = _job(day_of_week="mon-fri", hour=8, minute=0)
        clock(_utc(2026, 11, 30, 8, 40))
        assert freshness.schedule_behind("news", _utc(2026, 11, 27, 18).timestamp()) is True
        assert freshness.schedule_behind("news", _utc(2026, 11, 30, 8, 5).timestamp()) is False

    def test_a_run_still_in_progress_after_the_grace_is_judged_by_the_run_before_it(self, jobs, clock, monkeypatch):
        jobs["weekly"] = _job(day_of_week="sat", hour=4, minute=0)
        clock(_utc(2026, 12, 19, 7))
        last_week, two_weeks_ago = _utc(2026, 12, 12, 6).timestamp(), _utc(2026, 12, 5, 6).timestamp()
        assert freshness.schedule_behind("weekly", last_week, lookback_days=35) is True
        monkeypatch.setattr(scheduler_engine, "is_job_running", lambda job_id: job_id == "weekly")
        assert freshness.schedule_behind("weekly", last_week, lookback_days=35) is False
        assert freshness.schedule_behind("weekly", two_weeks_ago, lookback_days=35) is True

    def test_a_run_that_probably_hangs_does_not_hide_the_missed_run(self, jobs, clock, monkeypatch):
        jobs["weekly"] = _job(day_of_week="sat", hour=4, minute=0)
        last_week = _utc(2026, 12, 12, 6).timestamp()
        monkeypatch.setitem(scheduler_engine._running_job_runs, "weekly", 1)
        monkeypatch.setitem(scheduler_engine._running_job_since, "weekly", _utc(2026, 12, 19, 4).timestamp())
        average = {"weekly": {"avg_duration_sec": 3 * 3600}}
        monkeypatch.setattr(scheduler_engine, "get_all_job_last_runs", lambda: average)
        clock(_utc(2026, 12, 19, 12, 59))
        assert freshness.schedule_behind("weekly", last_week) is False
        clock(_utc(2026, 12, 19, 13, 1))
        assert freshness.schedule_behind("weekly", last_week) is True
        average["weekly"]["avg_duration_sec"] = 60
        clock(_utc(2026, 12, 19, 9, 59))
        assert freshness.schedule_behind("weekly", last_week) is False
        clock(_utc(2026, 12, 19, 10, 1))
        assert freshness.schedule_behind("weekly", last_week) is True

    @pytest.mark.parametrize("runs", [{}, {"weekly": {"avg_duration_sec": None}}])
    def test_a_run_with_no_average_duration_is_overdue_past_the_minimum(self, monkeypatch, runs):
        monkeypatch.setitem(scheduler_engine._running_job_since, "weekly", 0.0)
        monkeypatch.setattr(scheduler_engine, "get_all_job_last_runs", lambda: runs)
        assert scheduler_engine.running_job_overdue("weekly", JOB_HANG_MIN_SECONDS) is False
        assert scheduler_engine.running_job_overdue("weekly", JOB_HANG_MIN_SECONDS + 1) is True

    def test_a_due_time_with_no_earlier_one_in_the_lookback_is_not_behind(self, jobs, clock):
        jobs["monthly"] = _job(day=30, hour=8, minute=0)
        clock(_utc(2026, 11, 30, 8, 10))
        assert freshness.schedule_behind("monthly", None) is False

    def test_an_unscheduled_job_is_none(self, jobs, clock):
        clock(_utc(2026, 11, 30, 12))
        assert freshness.schedule_behind("missing_job", _utc(2026, 11, 27).timestamp()) is None

    def test_a_job_with_nothing_due_in_the_lookback_is_none(self, jobs, clock):
        jobs["yearly"] = _job(month=1, day=1, hour=8)
        clock(_utc(2026, 11, 30, 12))
        assert freshness.schedule_behind("yearly", _utc(2026, 11, 27).timestamp()) is None

    def test_no_data_time_is_behind_once_a_run_was_due(self, jobs, clock):
        jobs["news"] = _job(day_of_week="mon-fri", hour=8, minute=0)
        clock(_utc(2026, 11, 30, 12))
        assert freshness.schedule_behind("news", None) is True


class TestScheduleBehindDateOnly:
    @pytest.fixture(autouse=True)
    def _nightly(self, jobs):
        jobs["quant"] = _job(day_of_week="mon-fri", hour=22, minute=0)

    def _date(self, year, month, day):
        return _utc(year, month, day).timestamp()

    def test_saturday_with_fridays_session_date_is_not_behind(self, clock):
        clock(_utc(2026, 11, 28, 12))
        assert freshness.schedule_behind("quant", self._date(2026, 11, 27), date_only=True) is False

    @pytest.mark.parametrize("day", [26, 25])
    def test_saturday_with_an_older_session_date_is_behind(self, clock, day):
        clock(_utc(2026, 11, 28, 12))
        assert freshness.schedule_behind("quant", self._date(2026, 11, day), date_only=True) is True

    def test_monday_before_the_job_runs_fridays_date_is_not_behind(self, clock):
        clock(_utc(2026, 11, 30, 12))
        assert freshness.schedule_behind("quant", self._date(2026, 11, 27), date_only=True) is False

    def test_monday_after_the_job_was_due_fridays_date_is_behind(self, clock):
        clock(_utc(2026, 11, 30, 23))
        assert freshness.schedule_behind("quant", self._date(2026, 11, 27), date_only=True) is True
        assert freshness.schedule_behind("quant", self._date(2026, 11, 30), date_only=True) is False

    def test_the_session_date_skips_a_us_only_holiday_when_lse_traded(self, clock):
        clock(_utc(2026, 11, 27, 12))
        assert freshness.schedule_behind("quant", self._date(2026, 11, 26), date_only=True) is False
        assert freshness.schedule_behind("quant", self._date(2026, 11, 25), date_only=True) is True


class TestAddedAfterLastRun:
    JOB = "forensic_scores_job"

    def _success(self, finished_at, job_id=None, trigger="scheduled"):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, ?, 'success')",
                (job_id or self.JOB, finished_at, finished_at, trigger),
            )
            conn.commit()
        finally:
            conn.close()

    @pytest.fixture(autouse=True)
    def _clean(self):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = ?", (self.JOB,))
            conn.commit()
        finally:
            conn.close()

    @pytest.fixture
    def daily(self, jobs, clock):
        jobs[self.JOB] = _job(day_of_week="*", hour=8, minute=0)
        clock(_utc(2026, 6, 1, 12))

    def test_a_job_without_a_success_has_reached_nobody_so_nothing_is_added_after_it(self, daily):
        assert freshness.added_after_last_run("2026-06-01 10:00:00", self.JOB) is False

    def test_a_ticker_added_after_the_last_success_is_added_after_it(self, daily):
        self._success("2026-06-01 10:00:00")
        assert freshness.added_after_last_run("2026-06-02 00:00:00", self.JOB) is True
        assert freshness.added_after_last_run("2026-06-02", self.JOB) is True

    def test_a_ticker_added_before_the_last_success_is_not(self, daily):
        self._success("2026-06-01 10:00:00")
        assert freshness.added_after_last_run("2026-05-31 23:00:00", self.JOB) is False

    def test_a_job_behind_its_schedule_does_not_reach_the_ticker_next(self, daily):
        self._success("2026-05-30 10:00:00")
        assert freshness.added_after_last_run("2026-06-01 11:00:00", self.JOB) is False

    def test_an_unscheduled_job_is_false(self, jobs, clock):
        clock(_utc(2026, 6, 1, 12))
        self._success("2026-06-01 10:00:00")
        assert freshness.added_after_last_run("2026-06-02 00:00:00", self.JOB) is False

    def test_a_manual_run_after_the_due_time_keeps_the_job_on_schedule(self, daily):
        self._success("2026-05-30 10:00:00")
        self._success("2026-06-01 09:00:00", trigger="manual")
        assert freshness.added_after_last_run("2026-06-01 11:00:00", self.JOB) is True

    def test_an_error_run_is_not_a_success(self, daily):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, '2026-06-01 10:00:00', '2026-06-01 10:00:00', 1.0, 'scheduled', 'error')",
                (self.JOB,),
            )
            conn.commit()
        finally:
            conn.close()
        assert freshness.added_after_last_run("2026-07-01 00:00:00", self.JOB) is False

    @pytest.mark.parametrize("since", [None, ""])
    def test_an_unknown_tracking_time_is_false(self, daily, since):
        self._success("2026-06-01 10:00:00")
        assert freshness.added_after_last_run(since, self.JOB) is False


class TestLastSuccessOnSchedule:
    A, B = "forensic_scores_job", "other_job"

    @pytest.fixture(autouse=True)
    def _setup(self, jobs, clock):
        jobs[self.A] = _job(day_of_week="*", hour=8, minute=0)
        jobs[self.B] = _job(day_of_week="*", hour=9, minute=0)
        clock(_utc(2026, 6, 1, 12))
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id IN (?, ?)", (self.A, self.B))
            conn.commit()
        finally:
            conn.close()

    def _success(self, job_id, finished_at):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, 'scheduled', 'success')",
                (job_id, finished_at, finished_at),
            )
            conn.commit()
        finally:
            conn.close()

    def test_the_newest_success_across_on_schedule_jobs_is_returned(self):
        self._success(self.A, "2026-06-01 10:00:00")
        self._success(self.B, "2026-06-01 11:00:00")
        assert freshness.last_success_on_schedule((self.A, self.B)) == "2026-06-01 11:00:00"

    def test_an_unscheduled_job_is_skipped(self):
        self._success(self.A, "2026-06-01 10:00:00")
        assert freshness.last_success_on_schedule((self.A, "missing_job")) == "2026-06-01 10:00:00"

    def test_only_unscheduled_jobs_give_none(self):
        assert freshness.last_success_on_schedule(("missing_job",)) is None

    def test_one_job_behind_gives_none(self):
        self._success(self.A, "2026-06-01 10:00:00")
        self._success(self.B, "2026-05-30 10:00:00")
        assert freshness.last_success_on_schedule((self.A, self.B)) is None


class TestStampOnSchedule:
    JOB = "news"

    @pytest.fixture(autouse=True)
    def _daily(self, jobs, clock):
        jobs[self.JOB] = _job(day_of_week="*", hour=8, minute=0)
        clock(_utc(2026, 6, 1, 12))

    def test_a_stamp_after_the_last_due_run_is_on_schedule(self):
        assert freshness.stamp_on_schedule("2026-06-01 07:30:00", self.JOB) is True

    def test_a_stamp_before_the_last_due_run_is_not(self):
        assert freshness.stamp_on_schedule("2026-06-01 06:00:00", self.JOB) is False

    def test_no_stamp_is_not(self):
        assert freshness.stamp_on_schedule(None, self.JOB) is False

    def test_an_unscheduled_job_is_not(self):
        assert freshness.stamp_on_schedule("2026-06-01 07:30:00", "missing_job") is False

    def test_a_monthly_trigger_is_reached_by_the_longer_lookback(self, jobs):
        jobs["monthly"] = _job(day=10, hour=8, minute=0)
        assert freshness.stamp_on_schedule("2026-05-10 08:00:00", "monthly") is True
        assert freshness.stamp_on_schedule("2026-05-10 06:00:00", "monthly") is False


class TestScheduleBehindLookback:
    def test_a_due_run_older_than_the_default_lookback_needs_lookback_days(self, jobs, clock):
        jobs["monthly"] = _job(day=10, hour=8, minute=0)
        clock(_utc(2026, 6, 25, 12))
        assert freshness.schedule_behind("monthly", None) is None
        assert freshness.schedule_behind("monthly", _utc(2026, 5, 1).timestamp(), lookback_days=35) is True
        assert freshness.schedule_behind("monthly", _utc(2026, 6, 10, 9).timestamp(), lookback_days=35) is False


class TestPending:
    FEATURE = "reverse_dcf"
    MARK = "feature_live:reverse_dcf"

    def _migration(self, applied_at):
        conn = get_connection()
        try:
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES (?, ?)", (self.MARK, applied_at))
            conn.commit()
        finally:
            conn.close()

    def _run(self, finished_at, status="success", job_id="quant_analysis_job"):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, 1.0, 'scheduled', ?)",
                (job_id, finished_at, finished_at, status),
            )
            conn.commit()
        finally:
            conn.close()

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM data_migrations WHERE name = ?", (self.MARK,))
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = 'quant_analysis_job'")
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(scheduler_engine.scheduler, "get_job", lambda job_id: SimpleNamespace(next_run_time=_utc(2026, 12, 1, 22), trigger=CronTrigger(hour=22, timezone=UTC)))
        monkeypatch.setattr(freshness, "time", SimpleNamespace(time=lambda: _utc(2026, 11, 29, 12).timestamp()))
        real = scheduler_engine.last_due_run_epoch
        monkeypatch.setattr(scheduler_engine, "last_due_run_epoch", lambda job_id, now=None, lookback_days=8: real(job_id, now=now or _utc(2026, 11, 29, 12), lookback_days=lookback_days))

    def test_without_a_live_since_row_nothing_is_pending(self):
        assert freshness.pending(self.FEATURE) is None

    def test_live_since_after_the_last_success_is_pending_and_names_the_job_and_next_run(self):
        self._migration("2026-11-29 10:00:00")
        self._run("2026-11-28 22:30:00")
        entry = freshness.pending(self.FEATURE)
        assert entry["feature"] == "Reverse DCF"
        assert entry["next_update"] == "2026-12-01T22:00:00Z"
        assert job_label("quant_analysis_job") in entry["reason"]
        assert "2026-12-01T22:00:00Z" in entry["reason"] and "Not a fault" in entry["reason"]

    def test_a_manual_error_run_before_the_first_due_run_keeps_it_pending(self):
        self._migration("2026-11-29 10:00:00")
        self._run("2026-11-29 11:30:00", status="error")
        assert freshness.pending(self.FEATURE) is not None

    def test_a_missed_due_run_ends_it(self):
        self._migration("2026-11-28 10:00:00")
        self._run("2026-11-28 22:30:00", status="error")
        assert freshness.first_run_missed(self.FEATURE) is True and freshness.pending(self.FEATURE) is None
        lines = freshness.missed_lines({self.FEATURE: [None, None]})
        assert len(lines) == 1 and "Reverse DCF has no data" in lines[0] and job_label("quant_analysis_job") in lines[0]
        assert freshness.missed_lines({self.FEATURE: [None, 0.1]}) == freshness.missed_lines({self.FEATURE: []}) == []

    def test_a_success_after_live_since_ends_it(self):
        self._migration("2026-11-29 10:00:00")
        self._run("2026-11-29 22:30:00")
        assert freshness.pending(self.FEATURE) is None and freshness.missed_lines({self.FEATURE: [None]}) == []

    def test_a_job_that_never_ran_is_pending(self):
        self._migration("2026-11-29 10:00:00")
        assert freshness.pending(self.FEATURE) is not None

    def test_an_unscheduled_job_is_the_reason_and_not_called_new(self, monkeypatch):
        self._migration("2026-11-28 10:00:00")
        monkeypatch.setattr(scheduler_engine, "scheduler", SimpleNamespace(running=True, get_job=lambda job_id: None))
        entry = freshness.pending(self.FEATURE)
        assert freshness.missed_lines({self.FEATURE: [None]}) == [] and "not scheduled" in entry["reason"] and "Not a fault" not in entry["reason"] and entry["next_update"] is None

    def test_record_live_since_stores_each_registered_mark_once_and_keeps_applied_at(self):
        freshness.record_live_since()
        first = db_helpers.data_migration_applied_at(self.MARK)
        assert first is not None
        conn = get_connection()
        try:
            conn.execute("UPDATE data_migrations SET applied_at = '2020-01-01 00:00:00' WHERE name = ?", (self.MARK,))
            conn.commit()
        finally:
            conn.close()
        freshness.record_live_since()
        assert db_helpers.data_migration_applied_at(self.MARK) == "2020-01-01 00:00:00"

    def test_record_live_since_leaves_existing_migrations_alone(self):
        before = db_helpers.data_migration_applied_at("ml_confidence_rank_beta_calibration")
        freshness.record_live_since()
        assert db_helpers.data_migration_applied_at("ml_confidence_rank_beta_calibration") == before


class TestChainedFeature:
    """Candidate Returns has no trigger: the nightly Quantamental Analysis Engine starts it, so that job's schedule says when its first data was due."""
    MARK = "feature_live:candidate_returns"

    @pytest.fixture(autouse=True)
    def _nightly_parent(self, jobs, clock):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM scheduler_run_history WHERE job_id = 'candidate_returns_job'")
            conn.execute("INSERT OR REPLACE INTO data_migrations (name, applied_at) VALUES (?, '2026-11-24 10:00:00')", (self.MARK,))
            conn.commit()
        finally:
            conn.close()
        jobs["quant_analysis_job"] = SimpleNamespace(trigger=CronTrigger(hour=21, minute=20, timezone=LONDON), next_run_time=_utc(2026, 11, 25, 21, 20))
        self.clock = clock

    def test_before_the_parents_first_run_it_is_new_and_names_that_run(self):
        self.clock(_utc(2026, 11, 24, 15))
        assert freshness.pending("candidate_returns")["next_update"] == "2026-11-25T21:20:00Z"

    @pytest.mark.parametrize("running", ["quant_analysis_job", "candidate_returns_job"])
    def test_a_long_run_of_the_parent_or_of_the_job_itself_is_in_progress(self, monkeypatch, running):
        self.clock(_utc(2026, 11, 24, 23))
        monkeypatch.setattr(scheduler_engine, "is_job_running", lambda job_id: job_id == running)
        monkeypatch.setattr(scheduler_engine, "running_job_overdue", lambda job_id, now: False)
        assert freshness.pending("candidate_returns") is not None

    def test_after_a_night_without_a_success_it_is_no_longer_new(self):
        self.clock(_utc(2026, 11, 25, 9))
        assert freshness.pending("candidate_returns") is None
