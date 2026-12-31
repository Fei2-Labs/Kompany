"""Pay the founder back in cash (issue #185).

Privately paid expenses leave ``founder_advance`` rows behind; their sum is
what the company owes the founder (``Ledger.owed_to_founder``). A repayment
is one more row in that category: negative, without a project, keyed
``repay:<reference>``. Company cash goes down by the amount and so does the
debt. It is not an expense, so it never touches a project envelope.

``request_founder_repayment`` only files a card. The row is written when the
founder approves it; the engine's approval check
(``core/approval_identity.py``) keeps agents and automatic approval away from
that step. ``approve_founder_repayment`` runs inside the money transaction of
``apply_post_approve_effect`` and checks every limit again there.

Limits:
- never more than the open debt; on request, repayments still waiting for
  approval count towards it;
- one reference books at most once. References are compared after trimming
  spaces and ignoring case, so ``R1`` and `` r1 `` are the same repayment.

The ledger's unique index covers ``(project_id, external_id)`` only, and a
row without a project is invisible to it, so the duplicate check looks for
``project_id IS NULL`` itself, inside the transaction.
"""

from __future__ import annotations

import math
from typing import Any

from kompany.state.models import ApprovalRequest, ApprovalStatus, LedgerCategory

ACTION_FOUNDER_REPAYMENT = "founder_repayment"
FOUNDER = "master"
_PREFIX = "repay:"
# Cents are the smallest unit we book; below that, floats are noise.
_EPS = 1e-9


def _normalize(reference: str | None) -> str:
    """Trimmed, case-folded reference without any leading ``repay:``."""
    ref = (reference or "").strip()
    while ref.casefold().startswith(_PREFIX):
        ref = ref[len(_PREFIX):].strip()
    return ref.casefold()


def _key(reference: str | None) -> str:
    return f"{_PREFIX}{_normalize(reference)}"


def _booked_row(engine: Any, key: str) -> dict[str, Any] | None:
    row = engine.db.execute(
        """SELECT * FROM ledger
           WHERE project_id IS NULL AND category = ? AND external_id = ?
           ORDER BY id LIMIT 1""",
        (LedgerCategory.FOUNDER_ADVANCE.value, key),
    ).fetchone()
    return dict(row) if row else None


def _waiting_cards(engine: Any) -> list[ApprovalRequest]:
    """Repayment cards still waiting for the founder (pending or snoozed)."""
    waiting = {ApprovalStatus.PENDING.value, ApprovalStatus.SNOOZED.value}
    cards = []
    for status in sorted(waiting):
        for card in engine.approvals.list_by_status(status):
            if card.action_type == ACTION_FOUNDER_REPAYMENT:
                cards.append(card)
    return cards


def _valid_amount(amount: Any) -> float | None:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def request_founder_repayment(
    engine: Any, amount: float, reference: str, occurred_at: str | None = None
) -> dict[str, Any]:
    """File a founder approval to book a cash repayment of the founder's advances."""
    from kompany.core.engine_parts.company import ledger_stamp
    from kompany.core.paid_expense import whole_cents

    value = _valid_amount(amount)
    if value is None:
        raise ValueError("repayment amount must be > 0")
    value = whole_cents(value)
    reference = (reference or "").strip()
    if not _normalize(reference):
        raise ValueError("reference (bank transfer or payment id) is required")
    ledger_stamp(occurred_at)  # refuse a bad date now, not on approval
    key = _key(reference)

    # Check and card in one transaction, so two requests cannot both pass.
    with engine.db.write_transaction():
        if _booked_row(engine, key):
            raise ValueError(f"repayment {reference!r} is already booked")
        waiting = _waiting_cards(engine)
        for card in waiting:
            if _key((card.payload or {}).get("reference")) == key:
                raise ValueError(f"approval {card.id} already asks to book repayment {reference!r}")
        owed = engine.ledger.owed_to_founder()
        pending = sum(_valid_amount((c.payload or {}).get("amount")) or 0.0 for c in waiting)
        open_debt = owed - pending
        if value > open_debt + _EPS:
            raise ValueError(
                f"repayment €{value:.2f} is more than the open debt to the founder "
                f"€{max(open_debt, 0.0):.2f} (owed €{owed:.2f}, "
                f"€{pending:.2f} already waiting for approval)"
            )
        payload = {
            "amount": value,
            "reference": reference,
            "occurred_at": occurred_at,
        }
        balance = engine.ledger.get_balance() - value
        owed_after = owed - value
        request = engine.approvals.create(
            ApprovalRequest(
                action_type=ACTION_FOUNDER_REPAYMENT,
                summary=(
                    f"Pay the founder back €{value:.2f} in cash ({reference}). "
                    f"After: owed to the founder €{owed_after:.2f}, balance €{balance:.2f}"
                ),
                payload=payload,
                requested_by="cli",
            )
        )
        engine.audit.record(
            "ledger.founder_repayment_requested",
            f"Requested a cash repayment to the founder of €{value:.2f}",
            detail={"approval_id": request.id, **payload},
        )
    return {
        "status": "pending_approval",
        "approval_id": request.id,
        "owed_after": owed_after,
        "balance_after": balance,
        **payload,
    }


def approve_founder_repayment(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    """Write the approved repayment row. At most once per reference, never above the debt."""
    from kompany.core.engine_parts.company import ledger_stamp
    from kompany.core.paid_expense import whole_cents

    payload = request.payload or {}
    value = _valid_amount(payload.get("amount"))
    reference = str(payload.get("reference") or "")
    if value is None or not _normalize(reference):
        return {"status": "invalid_payload"}
    try:
        # A card filed before whole cents were enforced may carry a fraction.
        value = whole_cents(value)
    except ValueError as exc:
        return {"status": "refused", "detail": str(exc)}
    key = _key(reference)
    # Joins the caller's transaction when there is one.
    with engine.db.write_transaction():
        existing = _booked_row(engine, key)
        if existing:
            # No stamp: this card did not move the money.
            return {
                "status": "already_booked",
                "ledger_id": existing["id"],
                "balance": engine.ledger.get_balance(),
                "owed_to_founder": engine.ledger.owed_to_founder(),
            }
        owed = engine.ledger.owed_to_founder()
        if value > owed + _EPS:
            # No stamp either: approving again after a new advance retries.
            return {
                "status": "exceeds_debt",
                "amount": value,
                "owed_to_founder": owed,
            }
        engine.ledger.record(
            amount=-value,
            description=f"Repaid to the founder: {reference}",
            category=LedgerCategory.FOUNDER_ADVANCE,
            approved_by=FOUNDER,
            external_id=key,
            timestamp=ledger_stamp(payload.get("occurred_at")),
            commit=False,
        )
        entry = _booked_row(engine, key)
        assert entry is not None
        engine.approvals.update_payload(
            request.id, {"effect_applied": True, "ledger_id": entry["id"]}
        )
        engine.audit.record(
            "ledger.founder_repayment",
            f"Paid the founder back €{value:.2f} in cash",
            detail={
                "approval_id": request.id,
                "amount": value,
                "reference": reference,
                "ledger_id": entry["id"],
            },
        )
        return {
            "status": "booked",
            "ledger_id": entry["id"],
            "balance": engine.ledger.get_balance(),
            "owed_to_founder": engine.ledger.owed_to_founder(),
        }


def reject_founder_repayment(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    payload = request.payload or {}
    engine.audit.record(
        "ledger.founder_repayment_rejected",
        "Founder declined a cash repayment",
        detail={"approval_id": request.id, "reference": payload.get("reference")},
    )
    return {"status": "declined"}


__all__ = [
    "ACTION_FOUNDER_REPAYMENT",
    "approve_founder_repayment",
    "reject_founder_repayment",
    "request_founder_repayment",
]
