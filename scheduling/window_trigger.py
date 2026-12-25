import math

from apscheduler.triggers.cron import CronTrigger

from utils import minutes_of_day


LAST_MINUTE = 24 * 60 - 1


class WindowTrigger(CronTrigger):
    """Every `interval` minutes (any value; a cron minute step must be below 60) from the first minute at or after `start` on the job's stagger grid (`offset` past the hour), never after `end`."""

    def __init__(self, day_of_week: str, start: str, end: str, interval: int, offset: int, timezone):
        first, last = minutes_of_day(start), minutes_of_day(end)
        if interval < 1:
            raise ValueError(f"interval must be at least 1 minute, not {interval}")
        if last < first:
            raise ValueError(f"the window ends ({end}) before it starts ({start})")
        first += (offset - first) % math.gcd(interval, 60)
        self.interval_minutes = interval
        self.window = range(first, last + 1, interval)
        if not self.window:
            raise ValueError(f"no run fits between {start} and {end}")
        super().__init__(
            day_of_week=day_of_week,
            hour=",".join(map(str, sorted({m // 60 for m in self.window}))),
            minute=",".join(map(str, sorted({m % 60 for m in self.window}))),
            timezone=timezone,
        )

    def get_next_fire_time(self, previous_fire_time, now):
        fire = super().get_next_fire_time(previous_fire_time, now)
        while fire is not None and fire.hour * 60 + fire.minute not in self.window:
            fire = super().get_next_fire_time(fire, fire)
        return fire

    @property
    def times(self) -> str:
        first, last = self.window[0], self.window[-1]
        if first == last:
            return f"at {first // 60:02d}:{first % 60:02d}"
        hours, minutes = divmod(self.interval_minutes, 60)
        every = f"{self.interval_minutes} min" if minutes else "hour" if hours == 1 else f"{hours} hours"
        return f"every {every}, {first // 60:02d}:{first % 60:02d}–{last // 60:02d}:{last % 60:02d}"

    def __repr__(self):
        return f"<{super().__repr__()} {self.times}>"


def hourly_window_trigger(day_of_week: str, start: str, end: str, interval_hours: int, delay: int, timezone) -> WindowTrigger:
    """Runs planned at `start` and every `interval_hours` after it up to `end`, each starting `delay` minutes later; one that would start after midnight is left out, except a first run, which then starts at 23:59."""
    first, last = (min(minutes_of_day(t) + delay, LAST_MINUTE) for t in (start, end))
    return WindowTrigger(day_of_week, f"{first // 60}:{first % 60:02d}", f"{last // 60}:{last % 60:02d}", interval_hours * 60, first % 60, timezone)
