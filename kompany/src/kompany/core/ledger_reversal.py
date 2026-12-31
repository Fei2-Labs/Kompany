"""Reverse a ledger row, in full or in parts (issue #210).

A row booked by mistake, or an estimate that a real receipt replaces, is
never changed or deleted. A reversal is a new row of the opposite sign, the
same category and project, that points at the original with
``reverses_id``.

Rules:

- Several reversals may cancel one row step by step. Together they never
  exceed the original amount; cards still waiting for approval count too
  when a new one is filed.
- One approval card lands at most once (its ``external_id`` is
  ``reversal:<approval id>``, backed by a unique index).
- The receipts named in ``replaced_by`` must already be on the ledger, on
  any project. Book them with ``paid-expense`` first. Both checks run again
  at approval, inside the write transaction of
  ``apply_post_approve_effect``.
- Only the founder approves, as with ``paid_expense``
  (``core/approval_identity.py``).
- A reversal is never reversed itself.
"""

from __future__ import annotations

import math
from typing import Any

from kompany.core.paid_expense import find_booked_receipt, normalize_receipt, waiting_cards
from kompany.state.models import ApprovalRequest

ACTION_LEDGER_REVERSAL = "ledger_reversal"
# Not ``master``: on the ledger that marks founder capital, and revenue sums
# skip it, so a reversed sale would still count as revenue.
APPROVED_BY = "founder"


def _key(approval_id: str) -> str:
    return f"reversal:{approval_id}"


def _clean_receipts(replaced_by: list[str] | None) -> list[str]:
    seen: list[str] = []
    for raw in replaced_by or []:
        receipt = normalize_receipt(str(raw))
        if receipt and receipt not in seen:
            seen.append(receipt)
    return seen


def _missing_receipts(engine: Any, receipts: list[str], ledger_id: int) -> list[str]:
    """Receipts without a row of their own; the reversed row does not count
    as its own replacement."""
    missing = []
    for receipt in receipts:
        row = find_booked_receipt(engine, receipt)
        if row is None or row["id"] == ledger_id:
            missing.append(receipt)
    return missing


def _pending_total(engine: Any, ledger_id: int) -> float:
    total = 0.0
    for card in waiting_cards(engine, ACTION_LEDGER_REVERSAL):
        payload = card.payload or {}
        if int(payload.get("ledger_id") or 0) == int(ledger_id):
            total += abs(float(payload.get("amount") or 0.0))
    return total


def request_ledger_reversal(
    engine: Any,
    ledger_id: int,
    amount: float | None,
    reason: str,
    replaced_by: list[str],
) -> dict[str, Any]:
    """File a founder approval to reverse ``amount`` of row ``ledger_id``.

    ``amount=None`` reverses what is left of the row after earlier
    reversals and cards still waiting. The checks and the card are one
    transaction, so two requests cannot both pass.
    """
    with engine.db.write_transaction():
        return _file_card(engine, ledger_id, amount, reason, replaced_by)


def _file_card(
    engine: Any,
    ledger_id: int,
    amount: float | None,
    reason: str,
    replaced_by: list[str],
) -> dict[str, Any]:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a reason is required")
    original = engine.ledger.get_row(int(ledger_id))
    if original is None:
        raise ValueError(f"ledger row {ledger_id} does not exist")
    if original.get("reverses_id") is not None:
        raise ValueError(f"ledger row {ledger_id} is itself a reversal")
    base = abs(float(original["amount"] or 0.0))
    done = engine.ledger.reversed_total(int(ledger_id))
    waiting = _pending_total(engine, int(ledger_id))
    left = base - done - waiting
    if amount is None:
        amount = left
    if not math.isfinite(float(amount)) or float(amount) <= 0:
        if left <= 1e-9:
            raise ValueError(
                f"ledger row {ledger_id} has nothing left to reverse "
                f"(reversed {done:.2f}, waiting {waiting:.2f})"
            )
        raise ValueError("reversal amount must be > 0")
    amount = float(amount)
    if amount > left + 1e-9:
        raise ValueError(
            f"ledger row {ledger_id} has {max(left, 0.0):.2f} left to reverse "
            f"(reversed {done:.2f}, waiting {waiting:.2f}), asked for {amount:.2f}"
        )
    receipts = _clean_receipts(replaced_by)
    missing = _missing_receipts(engine, receipts, int(ledger_id))
    if missing:
        raise ValueError(
            "book these receipts first (paid-expense), they are not on the "
            f"ledger: {', '.join(missing)}"
        )

    sign = 1.0 if float(original["amount"]) < 0 else -1.0
    balance = engine.ledger.get_balance() + sign * amount
    payload = {
        "ledger_id": int(ledger_id),
        "amount": amount,
        "reason": reason,
        "replaced_by": receipts,
        "original_amount": float(original["amount"]),
        "category": original["category"],
    }
    links = f"; replaced by {', '.join(receipts)}" if receipts else ""
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=ACTION_LEDGER_REVERSAL,
            summary=(
                f"Reverse {amount:.2f} of ledger row {ledger_id} "
                f"({original['category']}, {original['description']!r}): "
                f"{reason}{links}. After: balance {balance:.2f}, "
                f"{max(left - amount, 0.0):.2f} of the row left"
            ),
            payload=payload,
            project_id=original.get("project_id"),
            requested_by="cli",
        )
    )
    engine.audit.record(
        "ledger.reversal_requested",
        f"Requested reversal of {amount:.2f} of ledger row {ledger_id}",
        detail={"approval_id": request.id, **payload},
        project_id=original.get("project_id"),
    )
    return {
        "status": "pending_approval",
        "approval_id": request.id,
        "balance_after": balance,
        "left_after": max(left - amount, 0.0),
        **payload,
    }


def approve_ledger_reversal(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    """Write the reversal row. Runs inside the write transaction of
    ``apply_post_approve_effect``; every limit is checked again here."""
    payload = request.payload or {}
    try:
        ledger_id = int(payload.get("ledger_id") or 0)
        amount = float(payload.get("amount") or 0.0)
    except (TypeError, ValueError):
        return {"status": "invalid_payload"}
    reason = str(payload.get("reason") or "").strip()
    if ledger_id <= 0 or not math.isfinite(amount) or amount <= 0 or not reason:
        return {"status": "invalid_payload"}
    receipts = _clean_receipts(payload.get("replaced_by"))
    missing = _missing_receipts(engine, receipts, ledger_id)
    if missing:
        # No stamp: approving again after the receipts are booked works.
        return _refused(engine, request, ledger_id,
                        f"receipts not on the ledger: {', '.join(missing)}")
    links = f"; replaced by {', '.join(receipts)}" if receipts else ""
    try:
        entry, created = engine.ledger.book_reversal(
            ledger_id=ledger_id,
            amount=amount,
            external_id=_key(request.id),
            description=f"Reversal of ledger row {ledger_id}: {reason}{links}",
            approved_by=APPROVED_BY,
        )
    except ValueError as exc:
        return _refused(engine, request, ledger_id, str(exc))
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "reversal_ledger_id": entry["id"]}
    )
    if created:
        engine.audit.record(
            "ledger.reversal",
            f"Reversed {amount:.2f} of ledger row {ledger_id}",
            detail={
                "approval_id": request.id,
                "ledger_id": ledger_id,
                "reversal_ledger_id": entry["id"],
                "amount": amount,
                "reason": reason,
                "replaced_by": receipts,
            },
            project_id=entry.get("project_id"),
        )
    return {
        "status": "reversed" if created else "already_reversed",
        "ledger_id": ledger_id,
        "reversal_ledger_id": entry["id"],
        "reversed_total": engine.ledger.reversed_total(ledger_id),
        "balance": engine.ledger.get_balance(),
    }


def _refused(engine: Any, request: ApprovalRequest, ledger_id: int, why: str) -> dict[str, Any]:
    engine.audit.record(
        "ledger.reversal_refused",
        f"Approved reversal of ledger row {ledger_id} was not booked: {why}",
        detail={"approval_id": request.id, "ledger_id": ledger_id, "error": why},
        project_id=request.project_id,
    )
    return {"status": "refused", "detail": why}


def reject_ledger_reversal(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    payload = request.payload or {}
    engine.audit.record(
        "ledger.reversal_rejected",
        "Founder declined a ledger reversal",
        detail={"approval_id": request.id, "ledger_id": payload.get("ledger_id")},
        project_id=request.project_id,
    )
    return {"status": "declined"}


__all__ = [
    "ACTION_LEDGER_REVERSAL",
    "approve_ledger_reversal",
    "reject_ledger_reversal",
    "request_ledger_reversal",
]
