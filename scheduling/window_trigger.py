import math

from apscheduler.triggers.cron import CronTrigger

from utils import minutes_of_day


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
        return f"every {self.interval_minutes} min, {first // 60:02d}:{first % 60:02d}–{last // 60:02d}:{last % 60:02d}"

    def __repr__(self):
        return f"<{super().__repr__()} {self.times}>"
