"""The schedules as reload_scheduler() registers them: real run times, jitter, and the defaults an unset field falls back to."""
import copy
import pickle
import random
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import config as _config
from scheduling import scheduler_engine
from scheduling.window_trigger import WindowTrigger, delayed_window_trigger
from utils import minutes_of_day

LONDON = ZoneInfo("Europe/London")
DEFAULTS = _config.DEFAULT_CONFIG["SCHEDULING"]
JOB_IDS = {"GFETCHER": "gfetcher_job", "FINVIZ_NEWS": "finviz_news_job", "CB_NLP_ALERT": "cb_nlp_alert_job"}
DELAYS = {"GFETCHER": 11, "FINVIZ_NEWS": 41, "CB_NLP_ALERT": 8}


def _register(scheduling, job_id):
    config = {"SCHEDULING": scheduling, "DATA_SOURCES": {"finviz": {"enabled": True}}}
    try:
        with patch("scheduling.scheduler_engine.load_config", return_value=config):
            scheduler_engine.reload_scheduler()
            return scheduler_engine.scheduler.get_job(job_id)
    finally:
        scheduler_engine.reload_scheduler()


def _fires(trigger, start, span=timedelta(days=1)):
    end, fires, previous, now = start + span, [], None, start
    while (fire := trigger.get_next_fire_time(previous, now)) < end:
        fires.append(fire)
        previous, now = fire, fire + timedelta(microseconds=1)
    return fires


def _run_times(key, block):
    trigger = copy.copy(_register({key: {"ENABLED": True, **block}}, JOB_IDS[key]).trigger)
    trigger.jitter = None
    return [f"{fire:%H:%M}" for fire in _fires(trigger, datetime(2026, 7, 6, tzinfo=trigger.timezone))]


def _expected(start, end, interval, delay):
    return [f"{(m + delay) // 60:02d}:{(m + delay) % 60:02d}" for m in range(minutes_of_day(start), minutes_of_day(end) + 1, interval)]


@pytest.mark.parametrize("key, first, last, count", [
    ("GFETCHER", "05:11", "22:11", 35), ("FINVIZ_NEWS", "07:41", "21:41", 15), ("CB_NLP_ALERT", "12:08", "21:08", 19),
])
def test_the_default_run_times_over_a_day(key, first, last, count):
    times = _run_times(key, DEFAULTS[key])
    assert (times[0], times[-1], len(times)) == (first, last, count)
    block = DEFAULTS[key]
    interval = block.get("INTERVAL_MINUTES") or block["INTERVAL_HOURS"] * 60
    assert times == _expected(block["START_TIME"], block["END_TIME"], interval, DELAYS[key])


@pytest.mark.parametrize("key, start, end, field, interval, expected", [
    ("GFETCHER", "07:45", "09:30", "INTERVAL_MINUTES", 30, ["07:56", "08:26", "08:56", "09:26"]),
    ("FINVIZ_NEWS", "07:50", "12:00", "INTERVAL_HOURS", 1, ["08:31", "09:31", "10:31", "11:31", "12:31"]),
    ("CB_NLP_ALERT", "12:55", "14:00", "INTERVAL_MINUTES", 30, ["13:03", "13:33", "14:03"]),
])
def test_a_window_with_minutes_keeps_them(key, start, end, field, interval, expected):
    assert _run_times(key, {"START_TIME": start, "END_TIME": end, field: interval}) == expected


@pytest.mark.parametrize("key, field, interval, minutes", [
    *[("GFETCHER", "INTERVAL_MINUTES", i, i) for i in (15, 20, 30, 60)],
    *[("FINVIZ_NEWS", "INTERVAL_HOURS", i, i * 60) for i in (1, 2, 3, 4, 6)],
    *[("CB_NLP_ALERT", "INTERVAL_MINUTES", i, i) for i in (1, 7, 45, 60, 90, 1440)],
])
def test_every_interval_runs_from_the_start_to_the_end(key, field, interval, minutes):
    times = _run_times(key, {"START_TIME": "06:17", "END_TIME": "20:05", field: interval})
    assert times == _expected("06:17", "20:05", minutes, DELAYS[key])


@pytest.mark.parametrize("key, start, end, expected", [
    ("GFETCHER", "23:50", "23:55", ["23:59"]), ("FINVIZ_NEWS", "23:30", "23:30", ["23:59"]), ("CB_NLP_ALERT", "23:55", "23:55", ["23:59"]),
    ("GFETCHER", "23:00", "23:59", ["23:11", "23:41"]), ("FINVIZ_NEWS", "22:30", "23:30", ["23:11"]),
])
def test_runs_pushed_past_midnight(key, start, end, expected):
    assert _run_times(key, {"START_TIME": start, "END_TIME": end}) == expected


JITTERED = {
    "gfetcher_defaults": ("05:00", "22:00", 30, 11),
    "last_minute_of_the_day": ("23:50", "23:50", 30, 11),
}


@pytest.mark.parametrize("name", JITTERED)
@pytest.mark.parametrize("draw", ["seeded", "none", "full"])
def test_jitter_runs_every_slot_once_and_only_late(monkeypatch, name, draw):
    uniform = {"seeded": random.Random(7).uniform, "none": lambda low, high: low, "full": lambda low, high: high}[draw]
    monkeypatch.setattr("apscheduler.triggers.base.random.uniform", uniform)
    start, end, interval, delay = JITTERED[name]
    monday = datetime(2026, 7, 6, tzinfo=LONDON)
    planned = _fires(delayed_window_trigger("*", start, end, interval, delay, LONDON), monday, timedelta(days=7))
    # A jittered run may start after midnight of the last day.
    late = _fires(delayed_window_trigger("*", start, end, interval, delay, LONDON, jitter=120), monday, timedelta(days=7, seconds=121))
    assert len(planned) >= 7 and len(late) == len(planned)
    assert all(timedelta(0) <= run - slot <= timedelta(seconds=120) for run, slot in zip(late, planned))


@pytest.mark.parametrize("jitter", [None, 120])
@pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy, lambda trigger: pickle.loads(pickle.dumps(trigger))], ids=["copy", "deepcopy", "pickle"])
def test_a_copied_trigger_keeps_its_window_and_jitter(monkeypatch, jitter, duplicate):
    monkeypatch.setattr("apscheduler.triggers.base.random.uniform", lambda low, high: high)
    trigger = delayed_window_trigger("mon-fri", "05:00", "22:00", 30, 11, LONDON, jitter=jitter)
    twin = duplicate(trigger)
    moment = datetime(2026, 7, 6, tzinfo=LONDON)
    assert isinstance(twin, WindowTrigger)
    assert (twin.window, twin.interval_minutes, twin.jitter, repr(twin)) == (trigger.window, 30, jitter, repr(trigger))
    assert twin.get_next_fire_time(None, moment) == trigger.get_next_fire_time(None, moment)
    twin.jitter = None
    assert trigger.jitter == jitter
    assert f"{twin.get_next_fire_time(None, moment):%H:%M:%S}" == "05:11:00"


def test_the_last_due_run_of_the_news_fetcher_is_its_planned_minute_every_time():
    try:
        with patch("scheduling.scheduler_engine.load_config", return_value={"SCHEDULING": {"GFETCHER": DEFAULTS["GFETCHER"]}}):
            scheduler_engine.reload_scheduler()
        trigger = scheduler_engine.scheduler.get_job("gfetcher_job").trigger
        sunday = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        friday = datetime(2026, 11, 27, 22, 11, tzinfo=trigger.timezone).timestamp()
        assert {scheduler_engine.last_due_run_epoch("gfetcher_job", now=sunday) for _ in range(50)} == {friday}
        assert trigger.jitter == 120
    finally:
        scheduler_engine.reload_scheduler()


WINDOW_KEYS = ["SENTIMENT_ENGINE", "INTRADAY_SCAN", "CB_NLP_ALERT", "AI_CONTAGION", "TRAP_MONITORS", "NEWS_FEED", "GFETCHER", "FINVIZ_NEWS"]


def test_every_window_schedule_has_a_job_and_the_default_fields_the_builder_reads():
    schedules = scheduler_engine.WINDOW_SCHEDULES
    assert sorted(schedules) == sorted(WINDOW_KEYS)
    for key, spec in schedules.items():
        assert spec["job_id"] in scheduler_engine.JOB_GRAPH, key
        assert {"FREQUENCY", "START_TIME", "END_TIME"} <= set(DEFAULTS[key]), key
        assert {"INTERVAL_MINUTES", "INTERVAL_HOURS"} & set(DEFAULTS[key]), key


@pytest.mark.parametrize("key", WINDOW_KEYS)
@pytest.mark.parametrize("window, accepted", [
    ({}, True), ({"START_TIME": "", "END_TIME": None}, True), ({"START_TIME": "06:17", "END_TIME": "20:05"}, True),
    ({"START_TIME": "18:00", "END_TIME": "08:00"}, False), ({"FREQUENCY": "someday"}, False), ({"START_TIME": "7am"}, False), ({"START_TIME": 800}, False),
], ids=["defaults", "blank", "minutes", "reversed", "bad-days", "bad-time", "number"])
def test_the_scheduler_registers_what_the_settings_check_accepts(key, window, accepted):
    block = {**DEFAULTS[key], "ENABLED": True, **window}
    problem = scheduler_engine.window_schedule_problem([key], {"SCHEDULING": {key: block}})
    job = _register({key: block}, scheduler_engine.WINDOW_SCHEDULES[key]["job_id"])
    assert (problem is None, job is not None) == (accepted, accepted), problem


@pytest.mark.parametrize("key", WINDOW_KEYS)
def test_only_the_three_scans_need_a_window_of_an_hour(key):
    block = {**DEFAULTS[key], "ENABLED": True, "START_TIME": "09:00", "END_TIME": "09:59"}
    problem = scheduler_engine.window_schedule_problem([key], {"SCHEDULING": {key: block}})
    assert (problem is not None) == (key in ("INTRADAY_SCAN", "AI_CONTAGION", "TRAP_MONITORS")), problem


def test_the_settings_check_skips_a_switched_off_job_but_not_the_intraday_scan():
    reversed_window = {"ENABLED": False, "START_TIME": "18:00", "END_TIME": "08:00"}
    problems = {key: scheduler_engine.window_schedule_problem([key], {"SCHEDULING": {key: reversed_window}}) for key in WINDOW_KEYS}
    assert [key for key, problem in problems.items() if problem] == ["INTRADAY_SCAN"]


# key, days, start, end, interval in minutes, minutes of offset or delay, whether delayed, jitter
DEFAULT_TRIGGERS = [
    ("SENTIMENT_ENGINE", "mon-fri", "08:00", "18:00", 300, 12, True, None),
    ("INTRADAY_SCAN", "mon-fri", "08:16", "21:00", 10, 2, False, None),
    ("CB_NLP_ALERT", "mon-fri", "12:00", "21:00", 30, 8, True, None),
    ("AI_CONTAGION", "mon-fri", "09:23", "21:00", 20, 6, False, None),
    ("TRAP_MONITORS", "mon-fri", "08:00", "19:00", 30, 4, False, None),
    ("NEWS_FEED", "*", "06:00", "21:30", 60, 0, True, None),
    ("GFETCHER", "mon-fri", "05:00", "22:00", 30, 11, True, 120),
    ("FINVIZ_NEWS", "mon-fri", "07:00", "21:00", 60, 41, True, None),
]
TRIGGER_JOBS = {
    "SENTIMENT_ENGINE": "sentiment_scan_job", "INTRADAY_SCAN": "intraday_orchestrator_job", "AI_CONTAGION": "ai_contagion_job",
    "TRAP_MONITORS": "trap_monitor_job", "NEWS_FEED": "news_feed_job", **JOB_IDS,
}


@pytest.mark.parametrize("key, days, start, end, interval, minutes, delayed, jitter", DEFAULT_TRIGGERS, ids=[row[0] for row in DEFAULT_TRIGGERS])
def test_the_default_trigger_of_every_window_job(key, days, start, end, interval, minutes, delayed, jitter):
    trigger = _register({key: {**DEFAULTS[key], "ENABLED": True}}, TRIGGER_JOBS[key]).trigger
    build = delayed_window_trigger if delayed else WindowTrigger
    expected = build(days, start, end, interval, minutes, trigger.timezone, jitter=jitter)
    assert (trigger.window, trigger.interval_minutes, trigger.jitter, list(map(str, trigger.fields))) == \
        (expected.window, interval, jitter, list(map(str, expected.fields)))


# block, field, job id, Settings control id (None: the job has no Settings field)
UNSET_FIELDS = [
    ("INTRADAY_SCAN", "START_TIME", "intraday_orchestrator_job", "INTRADAY_SCAN_START"),
    ("INTRADAY_SCAN", "END_TIME", "intraday_orchestrator_job", "INTRADAY_SCAN_END"),
    ("INTRADAY_SCAN", "INTERVAL_MINUTES", "intraday_orchestrator_job", "INTRADAY_SCAN_MINUTES"),
    ("AI_CONTAGION", "START_TIME", "ai_contagion_job", "AI_CONTAGION_START"),
    ("AI_CONTAGION", "END_TIME", "ai_contagion_job", "AI_CONTAGION_END"),
    ("AI_CONTAGION", "INTERVAL_MINUTES", "ai_contagion_job", "AI_CONTAGION_INTERVAL"),
    ("TRAP_MONITORS", "START_TIME", "trap_monitor_job", "TRAP_MONITOR_START"),
    ("TRAP_MONITORS", "END_TIME", "trap_monitor_job", "TRAP_MONITOR_END"),
    ("TRAP_MONITORS", "INTERVAL_MINUTES", "trap_monitor_job", "TRAP_MONITOR_INTERVAL"),
    ("GFETCHER", "START_TIME", "gfetcher_job", "GFETCHER_START"),
    ("GFETCHER", "END_TIME", "gfetcher_job", "GFETCHER_END"),
    ("GFETCHER", "INTERVAL_MINUTES", "gfetcher_job", "GFETCHER_INTERVAL"),
    ("FINVIZ_NEWS", "START_TIME", "finviz_news_job", "FINVIZ_NEWS_START"),
    ("FINVIZ_NEWS", "END_TIME", "finviz_news_job", "FINVIZ_NEWS_END"),
    ("FINVIZ_NEWS", "INTERVAL_HOURS", "finviz_news_job", "FINVIZ_NEWS_INTERVAL"),
    ("CB_NLP_ALERT", "START_TIME", "cb_nlp_alert_job", None),
    ("CB_NLP_ALERT", "END_TIME", "cb_nlp_alert_job", None),
    ("CB_NLP_ALERT", "INTERVAL_MINUTES", "cb_nlp_alert_job", None),
    ("MACRO_ENGINE", "CALENDAR_TIME", "macro_calendar_job", "MACRO_CALENDAR_TIME"),
    ("MACRO_ENGINE", "CALENDAR_SUNDAY_TIME", "macro_calendar_job", "MACRO_CALENDAR_SUNDAY_TIME"),
    ("MACRO_ENGINE", "DATA_TIME", "macro_data_job", "MACRO_DATA_TIME"),
    ("MACRO_ENGINE", "ACTUALS_AM_TIME", "macro_actuals_job", "MACRO_ACTUALS_AM_TIME"),
    ("MACRO_ENGINE", "ACTUALS_PM_TIME", "macro_actuals_job", "MACRO_ACTUALS_PM_TIME"),
    ("DATA_SOURCE_COLLECTOR", "TIME", "data_source_collector_job", "DATA_SOURCE_COLLECTOR_TIME"),
    ("DATA_SOURCE_CHECK", "TIME", "data_source_check_job", "DATA_SOURCE_CHECK_TIME"),
    ("WEEKLY_US_FUNDAMENTALS", "TIME", "weekly_us_fundamentals_job", "WEEKLY_US_FUNDAMENTALS_TIME"),
]
UNSET = ["", None, "missing"]


def _blank(block, field, unset):
    block.pop(field, None)
    if unset != "missing":
        block[field] = unset


def _scheduled_value(block, field, job_id, unset):
    """What the scheduler used for the field: the argument it built a window trigger with, or the cron time."""
    settings = {**DEFAULTS[block], "ENABLED": True}
    if block == "DATA_SOURCE_CHECK":
        settings["AFTER_COLLECTOR"] = False
    _blank(settings, field, unset)
    built = []

    def recording(real):
        def build(*args, **kwargs):
            trigger = real(*args, **kwargs)
            built.append((trigger, args))
            return trigger

        return build

    with patch("scheduling.scheduler_engine.WindowTrigger", recording(WindowTrigger)), \
         patch("scheduling.scheduler_engine.delayed_window_trigger", recording(delayed_window_trigger)), \
         patch("data_sources.check.unavailable", return_value=None):
        job = _register({block: settings}, job_id)
    assert job is not None, f"{block}.{field}={unset!r}: not scheduled"
    if field in ("START_TIME", "END_TIME", "INTERVAL_MINUTES", "INTERVAL_HOURS"):
        args = next(args for trigger, args in built if trigger is job.trigger)
        value = args[{"START_TIME": 1, "END_TIME": 2}.get(field, 3)]
        return value // 60 if field == "INTERVAL_HOURS" else value
    either = getattr(job.trigger, "triggers", None)
    cron = either[field in ("ACTUALS_PM_TIME", "CALENDAR_SUNDAY_TIME")] if either else job.trigger
    fields = {f.name: str(f) for f in cron.fields}
    return f"{int(fields['hour']):02d}:{int(fields['minute']):02d}"


@pytest.mark.parametrize("unset", UNSET)
@pytest.mark.parametrize("block, field, job_id, input_id", UNSET_FIELDS, ids=[f"{row[0]}.{row[1]}" for row in UNSET_FIELDS])
def test_the_scheduler_uses_the_default_config_for_an_unset_field(block, field, job_id, input_id, unset):
    assert _scheduled_value(block, field, job_id, unset) == DEFAULTS[block][field]


@pytest.mark.pages
@pytest.mark.parametrize("unset", UNSET)
def test_the_settings_page_shows_the_same_defaults_for_unset_fields(client, unset):
    saved = copy.deepcopy(_config.load_config())
    for block, field, _, _ in UNSET_FIELDS:
        _blank(saved["SCHEDULING"][block], field, unset)
    with patch("pages.page_routes.load_config", return_value=saved):
        html = client.get("/settings").text
    expected = {input_id: str(DEFAULTS[block][field]) for block, field, _, input_id in UNSET_FIELDS if input_id}
    assert {input_id: _shown(html, input_id) for input_id in expected} == expected
    macro = DEFAULTS["MACRO_ENGINE"]
    assert f"{macro['ACTUALS_AM_TIME']} / {macro['ACTUALS_PM_TIME']} ET" in html
    assert _matrix_target(html, "MACRO_ENGINE") == f"Data: {macro['DATA_TIME']} / Cal: {macro['CALENDAR_TIME']}"
    for block in ("INTRADAY_SCAN", "AI_CONTAGION", "TRAP_MONITORS", "GFETCHER", "CB_NLP_ALERT"):
        d = DEFAULTS[block]
        assert _matrix_target(html, block) == f"Every {d['INTERVAL_MINUTES']} Min(s) ({d['START_TIME']} - {d['END_TIME']})"
    assert _matrix_target(html, "FINVIZ_NEWS") == f"Every {DEFAULTS['FINVIZ_NEWS']['INTERVAL_HOURS']} Hour(s)"


def _matrix_target(html, key):
    """The Execution Target cell of the job's Master APScheduler Matrix row."""
    return re.search(rf'<td class="font-monospace">\s*((?:(?!</td>).)*?)\s*</td>\s*<td class="text-muted font-monospace" data-sched-key="{key}">', html, re.S).group(1)


def _shown(html, control_id):
    """The value a browser shows: an input's value, or a select's selected (else first) option."""
    select = re.search(rf'<select id="{control_id}".*?</select>', html, re.S)
    if not select:
        match = re.search(rf'id="{control_id}"[^>]*value="([^"]*)"', html)
        return match and match.group(1)
    options = re.findall(r'<option value="([^"]*)"( selected)?', select.group(0))
    return next((value for value, selected in options if selected), options[0][0])
