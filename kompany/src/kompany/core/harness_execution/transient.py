"""Transient provider failures: wait and retry, outside the work-retry budget.

A model provider that answers 503 for an hour is an outage, not a task
problem. Retrying three times inside five minutes cannot ride it out, and
parking the task in Needs You asks the founder to decide something nobody
needs to decide. This module classifies the error text in code (never a
model call), schedules the next attempt with increasing waits, and decides
what happens when the outage outlasts the waits:

* a recurring soul-cycle slot is ``cancelled`` with a ``skipped`` reason —
  the next slot replaces it, so there is nothing to decide;
* a one-off task is ``blocked`` with a plain reason naming the outage and
  how long it lasted.

Deterministic errors (401, missing tool, policy denial) never match and keep
the ordinary work-retry path.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from kompany.state.models import Task, TaskStatus

# Waits between attempts after a transient failure. Once every wait is spent
# the outage has outlasted the window (about 81 minutes in total).
TRANSIENT_BACKOFF_MINUTES: tuple[int, ...] = (1, 5, 15, 60)

SOUL_CYCLE_PREFIX = "Soul cycle:"
SKIPPED_PREFIX = "skipped: "

# Deterministic failures first: a message naming both (for example a 401
# wrapped in a gateway error) must not be retried as transient.
_DETERMINISTIC = re.compile(
    r"\b(401|403|404|422)\b|unauthori[sz]ed|forbidden|invalid[ _-]?api[ _-]?key"
    r"|authentication|permission[ _-]denied|not[ _-]found|no such (tool|file)"
    r"|unknown tool|policy",
    re.IGNORECASE,
)
_TRANSIENT = re.compile(
    r"\b(429|500|502|503|504|529)\b|rate[ _-]?limit|too many requests|overloaded"
    r"|service (temporarily )?unavailable|bad gateway|gateway time-?out"
    r"|internal server error|InternalServerError|APIConnectionError|APITimeoutError"
    r"|RateLimitError|connection (reset|refused|aborted|error)|ECONNRESET|ETIMEDOUT"
    r"|timed out|read timeout|temporarily unavailable",
    re.IGNORECASE,
)


def is_transient_error(error: str | None) -> bool:
    """True when ``error`` reads as a provider or network outage."""
    text = error or ""
    if not text or _DETERMINISTIC.search(text):
        return False
    return bool(_TRANSIENT.search(text))


def error_class(error: str | None) -> str:
    """Short label for audit rows: the HTTP code, or a named class."""
    text = error or ""
    code = re.search(r"\b(429|500|502|503|504|529)\b", text)
    if code:
        return f"http_{code.group(1)}"
    for name in ("RateLimitError", "APIConnectionError", "APITimeoutError"):
        if name in text:
            return name
    return "transient"


def utc_now() -> datetime:
    """The clock every ``not_before`` check reads; tests replace it."""
    return datetime.now(UTC)


def runnable_pending(engine: Any, project_id: str, tasks: list[Task]) -> list[Task]:
    """Pending tasks the ticker may start now (``not_before`` has passed)."""
    pending = [
        t for t in tasks
        if getattr(t.status, "value", t.status) == TaskStatus.PENDING.value
    ]
    if not pending:
        return []
    waiting = engine.projects.deferred_task_ids(project_id, utc_now().isoformat())
    return [t for t in pending if t.id not in waiting]


def is_cycle_task(task: Task) -> bool:
    return (task.title or "").startswith(SOUL_CYCLE_PREFIX)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        value = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _duration_words(delta: timedelta) -> str:
    minutes = max(1, int(delta.total_seconds() // 60))
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes / 60:.1f} h"


def handle_transient_failure(
    engine: Any,
    task: Task,
    error: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> str:
    """Requeue with a wait, or end the task once the waits are spent.

    Returns ``"requeued"``, ``"skipped"`` or ``"blocked"``. The work-retry
    counter (``retry_count``) is never touched here.
    """
    current = (now or utc_now)()
    state = engine.projects.transient_state(task.id)
    attempts = int(state.get("transient_attempts") or 0)
    first = _parse(state.get("transient_first_at")) or current
    cls = error_class(error)
    project = engine.projects.get(task.project_id)
    directive_id = getattr(project, "triggers_directive_id", None)

    if attempts < len(TRANSIENT_BACKOFF_MINUTES):
        wait = TRANSIENT_BACKOFF_MINUTES[attempts]
        not_before = current + timedelta(minutes=wait)
        engine.projects.defer_task(
            task.id,
            not_before=not_before.isoformat(),
            first_at=first.isoformat(),
            reason=(
                f"provider unavailable ({cls}); waiting {wait} min before "
                f"attempt {attempts + 2}"
            ),
        )
        engine.audit.record(
            "task.transient_retry",
            f"Provider unavailable ({cls}); retry in {wait} min",
            detail={
                "task_id": task.id,
                "error_class": cls,
                "error": (error or "")[:300],
                "attempt": attempts + 1,
                "wait_minutes": wait,
                "not_before": not_before.isoformat(),
            },
            agent_role=task.assigned_agent,
            directive_id=directive_id,
            project_id=task.project_id,
        )
        return "requeued"

    outage = _duration_words(current - first)
    if is_cycle_task(task):
        reason = (
            f"{SKIPPED_PREFIX}model provider was unavailable for {outage} "
            f"({cls}); the next cycle slot runs as scheduled"
        )
        engine.projects.update_task_status_raw(
            task.id, TaskStatus.CANCELLED.value,
            result={"outcome": "skipped", "error": (error or "")[:300], "reason": reason},
            reason=reason,
        )
        outcome, event = "skipped", "task.transient_skipped"
    else:
        reason = (
            f"provider_outage: the model provider was unavailable for {outage} "
            f"({cls}). The team tried {attempts + 1} times. Retry the task "
            "once the provider is back, or switch the model provider in Settings."
        )
        engine.projects.update_task_status_raw(
            task.id, TaskStatus.BLOCKED.value, reason=reason
        )
        outcome, event = "blocked", "task.transient_exhausted"
    engine.audit.record(
        event,
        reason,
        detail={
            "task_id": task.id,
            "error_class": cls,
            "attempts": attempts + 1,
            "outage_minutes": int((current - first).total_seconds() // 60),
        },
        agent_role=task.assigned_agent,
        directive_id=directive_id,
        project_id=task.project_id,
    )
    _record_provider_outage(engine, task, cls, outage)
    return outcome


def provider_recovered(engine: Any, task: Task) -> None:
    """A run got through: forget this task's outage and close the alarm."""
    try:
        engine.projects.clear_transient(task.id)
        health = getattr(engine, "health_events", None)
        if health is None:
            return
        for event in health.list(status="open", kind="provider_outage", limit=10):
            health.resolve(event["id"], "continue", resolved_by="system")
    except Exception:  # noqa: BLE001 — bookkeeping must not undo a finished task
        return


def _record_provider_outage(engine: Any, task: Task, cls: str, outage: str) -> None:
    """One open health event for the outage, not one per task."""
    health = getattr(engine, "health_events", None)
    if health is None:
        return
    try:
        if health.list(status="open", kind="provider_outage", limit=1):
            return
        health.record(
            "provider_outage",
            task_id=task.id,
            project_id=task.project_id,
            detail={"error_class": cls, "outage": outage},
        )
    except Exception:  # noqa: BLE001 — health is advisory; never fail the task path
        return


__all__ = [
    "SKIPPED_PREFIX",
    "TRANSIENT_BACKOFF_MINUTES",
    "error_class",
    "handle_transient_failure",
    "is_cycle_task",
    "is_transient_error",
    "provider_recovered",
    "runnable_pending",
    "utc_now",
]
