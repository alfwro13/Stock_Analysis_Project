from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from scheduling.window_trigger import WindowTrigger, delayed_window_trigger

LONDON = ZoneInfo("Europe/London")


def _fires(trigger, day):
    start = datetime(*day, tzinfo=LONDON)
    fires, previous, now = [], None, start
    while (fire := trigger.get_next_fire_time(previous, now)) < start + timedelta(days=1):
        fires.append(fire)
        previous, now = fire, fire + timedelta(microseconds=1)
    return fires


@pytest.mark.parametrize("start, end, interval, offset, first, last", [
    ("09:23", "21:00", 20, 6, "09:26", "20:46"),
    ("08:00", "19:00", 30, 4, "08:04", "18:34"),
    ("08:16", "21:00", 10, 2, "08:22", "20:52"),
    ("08:20", "21:00", 58, 2, "08:20", "20:54"),
    ("08:00", "19:00", 120, 4, "08:04", "18:04"),
    ("08:00", "23:30", 60, 2, "08:02", "23:02"),
])
def test_runs_at_the_set_interval_inside_the_window(start, end, interval, offset, first, last):
    fires = _fires(WindowTrigger("mon-fri", start, end, interval, offset, LONDON), (2026, 7, 6))
    assert (f"{fires[0]:%H:%M}", f"{fires[-1]:%H:%M}") == (first, last)
    assert {later - earlier for earlier, later in zip(fires, fires[1:])} == {timedelta(minutes=interval)}


@pytest.mark.parametrize("interval", range(1, 121))
def test_every_interval_settings_allow_starts_soon_and_stays_in_the_window(interval):
    window = WindowTrigger("mon-fri", "08:00", "19:00", interval, 4, LONDON).window
    assert 480 <= window[0] < 480 + min(interval, 60) and window[-1] <= 1140


def test_weekend_days_are_skipped():
    trigger = WindowTrigger("mon-fri", "08:00", "19:00", 30, 4, LONDON)
    assert trigger.get_next_fire_time(None, datetime(2026, 7, 4, tzinfo=LONDON)) == datetime(2026, 7, 6, 8, 4, tzinfo=LONDON)


@pytest.mark.parametrize("start, end, interval", [("21:00", "09:00", 20), ("09:00", "21:00", 0), ("", "21:00", 20), ("09:10", "09:12", 20)])
def test_a_window_that_can_never_run_is_refused(start, end, interval):
    with pytest.raises(ValueError):
        WindowTrigger("mon-fri", start, end, interval, 6, LONDON)


def test_repr_tells_two_windows_apart():
    """The Workflow Monitor caches a trigger's run times under its repr."""
    assert repr(WindowTrigger("*", "08:00", "10:00", 25, 0, LONDON)) != repr(WindowTrigger("*", "08:00", "10:00", 35, 0, LONDON))


@pytest.mark.parametrize("start, end, hours, delay, expected", [
    ("08:00", "18:00", 5, 12, ["08:12", "13:12", "18:12"]),
    ("06:00", "21:30", 1, 0, [f"{hour:02d}:00" for hour in range(6, 22)]),
    ("08:30", "18:30", 5, 12, ["08:42", "13:42", "18:42"]),
    ("08:50", "23:55", 1, 12, [f"{hour:02d}:02" for hour in range(9, 24)]),
    ("23:50", "23:50", 1, 0, ["23:50"]),
    ("23:50", "23:50", 1, 12, ["23:59"]),
    ("09:00", "10:00", 5, 12, ["09:12"]),
    ("00:00", "23:59", 24, 0, ["00:00"]),
])
def test_hourly_runs_keep_the_minutes_of_the_window(start, end, hours, delay, expected):
    trigger = delayed_window_trigger("mon-fri", start, end, hours * 60, delay, LONDON)
    assert [f"{fire:%H:%M}" for fire in _fires(trigger, (2026, 7, 6))] == expected


@pytest.mark.parametrize("days, saturday_runs", [("*", 3), ("mon-fri", 0)])
def test_hourly_runs_follow_the_frequency(days, saturday_runs):
    trigger = delayed_window_trigger(days, "08:00", "18:00", 300, 12, LONDON)
    assert len(_fires(trigger, (2026, 7, 4))) == saturday_runs


@pytest.mark.parametrize("before, after", [((2026, 3, 28), (2026, 3, 29)), ((2026, 10, 24), (2026, 10, 25))])
def test_hourly_runs_keep_their_local_time_across_a_clock_change(before, after):
    trigger = delayed_window_trigger("*", "08:00", "18:00", 300, 12, LONDON)
    first, second = _fires(trigger, before), _fires(trigger, after)
    assert [f"{fire:%H:%M}" for fire in first] == [f"{fire:%H:%M}" for fire in second] == ["08:12", "13:12", "18:12"]
    assert first[0].utcoffset() != second[0].utcoffset()
