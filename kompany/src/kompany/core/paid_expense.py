"""Book expenses that are already paid (issue #183).

``record_project_expense`` guards money that is still ours to spend, so it
stops at the project envelope. Money that is already gone has to reach the
ledger anyway, even when that takes the envelope or the balance below zero.

``request_paid_expense`` only files a card. The rows are written when the
founder approves it, and ``require_founder`` keeps agents (MCP) and automatic
approval away from that step.

Paid privately by the founder: the expense is booked together with a
``founder_advance`` row of the same size. Company cash does not move, and the
sum of those rows is what the company owes the founder. The row is not income,
so it never counts as revenue or towards a target.

shortcut: paying the founder back is not booked here, so the debt only grows;
add a repayment entry when the first advance is settled.
"""

from __future__ import annotations

import math
from typing import Any

from kompany.state.models import ApprovalRequest

ACTION_PAID_EXPENSE = "paid_expense"
FOUNDER = "master"


def require_founder(request: ApprovalRequest | None, approved_by: str | None) -> None:
    """Raise unless a paid-expense card is approved by the founder."""
    if (
        request is not None
        and request.action_type == ACTION_PAID_EXPENSE
        and approved_by != FOUNDER
    ):
        raise ValueError(
            "Only the founder can approve a paid expense "
            "(board, or `kompany approve <id>`)."
        )


def _key(receipt: str) -> str:
    return f"paid:{receipt}"


def request_paid_expense(
    engine: Any,
    project_id: str,
    amount: float,
    description: str,
    receipt: str,
    paid_by_founder: bool = False,
    occurred_at: str | None = None,
) -> dict[str, Any]:
    """File a founder approval to book an expense that is already paid."""
    from kompany.core.engine_parts.company import ledger_stamp

    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("expense amount must be > 0")
    description = (description or "").strip()
    if not description:
        raise ValueError("description is required")
    receipt = (receipt or "").strip()
    if not receipt:
        raise ValueError("receipt (receipt or invoice id) is required")
    budget = engine.project_budget(project_id)
    ledger_stamp(occurred_at)  # refuse a bad date now, not on approval
    if engine.ledger.find_by_external_id(project_id, _key(receipt)):
        raise ValueError(f"receipt {receipt!r} is already booked on project {project_id}")
    for card in engine.approvals.list_pending():
        payload = card.payload or {}
        if (
            card.action_type == ACTION_PAID_EXPENSE
            and payload.get("project_id") == project_id
            and payload.get("receipt") == receipt
        ):
            raise ValueError(f"approval {card.id} already asks to book receipt {receipt!r}")

    payload = {
        "project_id": project_id,
        "amount": float(amount),
        "description": description,
        "receipt": receipt,
        "paid_by_founder": bool(paid_by_founder),
        "occurred_at": occurred_at,
    }
    # Envelope and balance after approval, so the founder sees any overdraw.
    remaining = budget["remaining"] - amount
    balance = engine.ledger.get_balance() - (0.0 if paid_by_founder else amount)
    who = (
        "paid privately by the founder, the company will owe it back"
        if paid_by_founder
        else "already paid by the company"
    )
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=ACTION_PAID_EXPENSE,
            summary=(
                f"Book €{amount:.2f} on {budget['name']!r}: {description} ({who}). "
                f"After: envelope €{remaining:.2f}, balance €{balance:.2f}"
            ),
            payload=payload,
            project_id=project_id,
            requested_by="cli",
        )
    )
    engine.audit.record(
        "ledger.paid_expense_requested",
        f"Requested booking of a paid expense of €{amount:.2f}",
        detail={"approval_id": request.id, **payload},
        project_id=project_id,
    )
    return {
        "status": "pending_approval",
        "approval_id": request.id,
        "envelope_after": remaining,
        "balance_after": balance,
        **payload,
    }


def approve_paid_expense(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    """Write the approved rows. At most once per project and receipt."""
    from kompany.core.engine_parts.company import ledger_stamp

    payload = request.payload or {}
    project_id = str(payload.get("project_id") or "")
    receipt = str(payload.get("receipt") or "")
    amount = float(payload.get("amount") or 0.0)
    if not math.isfinite(amount) or amount <= 0 or not receipt \
            or engine.projects.get(project_id) is None:
        return {"status": "invalid_payload"}
    by_founder = bool(payload.get("paid_by_founder"))
    entry, created = engine.ledger.book_paid_expense(
        project_id=project_id,
        external_id=_key(receipt),
        amount=amount,
        description=str(payload.get("description") or ""),
        approved_by=FOUNDER,
        owed_to_founder=by_founder,
        timestamp=ledger_stamp(payload.get("occurred_at")),
    )
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "ledger_id": entry["id"]}
    )
    if created:
        engine.audit.record(
            "ledger.founder_advance" if by_founder else "ledger.paid_expense",
            f"Booked an already paid expense of €{amount:.2f}"
            + (" that the company owes the founder" if by_founder else ""),
            detail={
                "approval_id": request.id,
                "project_id": project_id,
                "amount": amount,
                "receipt": receipt,
                "paid_by_founder": by_founder,
                "ledger_id": entry["id"],
            },
            project_id=project_id,
        )
    return {
        "status": "booked" if created else "already_booked",
        "ledger_id": entry["id"],
        "balance": engine.ledger.get_balance(),
        "owed_to_founder": engine.ledger.owed_to_founder(),
        "budget": engine.project_budget(project_id),
    }


def reject_paid_expense(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    payload = request.payload or {}
    engine.audit.record(
        "ledger.paid_expense_rejected",
        "Founder declined to book a paid expense",
        detail={"approval_id": request.id, "receipt": payload.get("receipt")},
        project_id=request.project_id,
    )
    return {"status": "declined"}


__all__ = [
    "ACTION_PAID_EXPENSE",
    "approve_paid_expense",
    "reject_paid_expense",
    "request_paid_expense",
    "require_founder",
]
