"""Close blocked soul-cycle slots that a later slot has replaced.

A recurring slot that failed on a provider outage has nothing left to decide
once a later slot of the same cycle has completed. Slots that failed for any
other reason stay blocked, and so does a slot no later run has replaced: its
failure may still be live.
"""

from __future__ import annotations

import re
from typing import Any

from kompany.core.harness_execution.transient import (
    SOUL_CYCLE_PREFIX,
    is_cycle_task,
    is_transient_error,
)
from kompany.state.models import Task, TaskStatus

_SLOT = re.compile(r"\[slot:(\d{4}-\d{2}-\d{2}T\d{2}(?::\d{2})?)\]")


def _slot(task: Task) -> str:
    """The slot as sortable text; empty for a title without one."""
    match = _SLOT.search(task.title or "")
    return match.group(1) if match else ""


def close_superseded_slots(engine: Any) -> list[str]:
    """Cancel every replaced slot, one audit row each. Returns the task ids."""
    closed: list[str] = []
    for task in engine.projects.list_blocked_with_title_prefix(SOUL_CYCLE_PREFIX):
        reason = task.block_reason or ""
        if not (
            _slot(task)
            and reason.startswith("retry_exhausted")
            and is_transient_error(reason)
        ):
            continue
        later = [
            t for t in engine.projects.list_tasks(task.project_id)
            if t.status == TaskStatus.COMPLETED
            and is_cycle_task(t)
            and t.assigned_agent == task.assigned_agent
            and _slot(t) > _slot(task)
        ]
        if not later:
            continue
        replacement = max(later, key=_slot)
        why = f"superseded by {replacement.id}"
        engine.projects.update_task_status_raw(
            task.id,
            TaskStatus.CANCELLED.value,
            result={**(task.result or {}), "outcome": "superseded", "reason": why},
            reason=why,
        )
        engine.audit.record(
            "task.superseded",
            f"Closed a missed cycle slot: {why}",
            detail={
                "task_id": task.id,
                "superseded_by": replacement.id,
                "previous_reason": reason[:300],
            },
            agent_role=task.assigned_agent,
            project_id=task.project_id,
        )
        closed.append(task.id)
    return closed


__all__ = ["close_superseded_slots"]
