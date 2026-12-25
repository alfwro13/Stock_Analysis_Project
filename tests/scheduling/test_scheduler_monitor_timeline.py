"""Tests for classify_dependency_gap and the Job Scheduling Timeline builder, using real APScheduler triggers on stub jobs."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from scheduling.window_trigger import WindowTrigger, delayed_window_trigger

from scheduling import scheduler_engine
from scheduling import scheduler_monitor
from db.database import get_connection
from scheduling.scheduler_monitor import build_schedule_timeline, classify_dependency_gap, timeline_days, timeline_window_start

pytestmark = pytest.mark.restore_tables("scheduler_run_log", "scheduler_run_history")

LONDON = ZoneInfo("Europe/London")
MON = datetime(2026, 11, 23, tzinfo=timezone.utc)
QUANT, XRAY, ORCH, DIGEST = "quant_analysis_job", "xray_risk_cache_job", "risk_orchestrator_job", "risk_orchestrator_digest_job"


class TestClassifyDependencyGap:
    def test_unknown_without_average_and_short_gap(self):
        assert classify_dependency_gap(10, float("inf"), None) == ("unknown", False)

    def test_ok_without_average_and_long_gap(self):
        assert classify_dependency_gap(30, float("inf"), None) == ("ok", False)

    def test_violation_when_gap_shorter_than_average(self):
        assert classify_dependency_gap(40, float("inf"), 47.6 * 60)[0] == "violation"

    def test_tight_within_margin(self):
        assert classify_dependency_gap(48, float("inf"), 47.6 * 60)[0] == "tight"

    def test_ok_beyond_margin(self):
        assert classify_dependency_gap(60, float("inf"), 47.6 * 60)[0] == "ok"

    def test_backwards_when_producer_follows_within_four_hours_and_last_ran_longer_ago(self):
        assert classify_dependency_gap(1400, 40, 600) == ("ok", True)
        assert classify_dependency_gap(241, 240, 600)[1] is True
        assert classify_dependency_gap(240, 240, 600)[1] is False
        assert classify_dependency_gap(1400, 241, 600)[1] is False
        assert classify_dependency_gap(1440, 241, 600)[1] is False


@pytest.fixture(autouse=True)
def _london(monkeypatch):
    monkeypatch.setattr(scheduler_monitor, "get_user_tz", lambda: LONDON)
    conn = get_connection()
    conn.execute("DELETE FROM scheduler_run_log")
    conn.execute("DELETE FROM scheduler_run_history")
    conn.commit()
    conn.close()
    scheduler_monitor._fire_cache.clear()
    yield
    scheduler_monitor._fire_cache.clear()


def _daily(job_id, hour, minute=0, dow=None):
    kwargs = {"day_of_week": dow} if dow else {}
    return SimpleNamespace(id=job_id, next_run_time=None, trigger=CronTrigger(hour=hour, minute=minute, timezone=LONDON, **kwargs))


def _set_jobs(monkeypatch, *jobs):
    monkeypatch.setattr(scheduler_engine.scheduler, "get_jobs", lambda: list(jobs))


def _log_avg(job_id, avg_sec):
    conn = get_connection()
    conn.execute(
        "INSERT INTO scheduler_run_log (job_id, last_run, last_started, last_duration_sec, avg_duration_sec, last_status) "
        "VALUES (?, '2026-11-22 23:00:00', '2026-11-22 22:00:00', ?, ?, 'success')", (job_id, avg_sec, avg_sec))
    conn.commit()
    conn.close()


def _log_history(job_id, started, duration_sec, status="success"):
    finished = datetime.strptime(started, "%Y-%m-%d %H:%M:%S") + timedelta(seconds=duration_sec)
    conn = get_connection()
    conn.execute(
        "INSERT INTO scheduler_run_history (job_id, started_at, finished_at, duration_sec, trigger_source, status) VALUES (?, ?, ?, ?, 'scheduled', ?)",
        (job_id, started, finished.strftime("%Y-%m-%d %H:%M:%S"), duration_sec, status))
    conn.commit()
    conn.close()


def _timeline(days=7, start=MON, **kw):
    return build_schedule_timeline(start, days, **kw)


def _job(tl, job_id):
    return next(j for j in tl["jobs"] if j["id"] == job_id)


def test_timeline_window_start_is_local_midnight_in_utc():
    from datetime import date
    assert timeline_window_start(date(2026, 7, 1)) == datetime(2026, 6, 30, 23, 0, tzinfo=timezone.utc)
    assert timeline_window_start(date(2026, 11, 23)) == MON


def test_timeline_window_start_defaults_to_a_monday_midnight():
    start = timeline_window_start(None).astimezone(LONDON)
    assert start.weekday() == 0 and (start.hour, start.minute) == (0, 0)


def test_weekday_cron_gives_five_blocks_in_scheduled_row(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22, dow="mon-fri"))
    tl = _timeline()
    assert _job(tl, QUANT)["row"] == "scheduled"
    assert len(tl["blocks"]) == 5
    assert {b["start"][11:] for b in tl["blocks"]} == {"22:00:00"}
    assert tl["bands"] == []
    assert tl["window"]["start"] == "2026-11-23 00:00:00" and tl["window"]["end"] == "2026-11-30 00:00:00"


def test_block_from_day_before_window_start_is_drawn(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    tl = _timeline(days=1)
    assert sorted(b["start"] for b in tl["blocks"]) == ["2026-11-22 22:00:00", "2026-11-23 22:00:00"]


def test_overnight_chain_scenario(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23), _daily(ORCH, 23, 10), _daily(DIGEST, 23, 20))
    _log_avg(QUANT, 2856)
    for day, dur in (("2026-11-25", 2800), ("2026-11-24", 5016), ("2026-11-23", 2900)):
        _log_history(QUANT, f"{day} 22:00:00", dur)
    tl = _timeline()
    deps = {(d["from"], d["to"], d["consumer_start"]): d for d in tl["dependencies"]}
    dep = deps[(QUANT, XRAY, "2026-11-25 23:00:00")]
    assert dep["overlap"] == "ok" and dep["gap_min"] == 60.0 and dep["backwards"] is False
    assert dep["recent_overrun"] is True
    assert dep["producer_start"] == "2026-11-25 22:00:00" and dep["producer_end"] == "2026-11-25 22:46:40"
    block = next(b for b in tl["blocks"] if b["job_id"] == QUANT and b["start"] == "2026-11-25 22:00:00")
    assert block["end"] == "2026-11-25 22:46:40"
    assert block["whisker_end"] == "2026-11-25 23:23:36"
    assert deps[(QUANT, ORCH, "2026-11-25 23:10:00")]["overlap"] == "ok"
    assert (ORCH, DIGEST, "2026-11-25 23:20:00") in deps
    assert _job(tl, QUANT)["recent_max_sec"] == 5016
    assert [r["duration_sec"] for r in tl["runs"] if r["job_id"] == QUANT and r["start"].startswith("2026-11-24")] == [5016]


def test_no_whisker_when_recent_max_not_above_average(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    _log_avg(QUANT, 2856)
    _log_history(QUANT, "2026-11-24 22:00:00", 2000)
    assert all(b["whisker_end"] is None for b in _timeline()["blocks"])


def test_errored_runs_do_not_extend_the_whisker(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    _log_avg(QUANT, 2856)
    _log_history(QUANT, "2026-11-24 22:00:00", 9000, status="error")
    assert all(b["whisker_end"] is None for b in _timeline()["blocks"])


def test_multi_fire_cron_is_a_frequent_band_per_weekday(monkeypatch):
    job = SimpleNamespace(id=QUANT, next_run_time=None, trigger=CronTrigger(day_of_week="mon-fri", hour="7-21", minute="*/2", timezone=LONDON))
    _set_jobs(monkeypatch, job)
    tl = _timeline()
    assert _job(tl, QUANT)["row"] == "frequent" and _job(tl, QUANT)["max_fires_per_day"] == 15 * 30
    assert tl["blocks"] == []
    assert len(tl["bands"]) == 5
    assert tl["bands"][0]["start"] == "2026-11-23 07:00:00" and tl["bands"][0]["fires"] == 450


def test_interval_trigger_is_frequent(monkeypatch):
    trigger = IntervalTrigger(minutes=15, start_date=datetime(2026, 1, 1, tzinfo=timezone.utc))
    _set_jobs(monkeypatch, SimpleNamespace(id=QUANT, next_run_time=None, trigger=trigger))
    tl = _timeline()
    assert _job(tl, QUANT)["row"] == "frequent"
    assert len(tl["bands"]) == 1 and tl["bands"][0]["fires"] == 7 * 96


def test_dst_change_week_keeps_local_wall_clock(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    tl = _timeline(start=datetime(2027, 3, 22, tzinfo=timezone.utc))
    starts = sorted(b["start"] for b in tl["blocks"])
    assert len(starts) == 8
    assert {s[11:] for s in starts} == {"22:00:00"}
    assert "2027-03-28 22:00:00" in starts


def test_override_retimes_daily_job_and_changes_dependency_class(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23))
    _log_avg(QUANT, 2856)
    base = _timeline()
    assert {d["overlap"] for d in base["dependencies"] if d["to"] == XRAY} == {"ok"}
    moved = _timeline(overrides={XRAY: "22:30"})
    xray_blocks = [b for b in moved["blocks"] if b["job_id"] == XRAY]
    assert xray_blocks and {b["start"][11:] for b in xray_blocks} == {"22:30:00"}
    deps = [d for d in moved["dependencies"] if d["to"] == XRAY]
    assert deps and {d["overlap"] for d in deps} == {"violation"}
    assert {d["gap_min"] for d in deps} == {30.0}


def test_override_ignored_for_multi_fire_jobs(monkeypatch):
    job = SimpleNamespace(id=QUANT, next_run_time=None, trigger=CronTrigger(hour="7-21", minute="*/2", timezone=LONDON))
    _set_jobs(monkeypatch, job)
    tl = _timeline(overrides={QUANT: "03:00"})
    assert tl["blocks"] == [] and tl["bands"]


def _unrelated_pair():
    graph = scheduler_monitor.build_workflow_graph()
    linked = {frozenset((e["from"], e["to"])) for e in graph["edges"]}
    ids = [n["id"] for n in graph["nodes"] if n["category"] not in ("external", "manual") and not n["id"].startswith(("etf_", "account_"))]
    for a in ids:
        for b in ids:
            if a < b and frozenset((a, b)) not in linked:
                return a, b
    pytest.fail("no unrelated pair of jobs in JOB_GRAPH")


def test_independent_overlapping_jobs_report_overlap_without_lanes(monkeypatch):
    a, b = _unrelated_pair()
    _set_jobs(monkeypatch, _daily(a, 22), _daily(b, 22, 5))
    _log_avg(a, 1800)
    _log_avg(b, 1800)
    tl = _timeline(days=1)
    assert "lanes" not in tl and all("lane" not in blk for blk in tl["blocks"])
    by_job = {blk["job_id"]: blk for blk in tl["blocks"] if blk["start"].startswith("2026-11-23")}
    assert by_job[a]["overlap_with"] == [b] and by_job[b]["overlap_with"] == [a]
    assert tl["dependencies"] == [] and tl["ordering"] == []


def test_sequential_jobs_have_no_overlap(monkeypatch):
    a, b = _unrelated_pair()
    _set_jobs(monkeypatch, _daily(a, 22), _daily(b, 23))
    _log_avg(a, 600)
    tl = _timeline(days=1)
    assert all(blk["overlap_with"] == [] for blk in tl["blocks"])


def _order(seq):
    return [j for j, _ in sorted(seq.items(), key=lambda kv: kv[1])]


class TestDataFlowLayout:
    def test_producer_before_consumer_even_when_consumer_runs_earlier(self):
        seq, _ = scheduler_monitor._data_flow_layout(["c", "p"], {("p", "c"): 480}, {"c": 6 * 60, "p": 22 * 60})
        assert seq["p"] < seq["c"]

    def test_unrelated_jobs_ordered_by_time_of_day_then_id(self):
        seq, group = scheduler_monitor._data_flow_layout(["x", "y", "z"], {}, {"x": 600, "y": 300, "z": 300})
        assert _order(seq) == ["y", "z", "x"]
        assert set(group.values()) == {"lone"}

    def test_cycle_is_broken_at_a_job_on_the_cycle(self):
        seq, _ = scheduler_monitor._data_flow_layout(["a", "b"], {("a", "b"): 480, ("b", "a"): 960}, {"a": 22 * 60, "b": 6 * 60})
        assert seq == {"b": 0, "a": 1}

    def test_job_downstream_of_a_cycle_is_not_used_to_break_it(self):
        seq, _ = scheduler_monitor._data_flow_layout(
            ["a", "b", "c"], {("a", "b"): 480, ("b", "a"): 960, ("b", "c"): 60}, {"a": 22 * 60, "b": 6 * 60, "c": 60},
        )
        assert seq["b"] == 0 and seq["c"] > seq["b"]

    def test_edges_to_unknown_jobs_are_ignored(self):
        gaps = {("a", "gone"): 5, ("gone", "a"): 5}
        assert scheduler_monitor._data_flow_layout(["a"], gaps, {"a": 0}) == ({"a": 0}, {"a": "lone"})

    def test_chain_stays_together_around_an_unrelated_job(self):
        gaps = {("p", "a"): 5, ("p", "b"): 70, ("a", "b"): 65}
        mod = {"p": 22 * 60, "a": 22 * 60 + 5, "b": 23 * 60 + 10, "u": 22 * 60 + 30}
        seq, _ = scheduler_monitor._data_flow_layout(["u", "b", "a", "p"], gaps, mod)
        assert _order(seq) == ["p", "a", "b", "u"]

    def test_hub_consumers_ordered_by_gap_not_id(self):
        gaps = {("hub", "a"): 1440, ("hub", "b"): 5, ("hub", "c"): 60}
        mod = {"hub": 600, "a": 600, "b": 605, "c": 660}
        seq, _ = scheduler_monitor._data_flow_layout(["a", "b", "c", "hub"], gaps, mod)
        assert _order(seq) == ["hub", "b", "c", "a"]

    def test_consumer_with_two_producers_sits_after_the_later_placed_one(self):
        gaps = {("h", "p1"): 5, ("h", "p2"): 10, ("p1", "c"): 30, ("p2", "c"): 10}
        mod = {"h": 0, "p1": 5, "p2": 10, "c": 40, "u": 20}
        seq, _ = scheduler_monitor._data_flow_layout(["c", "h", "p1", "p2", "u"], gaps, mod)
        assert _order(seq) == ["h", "p1", "p2", "c", "u"]

    def test_hub_leads_even_with_a_feeder_and_the_feeder_follows_the_downstream_chain(self):
        gaps = {("f", "h"): 60, ("h", "a"): 5, ("h", "b"): 70}
        mod = {"f": 60, "h": 22 * 60, "a": 22 * 60 + 5, "b": 23 * 60 + 10}
        seq, group = scheduler_monitor._data_flow_layout(["f", "a", "b", "h"], gaps, mod)
        assert _order(seq) == ["h", "a", "b", "f"]
        assert set(group.values()) == {"main"}

    def test_second_linked_component_follows_main_group_as_linked(self):
        gaps = {("h", "a"): 5, ("h", "b"): 70, ("x", "y"): 10}
        mod = {"h": 22 * 60, "a": 22 * 60 + 5, "b": 23 * 60 + 10, "x": 60, "y": 70}
        seq, group = scheduler_monitor._data_flow_layout(["y", "x", "b", "a", "h"], gaps, mod)
        assert _order(seq) == ["h", "a", "b", "x", "y"]
        assert [group[j] for j in ("h", "a", "b", "x", "y")] == ["main", "main", "main", "linked", "linked"]

    def test_lone_jobs_come_last_by_time_of_day(self):
        gaps = {("h", "a"): 5, ("x", "y"): 10}
        mod = {"h": 600, "a": 605, "x": 700, "y": 710, "u2": 30, "u1": 20}
        seq, group = scheduler_monitor._data_flow_layout(["u2", "y", "u1", "x", "a", "h"], gaps, mod)
        assert _order(seq) == ["h", "a", "x", "y", "u1", "u2"]
        assert group["u1"] == group["u2"] == "lone" and group["x"] == "linked"

    def test_timeline_places_producer_first_with_real_graph_edges(self, monkeypatch):
        _set_jobs(monkeypatch, _daily(XRAY, 6), _daily(QUANT, 22))
        tl = _timeline()
        scheduled = [j["id"] for j in tl["jobs"] if j["row"] == "scheduled"]
        assert scheduled == [QUANT, XRAY]
        assert [j["sequence"] for j in tl["jobs"]] == [0, 1]
        edge = next(o for o in tl["ordering"] if (o["before"], o["after"]) == (QUANT, XRAY))
        assert edge["against_flow"] is False and edge["via"]

    def test_timeline_keeps_real_chain_consecutive_around_an_unrelated_job(self, monkeypatch):
        other = "mcp_pairing_window_check_job"
        _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(other, 22, 30), _daily(XRAY, 23), _daily(ORCH, 23, 10), _daily(DIGEST, 23, 20))
        tl = _timeline()
        seq = {j["id"]: j["sequence"] for j in tl["jobs"]}
        chain = [seq[QUANT], seq[XRAY], seq[ORCH], seq[DIGEST]]
        assert chain == list(range(chain[0], chain[0] + 4))
        assert seq[other] not in range(chain[0], chain[0] + 4)

    def test_timeline_flags_edge_placed_against_data_flow(self, monkeypatch):
        _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23))
        monkeypatch.setattr(scheduler_monitor, "_data_flow_layout", lambda ids, edges, mod: ({XRAY: 0, QUANT: 1}, {XRAY: "main", QUANT: "main"}))
        tl = _timeline()
        edge = next(o for o in tl["ordering"] if (o["before"], o["after"]) == (QUANT, XRAY))
        assert edge["against_flow"] is True

    def test_frequent_jobs_have_no_sequence_get_group_frequent_and_come_first(self, monkeypatch):
        frequent = SimpleNamespace(id=XRAY, next_run_time=None, trigger=CronTrigger(hour="7-21", minute="*/2", timezone=LONDON))
        _set_jobs(monkeypatch, frequent, _daily(QUANT, 22))
        tl = _timeline()
        assert [(j["id"], j["sequence"], j["group"]) for j in tl["jobs"]] == [(XRAY, None, "frequent"), (QUANT, 0, "lone")]
        assert all(XRAY not in (o["before"], o["after"]) for o in tl["ordering"])

    def test_timeline_puts_hub_first_feeder_after_its_consumers_and_unlinked_job_last(self, monkeypatch):
        feeder, lone = "forensic_quarterly_fetch_job", "mcp_pairing_window_check_job"
        _set_jobs(monkeypatch, _daily(feeder, 6), _daily(lone, 5), _daily(QUANT, 22), _daily(XRAY, 23), _daily(ORCH, 23, 10))
        tl = _timeline()
        seq = {j["id"]: j["sequence"] for j in tl["jobs"]}
        group = {j["id"]: j["group"] for j in tl["jobs"]}
        assert seq[QUANT] == 0
        assert seq[feeder] > seq[XRAY] and seq[feeder] > seq[ORCH]
        assert seq[lone] == max(seq.values()) and group[lone] == "lone"
        assert group[QUANT] == group[feeder] == "main"
        edge = next(o for o in tl["ordering"] if (o["before"], o["after"]) == (feeder, QUANT))
        assert edge["against_flow"] is True


def test_upstream_and_downstream_ids_are_sorted_job_ids(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23))
    tl = _timeline()
    assert XRAY in _job(tl, QUANT)["downstream_ids"] and QUANT in _job(tl, XRAY)["upstream_ids"]
    for job in tl["jobs"]:
        assert job["upstream_ids"] == sorted(job["upstream_ids"]) and job["downstream_ids"] == sorted(job["downstream_ids"])
        assert len(job["upstream_ids"]) == len(job["upstream"]) and len(job["downstream_ids"]) == len(job["downstream"])


class TestFireCache:
    def _trigger(self, hour=22):
        return CronTrigger(hour=hour, minute=0, timezone=LONDON)

    def test_second_call_returns_equal_result_from_cache(self, monkeypatch):
        end = MON + timedelta(days=3)
        first = scheduler_monitor._expand_fires(self._trigger(), MON, end)
        monkeypatch.setattr(scheduler_monitor, "_walk_fires", lambda *a: pytest.fail("cache missed"))
        assert scheduler_monitor._expand_fires(self._trigger(), MON, end) == first and len(first) == 3

    def test_mutating_returned_list_does_not_affect_cache(self):
        end = MON + timedelta(days=3)
        first = scheduler_monitor._expand_fires(self._trigger(), MON, end)
        first.clear()
        assert len(scheduler_monitor._expand_fires(self._trigger(), MON, end)) == 3

    def test_different_trigger_or_window_misses_cache(self):
        end = MON + timedelta(days=3)
        scheduler_monitor._expand_fires(self._trigger(22), MON, end)
        other_trigger = scheduler_monitor._expand_fires(self._trigger(23), MON, end)
        other_window = scheduler_monitor._expand_fires(self._trigger(22), MON, end + timedelta(days=1))
        assert len(scheduler_monitor._fire_cache) == 3
        assert other_trigger[0].astimezone(LONDON).hour == 23 and len(other_window) == 4

    def test_cache_is_cleared_when_full(self, monkeypatch):
        monkeypatch.setattr(scheduler_monitor, "_FIRE_CACHE_MAX", 2)
        end = MON + timedelta(days=1)
        for hour in (1, 2, 3):
            scheduler_monitor._expand_fires(self._trigger(hour), MON, end)
        assert len(scheduler_monitor._fire_cache) == 1


def test_reschedule_meta_and_job_fields(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23))
    tl = _timeline()
    assert _job(tl, XRAY)["reschedule"] == {"config_key": "XRAY_RISK_CACHE", "field": "TIME", "input_id": "XRAY_RISK_CACHE_TIME", "editable": True}
    assert _job(tl, QUANT)["label"] == "Quantamental Analysis Engine"


def test_quant_start_time_is_pinned(monkeypatch):
    """The Quantamental Analysis Engine must start after the US close, so neither the resolver nor a drag may move it."""
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    assert _job(_timeline(), QUANT)["reschedule"]["editable"] is False


def test_reschedule_not_editable_for_weekday_restricted_or_frequent(monkeypatch):
    frequent = SimpleNamespace(id=XRAY, next_run_time=None, trigger=CronTrigger(hour="7-21", minute="*/2", timezone=LONDON))
    _set_jobs(monkeypatch, _daily(QUANT, 22), frequent)
    tl = _timeline()
    assert _job(tl, XRAY)["reschedule"]["editable"] is False


def test_jobs_not_live_are_excluded(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    assert [j["id"] for j in _timeline()["jobs"]] == [QUANT]


class TestTimelineDays:
    def _freeze(self, monkeypatch, now):
        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        monkeypatch.setattr(scheduler_monitor, "datetime", _Clock)

    def test_monday_window_containing_now_covers_a_week_past_now(self, monkeypatch):
        self._freeze(monkeypatch, datetime(2026, 11, 23, 12, tzinfo=timezone.utc))
        assert timeline_days(MON, 7) == 8

    def test_window_near_its_end_is_capped_at_fourteen(self, monkeypatch):
        self._freeze(monkeypatch, datetime(2026, 11, 28, 12, tzinfo=timezone.utc))
        assert timeline_days(MON, 7) == 13
        self._freeze(monkeypatch, datetime(2026, 11, 29, 23, tzinfo=timezone.utc))
        assert timeline_days(MON, 7) == 14

    def test_window_in_the_past_is_unchanged(self, monkeypatch):
        self._freeze(monkeypatch, datetime(2026, 12, 20, tzinfo=timezone.utc))
        assert timeline_days(MON, 7) == 7

    def test_window_in_the_future_is_unchanged(self, monkeypatch):
        self._freeze(monkeypatch, datetime(2026, 11, 1, tzinfo=timezone.utc))
        assert timeline_days(MON, 7) == 7

    def test_longer_requested_window_is_never_shortened(self, monkeypatch):
        self._freeze(monkeypatch, datetime(2026, 11, 23, 1, tzinfo=timezone.utc))
        assert timeline_days(MON, 10) == 10


def test_backwards_dependency_reports_the_producers_next_run(monkeypatch):
    _set_jobs(monkeypatch, _daily(XRAY, 6), _daily(QUANT, 7))
    _log_avg(QUANT, 1800)
    tl = _timeline()
    dep = next(d for d in tl["dependencies"] if (d["from"], d["to"], d["consumer_start"]) == (QUANT, XRAY, "2026-11-23 06:00:00"))
    assert dep["backwards"] is True
    assert dep["producer_next_start"] == "2026-11-23 07:00:00"
    assert dep["producer_next_end"] == "2026-11-23 07:30:00"


def test_weekly_producer_feeding_a_daily_consumer_is_not_backwards(monkeypatch):
    """The daily job takes the weekly output on its next run, so the run just before the weekly one is not flagged."""
    _set_jobs(monkeypatch, _daily(XRAY, 6), _daily(QUANT, 7, dow="mon"))
    _log_avg(QUANT, 1800)
    deps = [d for d in _timeline()["dependencies"] if d["from"] == QUANT and d["to"] == XRAY]
    assert deps and not any(d["backwards"] for d in deps)


def test_producer_next_end_is_null_without_a_known_duration(monkeypatch):
    _set_jobs(monkeypatch, _daily(XRAY, 6), _daily(QUANT, 7, dow="mon"))
    tl = _timeline()
    dep = next(d for d in tl["dependencies"] if (d["from"], d["to"], d["consumer_start"]) == (QUANT, XRAY, "2026-11-23 06:00:00"))
    assert dep["producer_next_start"] == "2026-11-23 07:00:00"
    assert dep["producer_next_end"] is None


@pytest.mark.parametrize("trigger, expected", [
    (IntervalTrigger(minutes=15), "Every 15 min"),
    (IntervalTrigger(hours=6), "Every 6 hours"),
    (IntervalTrigger(hours=1), "Every 1 hour"),
    (IntervalTrigger(days=1), "Every 1 day"),
    (CronTrigger(hour=22, minute=0), "Daily at 22:00"),
    (CronTrigger(hour="8,13,18", minute=0), "Daily at 08:00, 13:00, 18:00"),
    (CronTrigger(day_of_week="mon-fri", hour=23, minute=5), "Weekdays (Mon–Fri) at 23:05"),
    (CronTrigger(day_of_week="sun", hour=3, minute=0), "Weekly on Sunday at 03:00"),
    (CronTrigger(day_of_week="mon,wed,fri", hour=6, minute=30), "Mon, Wed, Fri at 06:30"),
    (CronTrigger(day=1, hour=4, minute=0), "Monthly on day 1 at 04:00"),
    (CronTrigger(hour="2,6,10,14,18,22", minute=30), "Every 4 hours from 02:30"),
    (CronTrigger(hour="3,6,9,12,15,18,21", minute=0), "Daily at 03:00, 06:00, 09:00, 12:00, 15:00, 18:00, 21:00"),
    (CronTrigger(day_of_week="mon-fri", hour="7-21", minute="*/2"), "Every 2 min, 07:00–21:59, weekdays (Mon–Fri)"),
    (WindowTrigger("mon-fri", "09:23", "21:00", 20, 6, "Europe/London"), "Every 20 min, 09:26–20:46, weekdays (Mon–Fri)"),
    (delayed_window_trigger("mon-fri", "09:00", "10:00", 300, 12, "Europe/London"), "At 09:12, weekdays (Mon–Fri)"),
    (delayed_window_trigger("*", "06:00", "21:30", 60, 0, "Europe/London"), "Every hour, 06:00–21:00, every day"),
    (delayed_window_trigger("mon-fri", "08:00", "18:00", 300, 12, "Europe/London"), "Every 5 hours, 08:12–18:12, weekdays (Mon–Fri)"),
    (WindowTrigger("mon-fri", "08:20", "21:00", 58, 2, "Europe/London"), "Every 58 min, 08:20–20:54, weekdays (Mon–Fri)"),
    (WindowTrigger("*", "09:00", "21:00", 90, 0, "Europe/London"), "Every 90 min, 09:00–21:00, every day"),
    (delayed_window_trigger("mon-fri", "05:00", "22:00", 30, 11, "Europe/London", jitter=120), "Every 30 min, 05:11–22:11, weekdays (Mon–Fri)"),
    (CronTrigger(hour="7-21", minute="5,35"), "Several times a day (7-21 h, minute 5,35), every day"),
])
def test_describe_frequency_in_plain_words(trigger, expected):
    assert scheduler_monitor.describe_frequency(trigger) == expected


def test_describe_frequency_is_none_for_an_unreadable_trigger():
    assert scheduler_monitor.describe_frequency(SimpleNamespace()) is None


def test_timeline_job_reports_frequency_and_next_run_window(monkeypatch):
    job = _daily(QUANT, 22)
    job.next_run_time = datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)
    _set_jobs(monkeypatch, job)
    _log_avg(QUANT, 1800)
    row = _job(_timeline(), QUANT)
    assert row["frequency"] == "Daily at 22:00"
    assert row["next_run"] == "2026-11-24 22:00:00"
    assert row["next_run_end"] == "2026-11-24 22:30:00"


def test_timeline_next_run_end_is_null_without_an_average(monkeypatch):
    job = _daily(QUANT, 22)
    job.next_run_time = datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)
    _set_jobs(monkeypatch, job)
    row = _job(_timeline(), QUANT)
    assert row["next_run"] == "2026-11-24 22:00:00"
    assert row["next_run_end"] is None


def test_timeline_next_run_is_null_when_not_scheduled(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    _log_avg(QUANT, 1800)
    row = _job(_timeline(), QUANT)
    assert row["next_run"] is None
    assert row["next_run_end"] is None


def test_chained_job_has_no_timeline_row_but_stays_in_the_dependency_graph(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    tl = _timeline()
    assert "sector_relative_momentum_job" not in {j["id"] for j in tl["jobs"]}
    assert QUANT in {j["id"] for j in tl["jobs"]}


class TestQuietWindowStart:
    EARLIEST = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    HOUR = 3600

    def _at_utc(self, job_id, hour, minute=0):
        return SimpleNamespace(id=job_id, next_run_time=None, trigger=CronTrigger(hour=hour, minute=minute, timezone=timezone.utc))

    def _find(self, need_sec, horizon=timedelta(days=1), heavy_min=300):
        return scheduler_monitor.quiet_window_start(need_sec, self.EARLIEST, horizon, heavy_min)

    def test_no_jobs_starts_at_earliest(self, monkeypatch):
        _set_jobs(monkeypatch)
        assert self._find(self.HOUR) == self.EARLIEST

    def test_gap_that_fits_before_a_heavy_job_is_used(self, monkeypatch):
        _log_avg("heavy_job", 2 * self.HOUR)
        _set_jobs(monkeypatch, self._at_utc("heavy_job", 1))
        assert self._find(self.HOUR) == self.EARLIEST

    def test_waits_for_the_end_of_a_heavy_job_that_does_not_leave_room(self, monkeypatch):
        _log_avg("heavy_job", 2 * self.HOUR)
        _set_jobs(monkeypatch, self._at_utc("heavy_job", 1))
        assert self._find(2 * self.HOUR) == datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)

    def test_heavy_job_already_running_at_earliest_is_waited_out(self, monkeypatch):
        _log_avg("heavy_job", 2 * self.HOUR)
        _set_jobs(monkeypatch, self._at_utc("heavy_job", 23))
        earliest = datetime(2026, 11, 23, 23, 30, tzinfo=timezone.utc)
        assert scheduler_monitor.quiet_window_start(self.HOUR, earliest, timedelta(days=2), 300) == datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)

    def test_short_jobs_are_ignored(self, monkeypatch):
        _log_avg("short_job", 60)
        _set_jobs(monkeypatch, self._at_utc("short_job", 0, 30))
        assert self._find(self.HOUR) == self.EARLIEST

    def test_job_without_any_recorded_run_is_ignored(self, monkeypatch):
        _set_jobs(monkeypatch, self._at_utc("unrecorded_job", 0, 30))
        assert self._find(self.HOUR) == self.EARLIEST

    def test_none_when_heavy_jobs_cover_the_whole_horizon(self, monkeypatch):
        _log_avg("always_job", 2 * self.HOUR)
        _set_jobs(monkeypatch, SimpleNamespace(id="always_job", next_run_time=None, trigger=CronTrigger(minute=0, timezone=timezone.utc)))
        assert self._find(self.HOUR, horizon=timedelta(days=1)) is None

    def test_a_longer_recent_run_counts_instead_of_the_mean(self, monkeypatch):
        _log_avg("heavy_job", 600)
        _set_jobs(monkeypatch, self._at_utc("heavy_job", 1))
        assert self._find(2 * self.HOUR) == datetime(2026, 11, 23, 1, 10, tzinfo=timezone.utc)
        _log_history("heavy_job", "2026-11-20 01:00:00", 2 * self.HOUR)
        assert self._find(2 * self.HOUR) == datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)

    def test_failed_runs_do_not_lengthen_a_job(self, monkeypatch):
        _log_avg("heavy_job", 600)
        _log_history("heavy_job", "2026-11-20 01:00:00", 2 * self.HOUR, status="error")
        _set_jobs(monkeypatch, self._at_utc("heavy_job", 1))
        assert self._find(2 * self.HOUR) == datetime(2026, 11, 23, 1, 10, tzinfo=timezone.utc)


def test_planned_duration_is_the_latest_successful_run(monkeypatch):
    """A slower newest run moves the planned block end at once, though the 20-run mean barely changes."""
    _set_jobs(monkeypatch, _daily(QUANT, 22), _daily(XRAY, 23))
    _log_avg(QUANT, 1800)
    _log_history(QUANT, "2026-11-20 22:00:00", 1800)
    _log_history(QUANT, "2026-11-21 22:00:00", 4200)
    _log_history(QUANT, "2026-11-22 22:00:00", 3000, status="error")
    tl = _timeline()
    quant = _job(tl, QUANT)
    assert quant["planned_duration_sec"] == 4200 and quant["avg_duration_sec"] == 1800
    assert {d["overlap"] for d in tl["dependencies"] if d["to"] == XRAY} == {"violation"}


def test_planned_duration_falls_back_to_the_mean_without_history(monkeypatch):
    _set_jobs(monkeypatch, _daily(QUANT, 22))
    _log_avg(QUANT, 1800)
    assert _job(_timeline(), QUANT)["planned_duration_sec"] == 1800


def test_override_clears_a_daily_pair_in_the_wrong_order(monkeypatch):
    """Risk Orchestrator before the X-ray cache it reads is flagged; the proposed X-ray time ahead of it clears the flag."""
    _set_jobs(monkeypatch, _daily(XRAY, 23, 50, dow="mon-fri"), _daily(ORCH, 23, 10, dow="mon-fri"))
    _log_avg(XRAY, 60)
    base = _timeline()
    assert any(d["backwards"] for d in base["dependencies"] if d["from"] == XRAY and d["to"] == ORCH)
    moved = _timeline(overrides={XRAY: "23:00"})
    assert not any(d["backwards"] for d in moved["dependencies"] if d["from"] == XRAY and d["to"] == ORCH)
