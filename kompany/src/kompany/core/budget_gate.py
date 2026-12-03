"""Which projects the scheduler must skip because a budget approval is open.

A ``project_envelope_topup`` / ``harness_budget_increase`` approval parks
its project so the ticker does not grind against a closed gate. A task
budget approval only means something while its task is still waiting for
it (``pending``). Once the task has finished another way, the approval is
stale: left open it would block every later task of the project forever
(on 2026-11-14 one stale ``harness_budget_increase`` stopped the LinkedIn
project's daily cycles for weeks). Stale approvals are cancelled here.
"""

from __future__ import annotations

import logging
from typing import Any

from kompany.state.models import TaskStatus

log = logging.getLogger(__name__)

ACTION_ENVELOPE_TOPUP = "project_envelope_topup"
ACTION_BUDGET_INCREASE = "harness_budget_increase"

_STALE_REASON = "task is no longer waiting for this budget (status: {status})"


def _status_value(status: Any) -> str:
    return str(getattr(status, "value", status))


def projects_awaiting_budget_approval(engine: Any) -> set[str]:
    """Project ids with an open, still-relevant budget approval.

    A ``harness_budget_increase`` whose task is gone or no longer
    ``pending`` is cancelled and does not block its project.
    """
    blocked: set[str] = set()
    for req in engine.approvals.list_pending():
        if not req.project_id:
            continue
        if req.action_type == ACTION_ENVELOPE_TOPUP:
            blocked.add(req.project_id)
            continue
        if req.action_type != ACTION_BUDGET_INCREASE:
            continue
        task_id = (req.payload or {}).get("task_id")
        task = engine.projects.get_task(str(task_id)) if task_id else None
        status = _status_value(task.status) if task is not None else "missing"
        if status == TaskStatus.PENDING.value:
            blocked.add(req.project_id)
            continue
        try:
            engine.approvals.cancel(
                req.id,
                reason=_STALE_REASON.format(status=status),
                by_type="system",
                by_id="budget_gate",
            )
        except Exception:  # noqa: BLE001 — a stale row must never stop the tick
            log.exception("could not cancel stale budget approval %s", req.id)
    return blocked


__all__ = [
    "ACTION_BUDGET_INCREASE",
    "ACTION_ENVELOPE_TOPUP",
    "projects_awaiting_budget_approval",
]
