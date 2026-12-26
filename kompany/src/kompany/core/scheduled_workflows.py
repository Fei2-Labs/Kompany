"""Scheduled workflow triggers run by the ticker (issue #164).

``config.yaml`` declares which workflow runs when::

    scheduled_workflows:
      - id: x-ops-daily              # optional but recommended, stable name
        workflow_id: x-ops-self-update
        cron: "0 6 * * *"            # minute hour day-of-month month day-of-week
        timezone: Europe/Stockholm   # required, IANA name
        project_id: project-a        # optional, passed to run_workflow
        inputs:                      # optional, plain data, same every run
          account_a_project: project-a
          account_b_project: project-b
        occurrence_inputs:           # optional, filled from each occurrence
          today: date                # YYYY-MM-DD, local date in `timezone`
        catch_up_minutes: 1440       # optional, default 1440 (one day)
        enabled: true                # optional, default true

Decisions (each one is tested in ``tests/test_scheduled_workflows.py``):

**Which occurrence fires.** An occurrence is a UTC minute (see
:mod:`kompany.core.cron` for the time-zone and daylight-saving rules).
Every tick takes, per schedule, the *latest* occurrence at or before now.
A 300-second tick never lands on 06:00 exactly; the 06:03 tick sees 06:00
as the latest occurrence and starts it. Occurrences between two ticks of a
cron finer than the tick interval are coalesced into the latest one: a
schedule starts at most once per tick.

**Never twice.** Starting an occurrence means inserting its row into
``scheduled_workflow_runs``, whose primary key is ``(schedule_id,
occurrence_utc)``. The insert happens before the run, in one SQLite
statement, so a second ticker (another process on the same data dir), a
later tick, or a restarted daemon finds the row and does nothing. A run
that crashes is not retried; the next occurrence is the next chance.

**Downtime.** After downtime only the latest missed occurrence is
considered, never a burst. It starts if it is at most ``catch_up_minutes``
old (default one day), else it is recorded as ``skipped_missed``. The
effective window is never shorter than two tick intervals plus a minute,
so ``catch_up_minutes: 0`` means "skip what was missed while down" without
skipping normal ticks. A new schedule (or an edited ``cron`` or
``timezone``) is baselined when first seen and waits for its next
occurrence: adding config never fires at once.

**Overlap.** If the previous run of the same schedule is still running (or
any open approval card carries its trigger: the first gate, a revised
successor card or a later gate; or an approved card is resuming it, see
:func:`resumed_run_claim`), the new occurrence is recorded as
``skipped_overlap`` and not started. Runs hold a lease in their row that
a small thread of the owning process renews every lease/3, independent of
ticks; the lease of a process that died
expires after ``max(900 s, 3 ticks)`` and its row becomes ``abandoned``.

**Non-blocking.** The tick only claims and starts. Running scheduled runs
count as ``workflow_run`` operations in the drain registry, so
``ready_for_restart`` waits for them. Each run executes on its
own daemon thread, so a slow or failing workflow never delays task
assignment or the other schedules. At most :data:`MAX_CONCURRENT_RUNS`
scheduled runs execute at once per process; a due occurrence over the cap
is deferred to the next tick (``scheduled_workflow_deferred``), oldest
first.

**Invalid config.** Each entry is validated on every tick: unknown keys,
missing or unknown ``workflow_id``, bad ``cron``, unknown ``timezone``,
inputs that are not plain data, unknown input names, duplicate ``id``. A
bad entry is reported as a ``scheduled_workflow_invalid:<label>:<reason>``
tick action and a warning log (once per process); the other entries and
the tick go on. ``kompany workflows schedules`` shows the same report.

**Same checks as a manual run.** The run calls ``engine.run_workflow``,
the same call ``kompany workflows run`` makes: approval-tier steps file
inbox cards and pause, LLM cost is booked to the ledger by the agents,
permission gates apply. No shell is involved. Inputs are data: they must
be JSON-like scalars, lists and maps with identifier keys, and prompt
templates substitute them with ``str.format_map``, which never re-reads a
substituted value as a template.

**Occurrence inputs.** ``inputs`` are the same on every run.
``occurrence_inputs`` maps an input name to a *kind* from a closed list
(:data:`OCCURRENCE_INPUT_KINDS`); today only ``date``: the occurrence's
local date (``YYYY-MM-DD``) in the schedule's time zone. It is computed
from the occurrence, not from when the run starts, so a late start or a
catch-up after midnight keeps the date of the due time. No templates or
expressions, and nothing is derived from an input's name. A name in both
maps, an unknown kind or (when the workflow declares inputs) an undeclared
name is invalid config. The values are passed as ordinary inputs, so an
approval card stores them and a resumed run keeps them, and they are
recorded in the run's ``trigger``.

**Run records.** ``workflow.*`` audit rows and the run result carry
``trigger: {type: schedule, schedule_id, occurrence, ...}``, also after an
approval resumes the run. ``scheduled_workflow_runs`` links each
occurrence to its ``run_id`` and final status.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import socket
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo

from kompany.core.cron import CronSpec

log = logging.getLogger(__name__)

MAX_CONCURRENT_RUNS = 2
DEFAULT_CATCH_UP_MINUTES = 24 * 60
MAX_CATCH_UP_MINUTES = 7 * 24 * 60
# How far back a tick looks for a missed occurrence (to record it as
# skipped). Older occurrences are neither run nor recorded.
LOOKBACK = timedelta(days=8)
MIN_LEASE_SECONDS = 900
INPUTS_MAX_BYTES = 16 * 1024
NEXT_OCCURRENCE_HORIZON = timedelta(days=35)

ALLOWED_KEYS = frozenset(
    {"id", "workflow_id", "cron", "timezone", "project_id", "inputs", "occurrence_inputs",
     "enabled", "catch_up_minutes"}
)
# ``occurrence_inputs`` kinds: a closed list, no templates or expressions.
# Each maps the occurrence (a UTC instant) and the schedule's time zone to a
# plain value. ``date``: the occurrence's local date, ``YYYY-MM-DD``.
OCCURRENCE_INPUT_KINDS: dict[str, Any] = {
    "date": lambda occurrence, tz: occurrence.astimezone(tz).date().isoformat(),
}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_INPUT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_BASELINE_PREFIX = "scheduled_workflow.baseline."

# Statuses of a row in scheduled_workflow_runs.
RUNNING = "running"
SKIPPED_OVERLAP = "skipped_overlap"
SKIPPED_MISSED = "skipped_missed"
ABANDONED = "abandoned"
FAILED = "failed"


class ScheduleError(ValueError):
    """One ``scheduled_workflows`` entry is invalid."""


@dataclass(frozen=True)
class Schedule:
    id: str
    workflow_id: str
    cron: CronSpec
    timezone: str
    tz: tzinfo
    project_id: str | None
    inputs: dict[str, Any]
    catch_up: timedelta
    enabled: bool
    # Input name -> kind (see OCCURRENCE_INPUT_KINDS), filled per occurrence.
    occurrence_inputs: dict[str, str] = field(default_factory=dict)
    # Changes when cron or timezone change: re-baselines the schedule.
    fingerprint: str = field(default="")

    def occurrence_values(self, occurrence: datetime) -> dict[str, Any]:
        """Values of ``occurrence_inputs`` for one occurrence (not its start
        time: a late start or a catch-up after midnight keeps the date of
        the occurrence)."""
        return {
            name: OCCURRENCE_INPUT_KINDS[kind](occurrence, self.tz)
            for name, kind in self.occurrence_inputs.items()
        }

    def run_inputs(self, occurrence: datetime) -> dict[str, Any]:
        """Fixed ``inputs`` plus the occurrence values, as a fresh copy."""
        return {**copy.deepcopy(self.inputs), **self.occurrence_values(occurrence)}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _check_plain_data(value: Any, path: str, depth: int = 0) -> None:
    if depth > 8:
        raise ScheduleError(f"{path} is nested too deeply")
    if value is None or isinstance(value, (str, bool, int, float)):
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check_plain_data(item, f"{path}[{i}]", depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ScheduleError(f"{path} has a non-string key {key!r}")
            _check_plain_data(item, f"{path}.{key}", depth + 1)
        return
    raise ScheduleError(f"{path} must be a string, number, boolean, list or map, not {type(value).__name__}")


def _fingerprint(*parts: Any) -> str:
    blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def parse_schedule(
    entry: Any, known_workflows: Mapping[str, frozenset[str]] | None = None
) -> Schedule:
    """Validate one entry. ``known_workflows`` maps id → declared input names.

    ``known_workflows=None`` skips the workflow and input-name checks.
    """
    if not isinstance(entry, dict):
        raise ScheduleError(f"entry must be a map, not {type(entry).__name__}")
    unknown = sorted(str(k) for k in entry if k not in ALLOWED_KEYS)
    if unknown:
        raise ScheduleError(f"unknown key(s) {', '.join(unknown)}")
    workflow_id = entry.get("workflow_id")
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        raise ScheduleError("workflow_id is missing")
    if known_workflows is not None and workflow_id not in known_workflows:
        raise ScheduleError(f"unknown workflow {workflow_id!r}")
    tz_name = entry.get("timezone")
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ScheduleError("timezone is missing (IANA name, e.g. Europe/Stockholm)")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — ZoneInfoNotFoundError, ValueError on bad paths
        raise ScheduleError(f"unknown timezone {tz_name!r}") from None
    try:
        cron = CronSpec(entry.get("cron"))
    except ValueError as exc:
        raise ScheduleError(str(exc)) from None
    project_id = entry.get("project_id")
    if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
        raise ScheduleError("project_id must be a non-empty string")
    inputs = entry.get("inputs")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise ScheduleError("inputs must be a map")
    for key in inputs:
        if not isinstance(key, str) or not _INPUT_KEY_RE.match(key):
            raise ScheduleError(f"input name {key!r} is not an identifier")
    _check_plain_data(inputs, "inputs")
    if len(json.dumps(inputs)) > INPUTS_MAX_BYTES:
        raise ScheduleError(f"inputs are larger than {INPUTS_MAX_BYTES} bytes")
    occurrence_inputs = entry.get("occurrence_inputs")
    if occurrence_inputs is None:
        occurrence_inputs = {}
    if not isinstance(occurrence_inputs, dict):
        raise ScheduleError("occurrence_inputs must be a map of input name to kind")
    for key, kind in occurrence_inputs.items():
        if not isinstance(key, str) or not _INPUT_KEY_RE.match(key):
            raise ScheduleError(f"occurrence input name {key!r} is not an identifier")
        if not isinstance(kind, str) or kind not in OCCURRENCE_INPUT_KINDS:
            raise ScheduleError(
                f"occurrence input {key!r} has unknown kind {kind!r} "
                f"(known: {', '.join(sorted(OCCURRENCE_INPUT_KINDS))})"
            )
    clash = sorted(set(inputs) & set(occurrence_inputs))
    if clash:
        raise ScheduleError(f"input(s) {', '.join(clash)} set in both inputs and occurrence_inputs")
    declared = (known_workflows or {}).get(workflow_id)
    if declared:
        extra = sorted((set(inputs) | set(occurrence_inputs)) - declared)
        if extra:
            raise ScheduleError(f"workflow {workflow_id!r} has no input(s) {', '.join(extra)}")
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ScheduleError("enabled must be true or false")
    catch_up = entry.get("catch_up_minutes", DEFAULT_CATCH_UP_MINUTES)
    if isinstance(catch_up, bool) or not isinstance(catch_up, int) or not 0 <= catch_up <= MAX_CATCH_UP_MINUTES:
        raise ScheduleError(f"catch_up_minutes must be a whole number 0-{MAX_CATCH_UP_MINUTES}")
    schedule_id = entry.get("id")
    if schedule_id is None:
        schedule_id = f"{workflow_id}@" + _fingerprint(
            workflow_id, project_id, cron.expr, tz_name, inputs, occurrence_inputs
        )
    elif not isinstance(schedule_id, str) or not _ID_RE.match(schedule_id):
        raise ScheduleError("id must be 1-64 characters: letters, digits, _ . : -")
    return Schedule(
        id=schedule_id,
        workflow_id=workflow_id,
        cron=cron,
        timezone=tz_name,
        tz=tz,
        project_id=project_id,
        inputs=copy.deepcopy(inputs),
        catch_up=timedelta(minutes=catch_up),
        enabled=enabled,
        occurrence_inputs=dict(occurrence_inputs),
        fingerprint=_fingerprint(cron.expr, tz_name),
    )


def _label(entry: Any, index: int) -> str:
    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and _ID_RE.match(entry["id"]):
        return entry["id"]
    if isinstance(entry, dict) and isinstance(entry.get("workflow_id"), str):
        return f"#{index}:{entry['workflow_id'][:64]}"
    return f"#{index}"


def parse_schedules(
    raw: Any, known_workflows: Mapping[str, frozenset[str]] | None = None
) -> tuple[list[Schedule], list[tuple[str, str]]]:
    """Validate the whole ``scheduled_workflows`` value.

    Returns ``(schedules, invalid)``; ``invalid`` is ``[(label, reason)]``.
    Disabled entries are validated and returned with ``enabled=False``.
    """
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [("scheduled_workflows", "must be a list of entries")]
    schedules: list[Schedule] = []
    invalid: list[tuple[str, str]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        label = _label(entry, index)
        try:
            schedule = parse_schedule(entry, known_workflows)
            if schedule.id in seen:
                raise ScheduleError(f"duplicate schedule id {schedule.id!r}")
        except ScheduleError as exc:
            invalid.append((label, str(exc)))
            continue
        seen.add(schedule.id)
        schedules.append(schedule)
    return schedules, invalid


def known_workflows() -> dict[str, frozenset[str]] | None:
    """Registered workflow ids → declared input names. ``None`` if unknown."""
    from kompany.core import workflows_registry

    try:
        ids = workflows_registry.list_workflows()
    except Exception:  # noqa: BLE001 — registry broken: skip the check, runs still fail cleanly
        log.exception("scheduled workflows: workflow registry unavailable")
        return None
    out: dict[str, frozenset[str]] = {}
    for workflow_id in ids:
        try:
            runner = workflows_registry.get(workflow_id)
            names = frozenset(str(s["name"]) for s in (runner.inputs or []) if s.get("name"))
        except Exception:  # noqa: BLE001 — a broken workflow still exists; the run reports it
            names = frozenset()
        out[workflow_id] = names
    return out


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def _short(text: Any, limit: int = 300) -> str:
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _keep_lease(db: Any, lease: timedelta, where: str, params: tuple, name: str) -> threading.Event:
    """Renew ``lease_until`` of the matching running row(s) every lease/3.

    Runs on its own daemon thread, so the lease of a live run never depends
    on the ticker reaching its next tick (a long ``advance`` step can hold
    the tick past the lease). Set the returned event to stop it.
    """
    stop = threading.Event()

    def _renew() -> None:
        while not stop.wait(lease.total_seconds() / 3):
            try:
                with db.locked():
                    db.execute(
                        f"UPDATE scheduled_workflow_runs SET lease_until = ? "
                        f"WHERE status = 'running' AND {where}",
                        (_iso(datetime.now(UTC) + lease), *params),
                    )
                    db.commit()
            except Exception:  # noqa: BLE001 — retried on the next interval
                log.exception("scheduled workflow lease renewal failed (%s)", name)

    threading.Thread(target=_renew, name=f"scheduled-workflow-lease:{name}", daemon=True).start()
    return stop


class WorkflowScheduler:
    """Claims due occurrences and runs them off the tick thread."""

    def __init__(self, engine: Any, tick_interval_seconds: int = 300, *, spawn: Any = None):
        self._engine = engine
        self.tick_interval_seconds = max(1, int(tick_interval_seconds))
        self.lease = timedelta(seconds=max(MIN_LEASE_SECONDS, 3 * self.tick_interval_seconds))
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._lock = threading.Lock()
        self._inflight: dict[str, threading.Thread] = {}
        self._reported_invalid: set[tuple[str, str]] = set()
        # Drain counts entered at claim time, before the worker starts, so a
        # drain never sees a claimed run as idle; the worker exits them.
        self._drains: dict[tuple[str, str], Any] = {}
        # Tests pass ``spawn`` to run synchronously or hold a run open.
        self._spawn = spawn or self._spawn_thread

    @property
    def db(self) -> Any:
        return self._engine.db

    # -- public --------------------------------------------------------

    def tick(self, now: datetime) -> list[str]:
        """One scheduling pass. ``now`` must be timezone-aware. Never raises
        for a bad entry or a failing run."""
        raw = getattr(self._engine.settings, "scheduled_workflows", None)
        with self._lock:
            busy = bool(self._inflight)
        if not raw and not busy:
            return []  # feature unused: no database work at all
        self._renew_and_reap(now)
        if not raw:
            return []
        actions: list[str] = []
        schedules, invalid = parse_schedules(raw, known_workflows())
        for label, reason in invalid:
            actions.append(f"scheduled_workflow_invalid:{label}:{reason}")
            if (label, reason) not in self._reported_invalid:
                self._reported_invalid.add((label, reason))
                log.warning("scheduled workflow %s is invalid: %s", label, reason)
        due: list[tuple[datetime, Schedule]] = []
        for schedule in schedules:
            if not schedule.enabled:
                continue
            try:
                occurrence = self._due_occurrence(schedule, now, actions)
            except Exception:  # noqa: BLE001 — one schedule must not stop the others
                log.exception("scheduled workflow %s: scheduling failed", schedule.id)
                actions.append(f"scheduled_workflow_error:{schedule.id}")
                continue
            if occurrence is not None:
                due.append((occurrence, schedule))
        due.sort(key=lambda item: (item[0], item[1].id))  # oldest first: fair under the cap
        for occurrence, schedule in due:
            try:
                actions.append(self._start(schedule, occurrence, now))
            except Exception:  # noqa: BLE001
                log.exception("scheduled workflow %s: start failed", schedule.id)
                actions.append(f"scheduled_workflow_error:{schedule.id}")
        return [a for a in actions if a]

    def wait_idle(self, timeout: float = 10.0) -> None:
        """Join running scheduled runs (tests and orderly shutdown)."""
        with self._lock:
            threads = list(self._inflight.values())
        for thread in threads:
            thread.join(timeout)

    # -- occurrence selection -----------------------------------------

    def _grace(self, schedule: Schedule) -> timedelta:
        return max(schedule.catch_up, timedelta(seconds=2 * self.tick_interval_seconds + 60))

    def _baseline(self, schedule: Schedule, now: datetime) -> datetime:
        key = _BASELINE_PREFIX + schedule.id
        value = json.dumps({"fingerprint": schedule.fingerprint, "at": _iso(now)})
        with self.db.locked():
            row = self.db.execute("SELECT value FROM company_config WHERE key = ?", (key,)).fetchone()
            stored = json.loads(row["value"]) if row else {}
            if stored.get("fingerprint") != schedule.fingerprint:
                # First sight, or cron/timezone changed: start over from now.
                self.db.execute(
                    """INSERT INTO company_config (key, value, updated_at)
                       VALUES (?, ?, datetime('now'))
                       ON CONFLICT(key) DO UPDATE SET
                         value = excluded.value, updated_at = excluded.updated_at""",
                    (key, value),
                )
                self.db.commit()
                stored = {"at": _iso(now)}
        return datetime.fromisoformat(stored["at"])

    def _row(self, schedule_id: str, occurrence: datetime) -> Any:
        return self.db.execute(
            "SELECT * FROM scheduled_workflow_runs WHERE schedule_id = ? AND occurrence_utc = ?",
            (schedule_id, _iso(occurrence)),
        ).fetchone()

    def _due_occurrence(self, schedule: Schedule, now: datetime, actions: list[str]) -> datetime | None:
        baseline = self._baseline(schedule, now)
        floor = max(baseline, now - LOOKBACK)
        occurrence = schedule.cron.latest(now, schedule.tz, floor)
        if occurrence is None or self._row(schedule.id, occurrence) is not None:
            return None
        if now - occurrence > self._grace(schedule):
            if self._record(schedule, occurrence, SKIPPED_MISSED, now, {
                "reason": "missed while not ticking; older than catch_up_minutes",
                "late_seconds": int((now - occurrence).total_seconds()),
            }):
                actions.append(f"scheduled_workflow_skipped_missed:{schedule.id}:{_iso(occurrence)}")
                self._audit_skip(schedule, occurrence, SKIPPED_MISSED)
            return None
        return occurrence

    # -- claiming ------------------------------------------------------

    def _record(self, schedule: Schedule, occurrence: datetime, status: str, now: datetime,
                detail: dict[str, Any]) -> bool:
        with self.db.locked():
            cur = self.db.execute(
                """INSERT OR IGNORE INTO scheduled_workflow_runs
                   (schedule_id, occurrence_utc, workflow_id, status, owner, claimed_at,
                    finished_at, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (schedule.id, _iso(occurrence), schedule.workflow_id, status, self.owner,
                 _iso(now), _iso(now), json.dumps(detail)),
            )
            self.db.commit()
        return cur.rowcount == 1

    def _paused_pending(self, schedule: Schedule) -> bool:
        """Is a run of this schedule waiting on an open approval card?

        Looks at every open card, not only the one the run first filed: a
        revision creates a successor card (payload copied, trigger
        included) and approving one gate can pause the resumed run at the
        next gate with a new card. Both carry this schedule's trigger.
        """
        approvals = getattr(self._engine, "approvals", None)
        if approvals is None:
            return False
        for status in ("pending", "snoozed"):
            for request in approvals.list_by_status(status):
                trigger = (getattr(request, "payload", None) or {}).get("trigger") or {}
                if trigger.get("type") == "schedule" and trigger.get("schedule_id") == schedule.id:
                    return True
        return False

    def _start(self, schedule: Schedule, occurrence: datetime, now: datetime) -> str:
        with self._lock:
            local_busy = schedule.id in self._inflight
            at_cap = len(self._inflight) >= MAX_CONCURRENT_RUNS
        if local_busy or self._paused_pending(schedule):
            return self._skip_overlap(schedule, occurrence, now)
        if at_cap:
            return f"scheduled_workflow_deferred:{schedule.id}"
        lease_until = _iso(now + self.lease)
        with self.db.locked():
            cur = self.db.execute(
                """INSERT OR IGNORE INTO scheduled_workflow_runs
                   (schedule_id, occurrence_utc, workflow_id, status, owner, claimed_at, lease_until)
                   SELECT ?, ?, ?, 'running', ?, ?, ?
                   WHERE NOT EXISTS (
                       SELECT 1 FROM scheduled_workflow_runs
                       WHERE schedule_id = ? AND status = 'running' AND lease_until > ?)
                   -- Same statement, so another process cannot move its run
                   -- from 'running' to paused-on-a-card between two checks.
                   AND NOT EXISTS (
                       SELECT 1 FROM approval_requests
                       WHERE action_type = 'workflow_step'
                         AND status IN ('pending', 'snoozed')
                         AND CASE WHEN json_valid(payload)
                                  THEN json_extract(payload, '$.trigger.schedule_id') END = ?)""",
                (schedule.id, _iso(occurrence), schedule.workflow_id, self.owner, _iso(now),
                 lease_until, schedule.id, _iso(now), schedule.id),
            )
            self.db.commit()
        if cur.rowcount != 1:
            if self._row(schedule.id, occurrence) is not None:
                return ""  # another ticker claimed this occurrence first
            return self._skip_overlap(schedule, occurrence, now)
        trigger = {
            "type": "schedule",
            "schedule_id": schedule.id,
            "occurrence": _iso(occurrence),
            "cron": schedule.cron.expr,
            "timezone": schedule.timezone,
        }
        values = schedule.occurrence_values(occurrence)
        if values:
            trigger["occurrence_inputs"] = values
        from kompany.core.drain import get_drain_registry

        drain = get_drain_registry().track("workflow_run")
        drain.__enter__()
        with self._lock:
            self._drains[(schedule.id, _iso(occurrence))] = drain
        thread = self._spawn(schedule, occurrence, trigger)
        if thread is not None:
            with self._lock:
                self._inflight[schedule.id] = thread
            thread.start()
        else:  # a test spawn that ran inline (or not at all)
            with self._lock:
                leftover = self._drains.pop((schedule.id, _iso(occurrence)), None)
            if leftover is not None:
                leftover.__exit__(None, None, None)
        return f"scheduled_workflow_started:{schedule.id}:{schedule.workflow_id}"

    def _skip_overlap(self, schedule: Schedule, occurrence: datetime, now: datetime) -> str:
        if not self._record(schedule, occurrence, SKIPPED_OVERLAP, now,
                            {"reason": "previous run of this schedule still in progress"}):
            return ""
        self._audit_skip(schedule, occurrence, SKIPPED_OVERLAP)
        return f"scheduled_workflow_skipped_overlap:{schedule.id}:{_iso(occurrence)}"

    def _renew_and_reap(self, now: datetime) -> None:
        with self._lock:
            live = [sid for sid, t in self._inflight.items() if t.is_alive()]
        with self.db.locked():
            for schedule_id in live:
                self.db.execute(
                    """UPDATE scheduled_workflow_runs SET lease_until = ?
                       WHERE schedule_id = ? AND owner = ? AND status = 'running'""",
                    (_iso(now + self.lease), schedule_id, self.owner),
                )
            reaped = self.db.execute(
                """UPDATE scheduled_workflow_runs
                   SET status = 'abandoned', finished_at = ?,
                       detail = '{"reason": "lease expired: the process running it stopped"}'
                   WHERE status = 'running' AND lease_until <= ?""",
                (_iso(now), _iso(now)),
            )
            # Always commit: the UPDATE opened a write transaction even when
            # it touched no row, and an open one blocks other processes.
            self.db.commit()
        if reaped.rowcount:
            log.warning("scheduled workflows: %d run(s) abandoned after lease expiry", reaped.rowcount)

    # -- running -------------------------------------------------------

    def _spawn_thread(self, schedule: Schedule, occurrence: datetime,
                      trigger: dict[str, Any]) -> threading.Thread:
        return threading.Thread(
            target=self.run_claimed,
            args=(schedule, occurrence, trigger),
            name=f"scheduled-workflow:{schedule.id}",
            daemon=True,
        )

    def run_claimed(self, schedule: Schedule, occurrence: datetime, trigger: dict[str, Any]) -> None:
        """Run one claimed occurrence and record its outcome. Never raises."""
        from kompany.core.drain import get_drain_registry

        with self._lock:
            drain = self._drains.pop((schedule.id, _iso(occurrence)), None)
        if drain is None:  # called directly, not through _start
            drain = get_drain_registry().track("workflow_run")
            drain.__enter__()
        status, run_id, detail = FAILED, None, {}
        keeper = _keep_lease(
            self.db, self.lease, "schedule_id = ? AND occurrence_utc = ? AND owner = ?",
            (schedule.id, _iso(occurrence), self.owner), schedule.id,
        )
        try:
            result = self._engine.run_workflow(
                schedule.workflow_id,
                schedule.run_inputs(occurrence),
                project_id=schedule.project_id,
                trigger=trigger,
            )
            result = result or {}
            status = str(result.get("status") or "unknown")
            run_id = result.get("run_id")
            failed = [s for s in result.get("steps") or [] if s.get("error")]
            detail = {
                "total_cost_usd": result.get("total_cost_usd"),
                "approval_id": result.get("approval_id"),
                "paused_at": result.get("paused_at"),
                "reason": _short(result["reason"]) if result.get("reason") else None,
                "error": _short(failed[0]["error"]) if failed else None,
            }
        except Exception as exc:  # noqa: BLE001 — recorded; the next occurrence tries again
            log.exception("scheduled workflow %s failed", schedule.id)
            detail = {"error": f"{type(exc).__name__}: {_short(exc)}"}
            self._audit("scheduled_workflow.failed",
                        f"Scheduled workflow {schedule.workflow_id} failed before it ran",
                        schedule, occurrence, {"error": detail["error"]})
        finally:
            keeper.set()
            try:
                with self.db.locked():
                    self.db.execute(
                        """UPDATE scheduled_workflow_runs
                           SET status = ?, run_id = ?, finished_at = ?, lease_until = NULL,
                               detail = ?
                           WHERE schedule_id = ? AND occurrence_utc = ? AND owner = ?""",
                        (status, run_id, _iso(datetime.now(UTC)),
                         json.dumps({k: v for k, v in detail.items() if v is not None}),
                         schedule.id, _iso(occurrence), self.owner),
                    )
                    self.db.commit()
            except Exception:  # noqa: BLE001
                log.exception("scheduled workflow %s: could not record outcome", schedule.id)
            with self._lock:
                if self._inflight.get(schedule.id) is threading.current_thread():
                    del self._inflight[schedule.id]
            drain.__exit__(None, None, None)

    # -- audit ---------------------------------------------------------

    def _audit(self, event: str, action: str, schedule: Schedule, occurrence: datetime,
               extra: dict[str, Any]) -> None:
        audit = getattr(self._engine, "audit", None)
        if audit is None:
            return
        try:
            audit.record(event, action, detail={
                "workflow_id": schedule.workflow_id,
                "trigger": {"type": "schedule", "schedule_id": schedule.id,
                            "occurrence": _iso(occurrence)},
                **extra,
            }, project_id=schedule.project_id)
        except Exception:  # noqa: BLE001 — audit is advisory here
            log.exception("scheduled workflow audit failed")

    def _audit_skip(self, schedule: Schedule, occurrence: datetime, status: str) -> None:
        self._audit("scheduled_workflow.skipped",
                    f"Scheduled workflow {schedule.workflow_id} skipped ({status})",
                    schedule, occurrence, {"status": status})


# ---------------------------------------------------------------------------
# Resumed runs (approval effect)
# ---------------------------------------------------------------------------


@contextmanager
def resumed_run_claim(engine: Any, trigger: Mapping[str, Any] | None) -> Iterator[dict[str, Any]]:
    """Hold the schedule's claim while an approved scheduled run resumes.

    Approving a ``workflow_step`` card resumes the run synchronously, in
    whatever process handled the approval, after the card is already
    ``approved``. Without a claim, the next occurrence could start next to
    it. This marks the occurrence row ``running`` with a lease renewed by a
    small thread, then records the final status. The caller stores the run
    result in ``holder["result"]``. A no-op for manual runs.
    """
    holder: dict[str, Any] = {}
    if not trigger or trigger.get("type") != "schedule":
        yield holder
        return
    db = engine.db
    key = (str(trigger.get("schedule_id")), str(trigger.get("occurrence")))
    owner = f"resume:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    lease = timedelta(seconds=MIN_LEASE_SECONDS)

    def _write(sql: str, params: tuple) -> None:
        with db.locked():
            db.execute(sql, params)
            db.commit()

    try:
        _write(
            """UPDATE scheduled_workflow_runs
               SET status = 'running', owner = ?, lease_until = ?, finished_at = NULL
               WHERE schedule_id = ? AND occurrence_utc = ?""",
            (owner, _iso(datetime.now(UTC) + lease), *key),
        )
    except Exception:  # noqa: BLE001 — never block the approval itself
        log.exception("scheduled workflow %s: could not claim resumed run", key[0])
        yield holder
        return
    from kompany.core.drain import get_drain_registry

    stop = _keep_lease(db, lease, "owner = ?", (owner,), f"resume:{key[0]}")
    drain = get_drain_registry().track("workflow_run")
    drain.__enter__()
    try:
        yield holder
    finally:
        stop.set()
        result = holder.get("result") or {}
        failed = [st for st in result.get("steps") or [] if st.get("error")]
        detail = {
            "resumed_run_id": result.get("run_id"),
            "approval_id": result.get("approval_id"),
            "paused_at": result.get("paused_at"),
            "total_cost_usd": result.get("total_cost_usd"),
            "reason": _short(result["reason"]) if result.get("reason") else None,
            "error": _short(failed[0]["error"]) if failed else None,
        }
        try:
            _write(
                """UPDATE scheduled_workflow_runs
                   SET status = ?, finished_at = ?, lease_until = NULL, detail = ?
                   WHERE owner = ?""",
                (str(result.get("status") or FAILED), _iso(datetime.now(UTC)),
                 json.dumps({k: v for k, v in detail.items() if v is not None}), owner),
            )
        except Exception:  # noqa: BLE001
            log.exception("scheduled workflow %s: could not record resumed outcome", key[0])
        finally:
            drain.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Status view (``kompany workflows schedules``)
# ---------------------------------------------------------------------------


def describe_schedules(engine: Any, now: datetime | None = None, *, recent: int = 3) -> list[dict[str, Any]]:
    """Each configured entry with validity, next occurrence and recent runs."""
    now = now or datetime.now(UTC)
    raw = getattr(engine.settings, "scheduled_workflows", None) or []
    schedules, invalid = parse_schedules(raw, known_workflows())
    rows: list[dict[str, Any]] = [
        {"id": label, "valid": False, "error": reason} for label, reason in invalid
    ]
    for schedule in schedules:
        nxt = schedule.cron.next_after(now, schedule.tz, NEXT_OCCURRENCE_HORIZON)
        runs = engine.db.execute(
            """SELECT occurrence_utc, status, run_id, finished_at, detail
               FROM scheduled_workflow_runs WHERE schedule_id = ?
               ORDER BY occurrence_utc DESC LIMIT ?""",
            (schedule.id, recent),
        ).fetchall()
        rows.append({
            "id": schedule.id,
            "valid": True,
            "enabled": schedule.enabled,
            "workflow_id": schedule.workflow_id,
            "cron": schedule.cron.expr,
            "timezone": schedule.timezone,
            "project_id": schedule.project_id,
            "inputs": sorted(schedule.inputs),
            "occurrence_inputs": dict(schedule.occurrence_inputs),
            "next_occurrence_inputs": schedule.occurrence_values(nxt) if nxt else None,
            "catch_up_minutes": int(schedule.catch_up.total_seconds() // 60),
            "next_occurrence": nxt.astimezone(schedule.tz).isoformat() if nxt else None,
            "recent_runs": [
                {**{k: r[k] for k in ("occurrence_utc", "status", "run_id", "finished_at")},
                 "detail": json.loads(r["detail"]) if r["detail"] else None}
                for r in runs
            ],
        })
    return rows


__all__ = [
    "MAX_CONCURRENT_RUNS",
    "Schedule",
    "ScheduleError",
    "WorkflowScheduler",
    "describe_schedules",
    "known_workflows",
    "parse_schedule",
    "parse_schedules",
    "resumed_run_claim",
]
