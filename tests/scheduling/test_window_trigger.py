from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from scheduling.window_trigger import WindowTrigger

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
