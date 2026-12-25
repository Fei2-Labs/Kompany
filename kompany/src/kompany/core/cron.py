"""Five-field cron expressions evaluated in an IANA time zone (issue #164).

Stdlib only. Used by :mod:`kompany.core.scheduled_workflows`.

An *occurrence* is a UTC instant, minute precision. A cron expression is
matched against the local wall clock of its time zone. The two
daylight-saving changes are settled like this:

* **Repeated local times** (autumn, e.g. Europe/Stockholm 02:00-02:59 on
  the last Sunday of October happens twice): a wall time that matches
  fires once, on its first pass. Exception: when the hour field covers all
  24 hours (``*`` or ``*/1``), both passes fire, because "every N minutes"
  and "hourly" are meant in elapsed time.
* **Nonexistent local times** (spring, e.g. 02:00-02:59 on the last
  Sunday of March is skipped): a matching wall time inside the gap fires
  once, at the first instant after the gap (03:00 local), so a daily job
  at 02:30 is not lost. When the hour field covers all 24 hours, the gap
  is simply skipped (an hourly job has nothing to make up).

Two matching wall times that map to the same instant are one occurrence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo

ONE_MINUTE = timedelta(minutes=1)


class CronError(ValueError):
    """A cron expression that cannot be parsed."""


def _parse_field(spec: str, lo: int, hi: int, name: str) -> set[int]:
    values: set[int] = set()
    if not spec:
        raise CronError(f"empty {name} field")
    for part in spec.split(","):
        rng, sep, step_s = part.partition("/")
        try:
            step = int(step_s) if sep else 1
            if rng == "*":
                start, end = lo, hi
            elif "-" in rng:
                a, b = rng.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = int(rng)
                end = hi if sep else start
        except ValueError:
            raise CronError(f"{name} field {spec!r} is not a number, range, list or step") from None
        if sep and not step_s.isdigit():
            raise CronError(f"{name} field {spec!r} has a bad step")
        if step < 1 or start < lo or end > hi or start > end:
            raise CronError(f"{name} field {spec!r} is out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    return values


class CronSpec:
    """``minute hour day-of-month month day-of-week``.

    Supports ``*``, numbers, ``a-b`` ranges, ``,`` lists and ``/step``.
    Day-of-week is 0-7, where 0 and 7 are Sunday. Names (``MON``, ``JAN``)
    and macros (``@daily``) are not supported. When both day-of-month and
    day-of-week are restricted, either one matching is enough (classic
    cron rule); a field starting with ``*`` (also ``*/N``) is not
    restricted for that rule, as in Vixie cron.
    """

    def __init__(self, expr: str):
        if not isinstance(expr, str):
            raise CronError("cron must be a string")
        parts = expr.split()
        if len(parts) != 5:
            raise CronError(f"cron needs 5 fields (minute hour day month weekday), got {expr!r}")
        self.expr = " ".join(parts)
        self.minutes = _parse_field(parts[0], 0, 59, "minute")
        self.hours = _parse_field(parts[1], 0, 23, "hour")
        self.days = _parse_field(parts[2], 1, 31, "day-of-month")
        self.months = _parse_field(parts[3], 1, 12, "month")
        self.weekdays = {d % 7 for d in _parse_field(parts[4], 0, 7, "day-of-week")}
        # Vixie cron rule: a day field that starts with ``*`` (``*``, ``*/1``,
        # ``*/2``) does not count as restricted for the OR rule below.
        self._days_any = parts[2].startswith("*")
        self._weekdays_any = parts[4].startswith("*")
        self.hours_all = self.hours == set(range(24))

    # -- wall clock ------------------------------------------------------

    def matches_wall(self, wall: datetime) -> bool:
        """Does a naive local wall time match every field?"""
        if wall.minute not in self.minutes or wall.hour not in self.hours:
            return False
        if wall.month not in self.months:
            return False
        dom = wall.day in self.days
        dow = (wall.weekday() + 1) % 7 in self.weekdays  # cron: Sunday = 0
        if self._days_any or self._weekdays_any:
            return dom and dow
        return dom or dow

    # -- instants --------------------------------------------------------

    def is_occurrence(self, t: datetime, tz: tzinfo) -> bool:
        """Is the UTC minute ``t`` an occurrence of this schedule in ``tz``?"""
        local = t.astimezone(tz)
        if self.matches_wall(local.replace(tzinfo=None)):
            # Second pass of a repeated hour fires only for all-hours crons.
            return local.fold == 0 or self.hours_all
        if self.hours_all:
            return False
        prev = (t - ONE_MINUTE).astimezone(tz)
        if local.utcoffset() <= prev.utcoffset():
            return False
        # ``t`` is the first instant after a spring-forward gap: fire once
        # for any matching wall time that did not exist.
        wall = prev.replace(tzinfo=None) + ONE_MINUTE
        end = local.replace(tzinfo=None)
        while wall < end:
            if self.matches_wall(wall):
                return True
            wall += ONE_MINUTE
        return False

    def latest(self, now: datetime, tz: tzinfo, floor: datetime) -> datetime | None:
        """Latest occurrence in ``(floor, now]``, as a UTC datetime."""
        t = _utc_minute(now)
        floor = floor.astimezone(UTC)
        while t > floor:
            if self.is_occurrence(t, tz):
                return t
            t -= ONE_MINUTE
        return None

    def next_after(self, now: datetime, tz: tzinfo, horizon: timedelta) -> datetime | None:
        """First occurrence in ``(now, now + horizon]``, as a UTC datetime."""
        t = _utc_minute(now) + ONE_MINUTE
        end = now.astimezone(UTC) + horizon
        while t <= end:
            if self.is_occurrence(t, tz):
                return t
            t += ONE_MINUTE
        return None


def _utc_minute(t: datetime) -> datetime:
    if t.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return t.astimezone(UTC).replace(second=0, microsecond=0)


__all__ = ["CronError", "CronSpec"]
