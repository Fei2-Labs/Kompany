"""Post-resolve effects for harness budget approvals (PR5 closure).

PR4 created ``project_envelope_topup`` / ``harness_budget_increase``
approval requests but approving them moved no money — the founder's
"yes" was decorative. This module makes the approval real, mirroring
the ``core/subscription_fee.py`` precedent: the logic lives here, and
``engine.approve_request`` / ``engine.reject_request`` keep only a thin
delegate.

Idempotency: the approval state machine already makes re-approving an
approved row a no-op transition, but the engine hook still re-fires on
replayed calls (remote command replay, double-tap CLI). An
``effect_applied`` stamp in the approval payload guards against
double-funding. The stamp is intentionally NOT written when funding
fails on insufficient treasury — re-approving later (after revenue
lands) retries the funding instead of refusing forever
(mission-integrity: "can't afford it" is never terminal).
"""

from __future__ import annotations

from typing import Any

from kompany.core.budget_gate import FUNDED_AT_REFUSAL
from kompany.core.bare_project import (
    ACTION_PROJECT_CREATE,
    approve_project_create,
    reject_project_create,
)
from kompany.channels.outbox import (
    ACTION_CHANNEL_POST,
    approve_channel_post,
    approve_outward_park,
    reject_channel_post,
    reject_outward_park,
)
from kompany.core.outward_lane import ACTION_OUTWARD_PARK
from kompany.core.csuite_review import (
    ACTION_CSUITE_REVIEW,
    approve_csuite_review,
    reject_csuite_review,
)
from kompany.core.founder_repayment import (
    ACTION_FOUNDER_REPAYMENT,
    approve_founder_repayment,
    reject_founder_repayment,
)
from kompany.core.harness_execution.executor import (
    ACTION_BUDGET_INCREASE,
    ACTION_ENVELOPE_TOPUP,
    _reconcile_terminal_delegated_task,
)
from kompany.core.ledger_reversal import (
    ACTION_LEDGER_REVERSAL,
    approve_ledger_reversal,
    reject_ledger_reversal,
)
from kompany.core.paid_expense import (
    ACTION_PAID_EXPENSE,
    approve_paid_expense,
    reject_paid_expense,
)
from kompany.core.self_update.effects import (
    ACTION_SELF_UPDATE,
    approve_self_update,
    reject_self_update,
)
from kompany.core.tool_actions import (
    ACTION_TOOL_EXECUTE,
    execute_approved_tool_action,
    reject_tool_action,
)
from kompany.state.models import ApprovalRequest, ApprovalStatus, TaskStatus

# Action types whose approve/reject triggers an engine-side effect here.
HARNESS_EFFECT_ACTIONS: frozenset[str] = frozenset(
    {
        ACTION_ENVELOPE_TOPUP,
        ACTION_BUDGET_INCREASE,
        ACTION_SELF_UPDATE,
        ACTION_CHANNEL_POST,
        ACTION_OUTWARD_PARK,
        ACTION_TOOL_EXECUTE,
        ACTION_CSUITE_REVIEW,
        ACTION_PROJECT_CREATE,
        ACTION_PAID_EXPENSE,
        ACTION_LEDGER_REVERSAL,
        ACTION_FOUNDER_REPAYMENT,
    }
)


# Effects that move money or raise a spending cap.
MONEY_EFFECT_ACTIONS: frozenset[str] = frozenset({
    ACTION_ENVELOPE_TOPUP,
    ACTION_BUDGET_INCREASE,
    ACTION_PAID_EXPENSE,
    ACTION_LEDGER_REVERSAL,
    ACTION_FOUNDER_REPAYMENT,
})


# Cards whose approval writes ledger rows.
_BOOKINGS = {
    ACTION_PAID_EXPENSE: approve_paid_expense,
    ACTION_LEDGER_REVERSAL: approve_ledger_reversal,
    ACTION_FOUNDER_REPAYMENT: approve_founder_repayment,
}


def nothing_booked(result: dict[str, Any] | None) -> str | None:
    """For every entrance: why an approval booked nothing, else ``None``.

    ``result`` is what ``engine.approve_request`` returned."""
    effect = (result or {}).get("effect")
    return effect.get("nothing_booked") if isinstance(effect, dict) else None


def _why_not_booked(request: ApprovalRequest, result: dict[str, Any]) -> str | None:
    status = result.get("status")
    if status == "refused":
        return f"{result.get('detail')}. Correct that and approve the card again, or reject it."
    if status == "exceeds_debt":
        return (
            f"the repayment of {result['amount']:.2f} is more than the "
            f"{result['owed_to_founder']:.2f} still owed to the founder. "
            "Reject the card and file the right amount."
        )
    if status == "already_booked":
        what = "receipt" if request.action_type == ACTION_PAID_EXPENSE else "repayment"
        return f"this {what} is already on the ledger as row {result['ledger_id']}. Reject the card."
    if status == "invalid_payload":
        return "the card is incomplete or its project is gone. Reject it and file it again."
    return None


def _back_to_inbox(engine: Any, request: ApprovalRequest, why: str) -> str:
    """Nothing was written, so the approval is not used up: the card waits
    again, with the reason in its thread. Nothing retries it by itself."""
    message = f"Nothing was booked: {why} The card is back in the inbox."
    engine.db.execute(
        "UPDATE approval_requests SET status = 'pending', resolved_by = NULL, "
        "resolved_at = NULL, resolution_reason = NULL, "
        "snoozed_until = NULL, snoozed_by = NULL, "
        "payload = json_remove(payload, '$.approval_identity') "
        "WHERE id = ? AND status = 'approved'",
        (request.id,),
    )
    _comment(engine, request.id, message)
    engine.audit.record(
        "approval_effect.nothing_booked",
        "Approved card booked nothing and waits again",
        detail={"approval_id": request.id, "action_type": request.action_type, "reason": why},
        project_id=request.project_id,
    )
    # The caller reports this object.
    request.status = ApprovalStatus.PENDING
    request.resolved_by = None
    request.resolved_at = None
    request.snoozed_until = None
    request.snoozed_by = None
    request.payload = {k: v for k, v in (request.payload or {}).items() if k != "approval_identity"}
    return message


def apply_post_approve_effect(
    engine: Any, request: ApprovalRequest
) -> dict[str, Any]:
    """Execute the approved request's real-world effect. Returns a summary."""
    if request.action_type in MONEY_EFFECT_ACTIONS:
        # Money and the stamp that says it moved are one transaction, so a
        # crash between them leaves neither and the retry pays once. The
        # stamp is checked again inside, on the card as it is now.
        with engine.db.write_transaction():
            current = engine.approvals.get(request.id) or request
            if (current.payload or {}).get("effect_applied"):
                return {"status": "already_applied"}
            if current.action_type == ACTION_ENVELOPE_TOPUP:
                return _approve_envelope_topup(engine, current)
            if current.action_type == ACTION_BUDGET_INCREASE:
                return _approve_budget_increase(engine, current)
            result = _BOOKINGS[current.action_type](engine, current)
            why = _why_not_booked(current, result)
            if why:
                result["nothing_booked"] = _back_to_inbox(engine, request, why)
        if why:
            from kompany.state.approvals_parts._shared import _publish_inbox_updated

            _publish_inbox_updated("reopened", request.id)
        return result
    payload = request.payload or {}
    if payload.get("effect_applied"):
        return {"status": "already_applied"}
    if request.action_type == ACTION_ENVELOPE_TOPUP:
        return _approve_envelope_topup(engine, request)
    if request.action_type == ACTION_BUDGET_INCREASE:
        return _approve_budget_increase(engine, request)
    if request.action_type == ACTION_SELF_UPDATE:
        return approve_self_update(engine, request)
    if request.action_type == ACTION_CHANNEL_POST:
        # Tier 1 (06-12-channels D3): mark approved + manual-post comment.
        # NEVER posts anywhere — constitution publishing gate.
        return approve_channel_post(engine, request)
    if request.action_type == ACTION_OUTWARD_PARK:
        # ADR-0008: a gated / HOLD'd outward action the founder cleared —
        # re-queue it so the outward lane re-drains and executes it.
        return approve_outward_park(engine, request)
    if request.action_type == ACTION_TOOL_EXECUTE:
        # Proposed tool action (#4/#5): the founder's yes executes the
        # real external action via the Integration, with audit + stamp.
        return execute_approved_tool_action(engine, request)
    if request.action_type == ACTION_CSUITE_REVIEW:
        # ADR-0007: founder overrides the C-suite HOLD; the outward
        # deliverable is cleared to ship (the send/post/launch gate opens).
        return approve_csuite_review(engine, request)
    if request.action_type == ACTION_PROJECT_CREATE:
        # Issue #142: the founder's yes creates the ledger-only project.
        return approve_project_create(engine, request)
    return {"status": "no_effect"}


def apply_post_reject_effect(
    engine: Any, request: ApprovalRequest
) -> dict[str, Any]:
    """Refused: audit it and keep the task paused with a real next step.

    A refused budget increase blocks its task. Left ``pending``, the ticker
    would start it again on the next pass and spend up to the cap once more.
    """
    if request.action_type == ACTION_SELF_UPDATE:
        return reject_self_update(engine, request)
    if request.action_type == ACTION_CHANNEL_POST:
        return reject_channel_post(engine, request)
    if request.action_type == ACTION_OUTWARD_PARK:
        return reject_outward_park(engine, request)
    if request.action_type == ACTION_TOOL_EXECUTE:
        return reject_tool_action(engine, request)
    if request.action_type == ACTION_CSUITE_REVIEW:
        # ADR-0007: founder upholds the HOLD; the deliverable does not ship.
        return reject_csuite_review(engine, request)
    if request.action_type == ACTION_PROJECT_CREATE:
        return reject_project_create(engine, request)
    if request.action_type == ACTION_PAID_EXPENSE:
        return reject_paid_expense(engine, request)
    if request.action_type == ACTION_LEDGER_REVERSAL:
        return reject_ledger_reversal(engine, request)
    if request.action_type == ACTION_FOUNDER_REPAYMENT:
        return reject_founder_repayment(engine, request)
    payload = request.payload or {}
    task_id = payload.get("task_id")
    if request.action_type == ACTION_ENVELOPE_TOPUP:
        founder_action = (
            "Envelope top-up declined — this project's tasks stay parked. "
            "Re-scope the project to fit the remaining envelope, fund it "
            "later (a new top-up request will appear on the next run), or "
            "abandon the project."
        )
    else:
        founder_action = (
            "Budget increase declined — the task stays paused. Re-scope "
            "it to fit its current cap, retry it as it is, or abandon the "
            "project."
        )
    if task_id:
        _patch_task_founder_action(engine, str(task_id), founder_action)
    if request.action_type == ACTION_ENVELOPE_TOPUP:
        project = engine.projects.get(str(request.project_id))
        if project is not None:
            engine.approvals.update_payload(
                request.id, {FUNDED_AT_REFUSAL: project.funded_amount}
            )
    elif task_id:
        _block_refused_task(engine, str(task_id), founder_action)
    engine.audit.record(
        "approval_effect.declined",
        f"Declined {request.action_type} — task stays paused",
        detail={
            "approval_id": request.id,
            "action_type": request.action_type,
            "task_id": task_id,
        },
        project_id=request.project_id,
    )
    return {"status": "declined", "founder_action": founder_action}


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _approve_envelope_topup(
    engine: Any, request: ApprovalRequest
) -> dict[str, Any]:
    payload = request.payload or {}
    project_id = payload.get("project_id")
    amount = float(
        payload.get("approved_top_up_usd")
        or payload.get("suggested_top_up_usd")
        or 0.0
    )
    if not project_id or amount <= 0:
        return {"status": "invalid_payload"}
    try:
        budget = engine.fund_project(str(project_id), amount)
    except ValueError as exc:
        # Insufficient unallocated treasury. Mission integrity: explain
        # the shortfall and the funding path — never silently fail, never
        # refuse terminally (no stamp → a later re-approve retries).
        _comment(
            engine,
            request.id,
            f"Could not fund the envelope yet: {exc}. The approval stands "
            "— approve again once treasury frees up, or spin up a revenue "
            "path whose target covers the shortfall so the envelope can "
            "be funded from real income.",
        )
        engine.audit.record(
            "approval_effect.funding_short",
            "Approved top-up could not be funded: insufficient treasury",
            detail={
                "approval_id": request.id,
                "project_id": project_id,
                "amount_usd": amount,
                "error": str(exc),
            },
            project_id=request.project_id,
        )
        return {"status": "insufficient_treasury", "detail": str(exc)}
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "funded_usd": amount}
    )
    _comment(
        engine,
        request.id,
        f"Funded {amount:.2f} into the project envelope "
        f"(remaining: {float(budget.get('remaining') or 0.0):.2f}). Parked "
        "tasks run on the project's next execution.",
    )
    engine.audit.record(
        "approval_effect.project_funded",
        f"Approved top-up funded the project envelope (+{amount:.2f})",
        detail={
            "approval_id": request.id,
            "project_id": project_id,
            "amount_usd": amount,
        },
        project_id=request.project_id,
    )
    task_id = payload.get("task_id")
    if task_id:
        _patch_task_founder_action(
            engine,
            str(task_id),
            "Envelope topped up — re-run the project to resume its "
            "parked tasks.",
        )
    return {
        "status": "funded",
        "amount_usd": amount,
        "remaining": budget.get("remaining"),
    }


def _approve_budget_increase(
    engine: Any, request: ApprovalRequest
) -> dict[str, Any]:
    payload = request.payload or {}
    task_id = payload.get("task_id")
    increase = float(
        payload.get("approved_increase_usd")
        or payload.get("proposed_increase_usd")
        or 0.0
    )
    task = engine.projects.get_task(str(task_id)) if task_id else None
    if task is None or increase <= 0:
        return {"status": "invalid_payload"}
    # Raise from the cap the run actually hit. A task with no stored cap
    # ran on the default (or the cap recorded in the payload); adding the
    # increase to 0 would leave the cap unchanged and re-trip at once.
    from kompany.core.harness_execution.selection import execution_caps

    current_cap, _ = execution_caps(task.budget_cap_usd, task.max_turns)
    current_cap = max(current_cap, float(payload.get("cap_usd") or 0.0))
    new_cap = current_cap + increase
    engine.projects.set_task_budget_cap(task.id, new_cap)
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "new_budget_cap_usd": new_cap}
    )
    _patch_task_founder_action(
        engine,
        task.id,
        "Budget increase approved — re-run the project; the session "
        "continues from where it stopped.",
    )
    engine.audit.record(
        "approval_effect.budget_cap_raised",
        f"Raised task budget cap to ${new_cap:.2f} (+${increase:.2f})",
        detail={
            "approval_id": request.id,
            "task_id": task.id,
            "increase_usd": increase,
            "new_budget_cap_usd": new_cap,
        },
        project_id=request.project_id,
    )
    return {"status": "cap_raised", "new_budget_cap_usd": new_cap}


def _patch_task_founder_action(engine: Any, task_id: str, text: str) -> None:
    """Update only ``founder_action`` in the task result, keep the rest."""
    task = engine.projects.get_task(task_id)
    if task is None:
        return
    merged = {**(task.result or {}), "founder_action": text}
    engine.projects.update_task_status(task_id, task.status, result=merged)


def _block_refused_task(engine: Any, task_id: str, reason: str) -> None:
    task = engine.projects.get_task(task_id)
    if task is None or task.status != TaskStatus.PENDING:
        return
    engine.projects.update_task_status_raw(
        task_id, TaskStatus.BLOCKED.value, reason=f"budget_declined: {reason}"
    )
    # A parent task waits for its delegated task to end.
    project = engine.projects.get(task.project_id)
    if project is not None:
        _reconcile_terminal_delegated_task(engine, task, project)


def _comment(engine: Any, approval_id: str, body: str) -> None:
    """Best-effort system comment on the approval thread."""
    try:
        engine.approvals.add_comment(
            approval_id, body=body, by_type="system", by_id=None
        )
    except Exception:  # noqa: BLE001 — the effect outcome is already audited
        pass


__all__ = [
    "HARNESS_EFFECT_ACTIONS",
    "apply_post_approve_effect",
    "apply_post_reject_effect",
    "nothing_booked",
]
