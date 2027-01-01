"""Ticker — the engine's autonomous heartbeat (daemon tick loop).

PRD ``06-12-daemon-tick-loop`` D1: the ticker lives **in the engine**,
not in a separate scheduler process — any host that boots the engine's
background workers (sidecar server, daemon server) gets ticking for
free. It follows the :class:`kompany.core.watchdog.Watchdog` pattern
exactly: asyncio task, injectable sleeper/clock for tests, idempotent
``start``, ``contextlib.suppress(CancelledError)`` stop.

Tick actions (PRD D3, strictly bounded, each individually guarded):

1. **Runtime gate** — runtime suspended → record an idle tick, nothing
   else runs (the founder brake is ``kompany runtime suspend``).
2. **Heartbeat** — ``engine.heartbeat_once()`` (pending approvals,
   active projects, monthly subscription fee booking). Reused, never
   duplicated.
3. **Advance work** — at most ONE pending task of ONE active project
   per tick via :meth:`kompany.core.runner.ProjectRunner.run_one_pending`
   (envelope guards, per-task caps, permission gate already enforce
   spend safety). Gated by ``daemon_auto_execute``; a project with a
   pending ``project_envelope_topup`` / ``harness_budget_increase``
   approval is skipped — don't grind against a closed gate.
3b. **Scheduled workflows** — ``scheduled_workflows`` entries from
   ``config.yaml`` whose cron occurrence is due are claimed and started
   on background threads (issue #164,
   :mod:`kompany.core.scheduled_workflows`). Runs before step 3 in the
   list but never waits for a run. Same ``daemon_auto_execute`` gate.
4. **Housekeeping** — ``daemon_ticks.prune(keep=500)`` plus the EXISTING
   episodes retention hook (``engine.episodes.trim_to_retention_window``
   with the ``episode_retention_full_count`` config, the same call the
   engine's episode materialization path uses). Approval auto-unsnooze
   already runs every Watchdog scanner pass
   (``Watchdog._scan_snoozed_approvals``) — deliberately NOT duplicated
   here (code-reuse guide).
5. **Record** — one ``daemon_ticks`` row + an SSE ``daemon.tick`` event
   with ``activity_kind: "tick"`` (additive to the activity contract).

``self.actions`` is an ordered ``(name, callable)`` list so PRD 3/4
persona intents (emotion, diary, posting) can append their own steps
without touching the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable

from kompany.core.event_hub import get_event_hub
from kompany.core.harness_execution.superseded import close_superseded_slots
from kompany.core.budget_gate import projects_awaiting_budget_approval
from kompany.core.harness_execution.transient import runnable_pending
from kompany.core.soul_cycle_controls import (
    CYCLE_TASK_TITLE_PREFIX as _CYCLE_TASK_TITLE_PREFIX,
    DEFAULT_MAX_COMMENTS_PER_CYCLE,
    resolve_cycle_controls,
)
from kompany.state.daemon_ticks import DaemonTickStore
from kompany.state.export_bundle import read_exported_marker
from kompany.state.models import TaskStatus

log = logging.getLogger(__name__)

# Tick history retention (PRD: keep the last 500 ticks).
TICK_HISTORY_KEEP = 500


def _status_value(status: Any) -> str:
    return status.value if isinstance(status, TaskStatus) else str(status)


class Ticker:
    """Engine-scoped 24/7 tick loop (Watchdog precedent)."""

    def __init__(
        self,
        engine: Any,
        ticks: DaemonTickStore,
        tick_interval_seconds: int = 300,
        auto_execute: bool = True,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        hub: Any = None,
    ):
        self._engine = engine
        self._ticks = ticks
        self.tick_interval_seconds = max(1, int(tick_interval_seconds))
        self.auto_execute = bool(auto_execute)
        # ``sleeper``/``clock`` are injectable so tests can drive the loop
        # without real waiting (watchdog style). Production keeps the
        # defaults: ``asyncio.sleep`` + ``time.monotonic``.
        self._sleeper = sleeper if sleeper is not None else asyncio.sleep
        self._clock = clock if clock is not None else time.monotonic
        self._hub = hub if hub is not None else get_event_hub()
        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        # A restore from the dashboard holds back new ticks while it waits for the running one.
        self._paused = False
        self._in_tick = False
        # Held for the length of a loop tick: two ticks never overlap, also
        # not when the loop is stopped and started again during one.
        self._tick_lock = threading.Lock()
        self.last_tick_at: str | None = None
        self.tick_count: int = 0
        # Scheduled workflow triggers (issue #164), created on first use.
        # ``wall_clock`` is injectable like ``clock``; it must return an
        # aware datetime.
        self.scheduler: Any = None
        self.wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        # Ordered tick steps — PRD 3/4 persona intents extend this list.
        self.actions: list[tuple[str, Callable[[], list[str]]]] = [
            ("heartbeat", self._action_heartbeat),
            ("soul_cycles", self._action_soul_cycles),
            ("scheduled_workflows", self._action_scheduled_workflows),
            ("advance", self._action_advance),
            ("housekeeping", self._action_housekeeping),
        ]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the tick loop if not already running. Idempotent.

        The caller must already be inside a running asyncio loop; the
        engine wires this from its async entry points.
        """
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug("ticker.start called outside a running loop; deferring")
            return
        self._stopped.clear()
        self._paused = False
        self._task = loop.create_task(self._loop())

    def resume(self) -> None:
        """Allow new ticks again after :meth:`drain`."""
        self._paused = False

    async def drain(self, limit: float) -> bool:
        """Start no new tick and wait up to ``limit`` seconds for the running one.

        ``True``: no tick runs and none starts (call :meth:`stop` next).
        ``False``: a tick still runs; the ticker goes on as before (the same
        loop, never a second one).
        """
        self._paused = True
        deadline = asyncio.get_running_loop().time() + max(0.0, limit)
        while self._in_tick:
            if asyncio.get_running_loop().time() >= deadline:
                self._paused = False
                return False
            await asyncio.sleep(0.05)
        if asyncio.get_running_loop().time() >= deadline:
            # The tick ended between two checks, after the limit: still too late.
            self._paused = False
            return False
        return True

    async def stop(self) -> None:
        """Cancel the tick loop and wait for a tick in progress. Idempotent."""
        task = self._task
        self._task = None
        self._stopped.set()
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------
    # One tick
    # ------------------------------------------------------------------

    def tick_once(self) -> dict[str, Any]:
        """Run one full tick pass synchronously. Returns the tick row.

        Public so tests (and later surfaces) can drive a tick without
        the asyncio timer — same contract as ``Watchdog.scan_once``.
        """
        started_at = datetime.now(UTC).isoformat()
        t0 = self._clock()
        actions: list[str] = []
        errors: dict[str, str] = {}
        runtime = self._engine.runtime.get() or {}
        if read_exported_marker(self._engine.settings.data_dir) is not None:
            # Handoff tombstone: this company moved to another machine.
            # Never tick here — the imported copy is the live one.
            outcome = "idle_exported"
        elif runtime.get("state") == "suspended":
            outcome = "idle_suspended"
        else:
            for name, action in self.actions:
                try:
                    actions.extend(action() or [])
                except Exception as exc:  # noqa: BLE001 — one step must not kill the tick
                    log.exception("ticker action %r failed", name)
                    actions.append(f"{name}:error")
                    errors[name] = str(exc)
            outcome = "error" if errors else "ok"
        duration_ms = int(max(0.0, self._clock() - t0) * 1000)
        row = self._ticks.record(
            started_at=started_at,
            duration_ms=duration_ms,
            actions=actions,
            outcome=outcome,
            detail={"errors": errors} if errors else None,
        )
        self.last_tick_at = started_at
        self.tick_count += 1
        self._publish(outcome, actions, duration_ms)
        return row

    # ------------------------------------------------------------------
    # Tick actions (D3 order)
    # ------------------------------------------------------------------

    def _action_heartbeat(self) -> list[str]:
        """Existing engine heartbeat: approvals, projects, monthly fee.

        09-26-autopilot-reports: the payload is handed to
        ``core/heartbeat_push.py`` which pushes it to the founder only when
        the pending-approval set or runtime state changed since last push.
        """
        payload = self._engine.heartbeat_once()
        actions = ["heartbeat"]
        try:
            from kompany.core.heartbeat_push import heartbeat_push

            actions.extend(heartbeat_push(self._engine, payload or {}))
        except Exception:  # noqa: BLE001 — push is advisory; the heartbeat stands
            log.exception("heartbeat push failed")
            actions.append("heartbeat_push:error")
        return actions

    def _action_advance(self) -> list[str]:
        """Advance AT MOST one pending task of the oldest eligible project.

        ADR-0005: when the engine wires a lane dispatcher, delegate to it
        so several independent lanes can advance per tick. With the single
        default ``main`` lane the dispatcher reproduces this method's
        oldest-eligible-project, one-task-per-tick behaviour exactly — the
        legacy path below stays in place for engines without a dispatcher.
        """
        if not self.auto_execute:
            return []
        dispatcher = getattr(self._engine, "lane_dispatcher", None)
        if dispatcher is not None:
            return dispatcher.dispatch_once()
        actions: list[str] = []
        blocked = self._projects_awaiting_budget_approval()
        candidates = sorted(
            self._engine.projects.list_active(), key=lambda p: p.created_at
        )
        from kompany.core.bare_project import is_ledger_only

        for project in candidates:
            if is_ledger_only(project):
                continue  # #142: books revenue only, never runs
            tasks = self._engine.projects.list_tasks(project.id)
            # A project with NO tasks at all stays eligible: the slice
            # decomposes-if-empty (run_one_pending), so the ticker can
            # START new projects, not only continue kicked-off ones. Only
            # skip when tasks exist but none is pending (all done/failed).
            if tasks and not runnable_pending(self._engine, project.id, tasks):
                continue
            if project.id in blocked:
                actions.append(f"skipped_pending_approval:{project.id}")
                continue
            task_id = self._run_one_pending(project.id)
            if task_id:
                actions.append(f"advanced_task:{task_id}")
                return actions
        if not actions:
            actions.append("no_work")
        return actions

    def _action_soul_cycles(self) -> list[str]:
        """File recurring cycle tasks for souls that declare ``cycle_cadence``.

        Scans discovered ``AgentSoul`` plugins for a ``cycle_cadence`` block
        in their YAML. For each soul whose ``hours_local`` (or legacy
        ``hours_cet``) contains the current Stockholm-local hour, finds the
        active project whose name contains ``project_name_substring`` and —
        if no pending cycle task for that role already exists in it — files
        one. The task is then picked up by ``_action_advance`` like any
        other pending task.

        This is the single authoritative external-action scheduler (e.g.
        LinkedIn growth cycles): a soul's YAML declares its own cadence, so
        no separate systemd timer / cron process should also drive the same
        integration — that duplicates external actions (posts, comments).

        Idempotent within an hour: a second tick in the same local hour
        will see the just-filed task still pending and skip. Recurrence
        across days falls out of "task completes → next day's hour hits →
        new task filed" — no recurring-task model needed.

        Best-effort: a broken soul YAML or missing project is logged and
        skipped, never fatal to the tick.
        """
        actions: list[str] = []
        try:
            from kompany.plugins.loader import registered

            souls = registered("soul")
        except Exception:  # noqa: BLE001
            return actions
        local_hour = _current_local_hour()
        if local_hour is None:
            return actions
        cycle_slot = _current_cycle_slot(local_hour)
        for soul in souls:
            try:
                cadence = _soul_cycle_cadence(soul)
            except Exception:  # noqa: BLE001
                continue
            if not cadence:
                continue
            role = getattr(soul, "role", "")
            if not role:
                continue
            cadence = _resolved_cycle_cadence(self._engine, role, cadence)
            scheduler_mode = str(cadence.get("scheduler_mode", "native")).strip().lower()
            if scheduler_mode == "disabled":
                project = _find_cycle_project(self._engine, cadence)
                if project is not None:
                    actions.extend(
                        _cancel_pending_cycle_tasks(self._engine, project.id, role)
                    )
                continue
            if scheduler_mode not in {"native", "dry_run"}:
                continue
            if _uses_random_schedule(cadence):
                role_slot = _due_random_slot(role, cadence, _current_local_time())
                if role_slot is None:
                    continue
            else:
                hours = cadence.get("hours_local") or cadence.get("hours_cet") or []
                if local_hour not in hours:
                    continue
                role_slot = cycle_slot
            project = _find_cycle_project(self._engine, cadence)
            if project is None:
                continue
            if _has_pending_cycle_task(
                self._engine,
                project.id,
                role,
                cycle_slot=role_slot,
            ):
                continue
            integration_id = _soul_integration_id(soul)
            task_id = _file_cycle_task(
                self._engine, project, role, cadence,
                integration_id=integration_id,
                cycle_slot=role_slot,
            )
            if task_id:
                actions.append(f"soul_cycle_filed:{role}:{task_id}")
        return actions

    def _action_scheduled_workflows(self) -> list[str]:
        """Start the ``scheduled_workflows`` occurrences that are due.

        Issue #164: workflows that must run daily/weekly are scheduled by
        the engine itself, not by an external cron calling the CLI. Gated
        by ``daemon_auto_execute`` like the advance step, since a run
        spends. Runs execute on their own threads, so this step returns
        at once and never delays ``advance``. Rules (which occurrence,
        downtime, DST, overlap, invalid config) live in
        :mod:`kompany.core.scheduled_workflows`.
        """
        if not self.auto_execute:
            return []
        if self.scheduler is None:
            from kompany.core.scheduled_workflows import WorkflowScheduler

            self.scheduler = WorkflowScheduler(self._engine, self.tick_interval_seconds)
        return self.scheduler.tick(self.wall_clock())

    def _action_housekeeping(self) -> list[str]:
        """Close replaced cycle slots, prune tick history, trim episodes."""
        actions = [f"slot_superseded:{t}" for t in close_superseded_slots(self._engine)]
        removed = self._ticks.prune(keep=TICK_HISTORY_KEEP)
        if removed:
            actions.append(f"pruned_ticks:{removed}")
        episodes = getattr(self._engine, "episodes", None)
        trim = getattr(episodes, "trim_to_retention_window", None)
        if callable(trim):
            get_cfg = getattr(self._engine, "_get_int_config", None)
            max_full = (
                get_cfg("episode_retention_full_count", default=50)
                if callable(get_cfg)
                else 50
            )
            trimmed = trim(max_full)
            if trimmed:
                actions.append(f"episodes_trimmed:{len(trimmed)}")
        # Remote backup (07-14 step 5): upload an encrypted bundle every
        # ~24h (288 ticks at 300s). Best-effort — failures are logged,
        # never fatal to the tick.
        if self.tick_count % 288 == 0 and self.tick_count > 0:
            rb = self._maybe_remote_backup()
            if rb:
                actions.append(rb)
        return actions

    def _maybe_remote_backup(self) -> str | None:
        """Upload an encrypted bundle to remote storage if configured."""
        cfg_dict = getattr(self._engine.settings, "remote_backup", None)
        if not cfg_dict or not isinstance(cfg_dict, dict):
            return None
        try:
            from kompany.state.remote_backup import (
                RemoteBackupConfig,
                RemoteBackupError,
                upload_bundle,
            )
            cfg = RemoteBackupConfig.from_dict(cfg_dict)
            result = upload_bundle(cfg, self._engine.settings.data_dir)
            return f"remote_backup:{result['key']}"
        except Exception as exc:  # noqa: BLE001 — best-effort
            log.warning("remote backup failed: %s", exc)
            return "remote_backup:error"

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _projects_awaiting_budget_approval(self) -> set[str]:
        """Project ids with an open, still-relevant budget approval."""
        return projects_awaiting_budget_approval(self._engine)

    def _run_one_pending(self, project_id: str) -> str | None:
        # Lazy import mirrors engine.py's own ProjectRunner imports and
        # keeps core/ticker.py free of an import-time runner dependency.
        from kompany.core.runner import ProjectRunner

        return ProjectRunner(self._engine).run_one_pending(project_id)

    def _publish(
        self, outcome: str, actions: list[str], duration_ms: int
    ) -> None:
        try:
            self._hub.publish(
                "daemon.tick",
                {
                    "activity_kind": "tick",
                    "outcome": outcome,
                    "actions": actions,
                    "duration_ms": duration_ms,
                },
            )
        except Exception:  # noqa: BLE001 — live feed is best-effort
            pass

    def _tick_exclusive(self) -> None:
        with self._tick_lock:
            self.tick_once()

    async def _tick_in_thread(self) -> None:
        """Run one tick off the event loop, so the server keeps answering.

        A thread cannot be cancelled. When the loop is stopped during a
        tick, wait for the tick to finish before giving up control:
        otherwise shutdown would close the database under it.
        """
        self._in_tick = True  # set before the first await, so drain() never misses a tick
        try:
            work = asyncio.ensure_future(asyncio.to_thread(self._tick_exclusive))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                await asyncio.wait([work])
                raise
        finally:
            self._in_tick = False

    async def _loop(self) -> None:
        """Background task: sleep + tick + repeat until cancelled."""
        log.debug(
            "ticker loop started (interval=%ds, auto_execute=%s)",
            self.tick_interval_seconds,
            self.auto_execute,
        )
        try:
            while not self._stopped.is_set():
                await self._sleeper(self.tick_interval_seconds)
                if self._stopped.is_set():
                    break
                if self._paused:
                    continue
                try:
                    await self._tick_in_thread()
                except Exception as exc:  # noqa: BLE001 — never let a tick kill the loop
                    log.exception("ticker tick_once failed")
                    with contextlib.suppress(Exception):
                        self._ticks.record(
                            started_at=datetime.now(UTC).isoformat(),
                            duration_ms=0,
                            actions=[],
                            outcome="error",
                            detail={"error": str(exc)},
                        )
        except asyncio.CancelledError:
            log.debug("ticker loop cancelled")
            raise


# ---------------------------------------------------------------------------
# Soul-cycle helpers (module-level so they're testable without a Ticker)
# ---------------------------------------------------------------------------


def _current_local_hour() -> int | None:
    """Return the current hour (0-23) in Europe/Stockholm, or None if the
    zoneinfo data is unavailable (best-effort — never fatal to the tick).

    Named ``_local`` not ``_cet`` because Europe/Stockholm observes
    summer time (CEST, UTC+2) — the hour returned is Stockholm local,
    which is CET only outside DST. Soul YAMLs should declare
    ``hours_local`` (not ``hours_cet``) to match; ``hours_cet`` is read
    as a fallback for backwards compatibility.
    """
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Stockholm")).hour
    except Exception:  # noqa: BLE001
        return None


def _current_cycle_slot(local_hour: int) -> str:
    """Return the current Stockholm date plus the already-resolved hour."""
    from zoneinfo import ZoneInfo

    local_date = datetime.now(ZoneInfo("Europe/Stockholm")).date()
    return f"{local_date.isoformat()}T{local_hour:02d}"


def _cycle_slot_token(cycle_slot: str) -> str:
    return f"[slot:{cycle_slot}]"


def _current_local_time() -> datetime | None:
    """Current Europe/Stockholm wall-clock time, or None without zoneinfo."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Stockholm"))
    except Exception:  # noqa: BLE001
        return None


def _uses_random_schedule(cadence: dict[str, Any]) -> bool:
    return "active_window_local" in cadence or "cycles_per_day" in cadence


def _int_range(value: Any, default: tuple[int, int]) -> tuple[int, int]:
    """Read ``n`` or ``[low, high]`` as an ordered, non-negative int range."""
    try:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            low, high = int(value[0]), int(value[1])
        elif value is not None:
            low = high = int(value)
        else:
            return default
    except (TypeError, ValueError):
        return default
    low, high = max(0, low), max(0, high)
    return (low, high) if low <= high else (high, low)


def _random_cycle_minutes(
    role: str,
    cadence: dict[str, Any],
    local_date: Any,
) -> list[int]:
    """Minutes after local midnight when ``role`` runs on ``local_date``.

    Times change every day but are fixed within a day: the generator is
    seeded with the role and the date, so every tick (and a restarted
    daemon) computes the same list. Cycles fall inside
    ``active_window_local`` (start hour inclusive, end hour exclusive) and
    are at least ``min_gap_minutes`` apart. On Saturday and Sunday
    ``weekend_cycles_per_day`` replaces ``cycles_per_day`` when set.
    """
    import hashlib
    import random

    start_h, end_h = _int_range(cadence.get("active_window_local"), (9, 18))
    start, end = min(start_h, 24) * 60, min(end_h, 24) * 60
    if end <= start:
        return []
    per_day = cadence.get("cycles_per_day")
    if local_date.weekday() >= 5 and "weekend_cycles_per_day" in cadence:
        per_day = cadence.get("weekend_cycles_per_day")
    low, high = _int_range(per_day, (2, 3))
    gap = _int_range(cadence.get("min_gap_minutes"), (90, 90))[0]
    seed = hashlib.sha256(f"{role}:{local_date.isoformat()}".encode()).digest()
    rng = random.Random(int.from_bytes(seed[:8], "big"))
    count = rng.randint(low, high)
    if count <= 0:
        return []
    # Fit as many cycles as the window allows with the gap kept.
    count = min(count, (end - start - 1) // gap + 1 if gap else count)
    slack = (end - start - 1) - (count - 1) * gap
    picks = sorted(rng.randint(0, slack) for _ in range(count))
    return [start + pick + i * gap for i, pick in enumerate(picks)]


def _due_random_slot(
    role: str,
    cadence: dict[str, Any],
    now: datetime | None,
) -> str | None:
    """Slot id of the latest cycle that is due now, else None.

    A slot is due once its minute has passed and the active window is
    still open, so nothing is filed at night. Only the latest due slot is
    returned: a daemon that was down does not file a burst of missed
    cycles when it comes back.
    """
    if now is None:
        return None
    minutes = _random_cycle_minutes(role, cadence, now.date())
    current = now.hour * 60 + now.minute
    end_h = _int_range(cadence.get("active_window_local"), (9, 18))[1]
    if current >= min(end_h, 24) * 60:
        return None
    due = [m for m in minutes if m <= current]
    if not due:
        return None
    minute = due[-1]
    return f"{now.date().isoformat()}T{minute // 60:02d}:{minute % 60:02d}"


def _soul_cycle_cadence(soul: Any) -> dict[str, Any] | None:
    """Read a soul's ``cycle_cadence`` block from its YAML. Returns None if
    the soul has no ``soul_yaml`` or no ``cycle_cadence`` key."""
    import yaml as _yaml

    path = getattr(soul, "soul_yaml", None)
    if not path:
        return None
    from pathlib import Path

    p = Path(path) if not isinstance(path, Path) else path
    if not p.is_file():
        return None
    data = _yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cadence = data.get("cycle_cadence")
    if not isinstance(cadence, dict):
        return None
    return cadence


def _resolved_cycle_cadence(
    engine: Any,
    role: str,
    cadence: dict[str, Any],
) -> dict[str, Any]:
    return resolve_cycle_controls(engine.settings, role, cadence)


def _cancel_pending_cycle_tasks(
    engine: Any,
    project_id: str,
    role: str,
) -> list[str]:
    actions: list[str] = []
    for task in engine.projects.list_tasks(project_id):
        if (
            _status_value(task.status) == TaskStatus.PENDING.value
            and task.assigned_agent == role
            and (task.title or "").startswith(_CYCLE_TASK_TITLE_PREFIX)
        ):
            engine.projects.update_task_status(
                task.id,
                TaskStatus.CANCELLED,
                result={"reason": "scheduler_disabled"},
            )
            actions.append(f"soul_cycle_cancelled:{role}:{task.id}")
    return actions


def _soul_integration_id(soul: Any) -> str | None:
    """Read a soul's top-level ``integration_id`` from its YAML.

    Tool names are ``{integration_id}.{action}`` (e.g. ``linkedin.feed``),
    not ``{role}.{action}`` — the integration_id is the link between a
    soul and the integration whose tools it calls in-loop.
    """
    import yaml as _yaml
    from pathlib import Path

    path = getattr(soul, "soul_yaml", None)
    if not path:
        return None
    p = Path(path) if not isinstance(path, Path) else path
    if not p.is_file():
        return None
    data = _yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return data.get("integration_id")


def _find_cycle_project(engine: Any, cadence: dict[str, Any]) -> Any:
    """Find the active project whose name contains
    ``cadence["project_name_substring"]`` (case-insensitive). Returns None
    if no such project or no substring declared."""
    substring = (cadence.get("project_name_substring") or "").strip()
    if not substring:
        return None
    needle = substring.lower()
    for project in engine.projects.list_active():
        if needle in (project.name or "").lower():
            return project
    return None


def _has_pending_cycle_task(
    engine: Any,
    project_id: str,
    role: str,
    *,
    cycle_slot: str | None = None,
) -> bool:
    """True if this role already has a task for the current cycle slot.

    Legacy callers without a slot retain the old pending-task behavior.
    """
    marker = _CYCLE_TASK_TITLE_PREFIX
    slot_token = _cycle_slot_token(cycle_slot) if cycle_slot else None
    for task in engine.projects.list_tasks(project_id):
        title = task.title or ""
        if task.assigned_agent != role or not title.startswith(marker):
            continue
        if _status_value(task.status) == TaskStatus.PENDING.value:
            return True
        if slot_token:
            if slot_token in title:
                return True
    return False


def _file_cycle_task(
    engine: Any, project: Any, role: str, cadence: dict[str, Any],
    integration_id: str | None = None,
    cycle_slot: str | None = None,
) -> str | None:
    """File one cycle task for ``role`` in ``project``. Returns the task id
    or None on failure (best-effort).

    ``integration_id`` is threaded into the cycle prompt so tool names are
    correct (``linkedin.feed``, not ``linkedin_growth.feed``). Defaults to
    ``role`` when not provided (backwards compat).
    """
    from kompany.state.models import Task

    title = f"{_CYCLE_TASK_TITLE_PREFIX} {role} daily growth cycle"
    if cycle_slot:
        title = f"{title} {_cycle_slot_token(cycle_slot)}"
    if integration_id and "integration_id" not in cadence:
        cadence = {**cadence, "integration_id": integration_id}
    prompt_body = _cycle_task_prompt(role, cadence)
    task = Task(
        project_id=project.id,
        title=title,
        assigned_agent=role,
    )
    try:
        engine.projects.create_task(task)
        # Stash the prompt body in the task result so the runner/harness
        # can pick it up as the cycle instruction. The runner builds its
        # own prompt from task.title + project.name; the soul agent reads
        # its YAML for the deep playbook, so this body is a fallback hint
        # rather than the primary prompt.
        engine.projects.update_task_status(
            task.id,
            TaskStatus.PENDING,
            result={"cycle_prompt": prompt_body, "cycle_controls": dict(cadence)},
        )
        engine.audit.record(
            "soul_cycle.filed",
            f"Filed recurring cycle task for {role}",
            detail={"task_id": task.id, "role": role, "project_id": project.id},
            agent_role=role,
            project_id=project.id,
        )
        return task.id
    except Exception:  # noqa: BLE001
        return None


def _cycle_task_prompt(role: str, cadence: dict[str, Any]) -> str:
    """Build the cycle instruction body for the task.

    ``role`` is the soul's role (e.g. ``linkedin_growth``). Tool names are
    ``{integration_id}.{action}`` (e.g. ``linkedin.feed``), NOT
    ``{role}.{action}`` — the integration_id is read from the soul YAML
    and threaded in via ``cadence["integration_id"]`` by the caller. Falls
    back to ``role`` as the integration_id for backwards compatibility.
    """
    integration_id = cadence.get("integration_id") or role
    max_comments = cadence.get("max_comments_per_cycle", DEFAULT_MAX_COMMENTS_PER_CYCLE)
    max_posts = cadence.get("max_original_posts_per_day", 2)
    anti_repeat = cadence.get("anti_repeat_days", 7)
    history_tool = str(cadence.get("engagement_history_tool", "")).strip()
    history_instruction = (
        f"2. Call {history_tool} and skip authors engaged in the last "
        f"{anti_repeat} days. Its recent_author_keys and "
        "replied_thread_fingerprints are the only completed-action "
        "anti-repeat source. Never read its private ledger as a workspace "
        "file, and never substitute engaged.jsonl, old journals, or candidate "
        "files for this tool result.\n"
        if history_tool
        else (
            "2. Skip authors already engaged within the configured "
            f"{anti_repeat}-day anti-repeat window.\n"
        )
    )
    scheduler_mode = str(cadence.get("scheduler_mode", "native")).strip().lower()
    dry_run_instruction = (
        "DRY-RUN ONLY: read tools may run, but do not propose or execute any "
        "external action. Produce candidate envelopes for verification.\n"
        if scheduler_mode == "dry_run"
        else ""
    )
    return (
        f"Run one {role} growth cycle now:\n"
        f"{dry_run_instruction}"
        f"1. Call {integration_id}.feed to discover on-theme posts (use a content-search query, not the home feed).\n"
        f"{history_instruction}"
        f"3. Choose at most one policy-compliant external action for this cycle: "
        f"call {integration_id}.engage to comment (up to {max_comments}) or like, "
        f"call {integration_id}.follow using a feed-provided profile URL, or call "
        f"{integration_id}.reply for one substantive reply. Never send a direct message.\n"
        f"4. Alternatively, if a clearly on-topic, non-pitch, zero-fabrication "
        f"original post is ready, call {integration_id}.post (max {max_posts}/day).\n"
        f"5. Call {integration_id}.notifications; classify substantive replies for one bounded response and record low-signal skips.\n"
        f"6. Call {integration_id}.metrics and record the snapshot in the journal.\n"
        f"7. If any tool returns NOT_LOGGED_IN, stop and surface a system alert — do not retry.\n"
        f"Every external action is policy-gated and audited. Never retry a refused or failed action.\n"
    )


__all__ = ["TICK_HISTORY_KEEP", "Ticker"]
