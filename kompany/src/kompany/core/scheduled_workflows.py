"""Scheduled workflow triggers for the ticker (issue #164).

``config.yaml`` declares which workflow runs when::

    scheduled_workflows:
      - workflow_id: x-ops-self-update
        cron: "0 6 * * *"            # minute hour day-of-month month day-of-week
        timezone: Europe/Stockholm   # optional, this is the default
        project_id: xg671610         # optional, passed to run_workflow
        inputs:                      # optional
          account_a_project: xg671610
        enabled: true                # optional, default true

Each tick, :func:`run_due_workflow` finds the latest cron slot at or before
now. When that slot is newer than the last slot this schedule fired for,
it claims the slot in ``company_config`` and calls
``engine.run_workflow``. A daemon that was down at slot time fires once on
restart (catch-up), never once per missed slot. A schedule seen for the
first time is baselined to "now" and waits for its next slot, so adding
an entry never fires immediately.

At most one workflow runs per tick, mirroring the advance step's one task
per tick bound; another due schedule stays due and runs on a later tick.
Spend safety is the workflow's own: LLM cost is booked by the agents and
approval-tier steps still go to the founder's inbox.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/Stockholm"
# How far back to look for the latest slot. Covers weekly schedules plus a
# day of slack; a monthly slot older than this simply waits for its next date.
LOOKBACK = timedelta(days=8)
_STATE_KEY_PREFIX = "scheduled_workflow.last_slot."


class CronSpec:
    """Five-field cron expression: ``*``, numbers, ``a-b``, lists, ``/step``.

    Day-of-week accepts 0-7 (0 and 7 are Sunday). When both day-of-month
    and day-of-week are restricted, either one matching is enough (classic
    cron semantics).
    """

    def __init__(self, expr: str):
        parts = str(expr).split()
        if len(parts) != 5:
            raise ValueError(f"cron needs 5 fields, got {expr!r}")
        self.minutes = _parse_field(parts[0], 0, 59)
        self.hours = _parse_field(parts[1], 0, 23)
        self.days = _parse_field(parts[2], 1, 31)
        self.months = _parse_field(parts[3], 1, 12)
        self.weekdays = {d % 7 for d in _parse_field(parts[4], 0, 7)}
        self._days_any = parts[2] == "*"
        self._weekdays_any = parts[4] == "*"

    def day_matches(self, t: datetime) -> bool:
        if t.month not in self.months:
            return False
        dom = t.day in self.days
        dow = (t.weekday() + 1) % 7 in self.weekdays  # cron: Sunday = 0
        if self._days_any or self._weekdays_any:
            return dom and dow
        return dom or dow

    def latest_at_or_before(self, now: datetime) -> datetime | None:
        """Latest matching minute in ``(now - LOOKBACK, now]``, same tz as ``now``."""
        t = now.replace(second=0, microsecond=0)
        floor = t - LOOKBACK
        while t > floor:
            if not self.day_matches(t):
                t = t.replace(hour=0, minute=0) - timedelta(minutes=1)
            elif t.hour not in self.hours:
                t = t.replace(minute=0) - timedelta(minutes=1)
            elif t.minute in self.minutes:
                return t
            else:
                t -= timedelta(minutes=1)
        return None


def _parse_field(spec: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in spec.split(","):
        rng, _, step_s = part.partition("/")
        step = int(step_s) if step_s else 1
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, b = rng.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = int(rng)
            end = hi if step_s else start
        if step < 1 or start < lo or end > hi or start > end:
            raise ValueError(f"cron field {spec!r} out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    return values


def schedule_key(entry: dict[str, Any]) -> str:
    return str(entry.get("id") or f"{entry.get('workflow_id')}:{entry.get('project_id') or ''}")


def _read_state(db: Any, key: str) -> str | None:
    row = db.execute(
        "SELECT value FROM company_config WHERE key = ?", (_STATE_KEY_PREFIX + key,)
    ).fetchone()
    return row["value"] if row else None


def _write_state(db: Any, key: str, value: str) -> None:
    db.execute(
        """INSERT INTO company_config (key, value, updated_at)
           VALUES (?, ?, datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             value = excluded.value,
             updated_at = datetime('now')""",
        (_STATE_KEY_PREFIX + key, value),
    )
    db.commit()


def run_due_workflow(engine: Any, now: datetime) -> list[str]:
    """Run at most one due scheduled workflow. ``now`` must be tz-aware.

    Returns ticker action strings. A bad entry or a failing run is reported
    as an action and never raises: one broken schedule must not stop the
    others or the tick.
    """
    entries = getattr(engine.settings, "scheduled_workflows", None) or []
    actions: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("enabled", True) is False:
            continue
        key = schedule_key(entry)
        workflow_id = entry.get("workflow_id")
        try:
            if not workflow_id:
                raise ValueError("workflow_id missing")
            tz = ZoneInfo(str(entry.get("timezone") or DEFAULT_TIMEZONE))
            slot = CronSpec(entry.get("cron", "")).latest_at_or_before(now.astimezone(tz))
        except Exception as exc:  # noqa: BLE001 — bad YAML entry, keep going
            log.warning("scheduled workflow %s invalid: %s", key, exc)
            actions.append(f"scheduled_workflow_invalid:{key}")
            continue
        last = _read_state(engine.db, key)
        if last is None:
            # First sight: baseline to now so a new entry waits for its slot.
            _write_state(engine.db, key, now.isoformat())
            continue
        if slot is None or slot <= datetime.fromisoformat(last):
            continue
        # Claim before running: a crash mid-run must not re-fire every tick.
        _write_state(engine.db, key, slot.isoformat())
        try:
            result = engine.run_workflow(
                workflow_id,
                entry.get("inputs") or {},
                project_id=entry.get("project_id"),
            )
        except Exception as exc:  # reported; the next slot tries again
            log.exception("scheduled workflow %s failed", key)
            actions.append(f"scheduled_workflow_failed:{workflow_id}:{type(exc).__name__}")
            return actions
        status = (result or {}).get("status", "unknown")
        actions.append(f"scheduled_workflow_ran:{workflow_id}:{status}")
        return actions
    return actions
