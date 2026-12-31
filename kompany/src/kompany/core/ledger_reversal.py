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
- An expense the founder paid privately and its ``founder_advance`` row are
  reversed together, by the same amount, on one card and in one
  transaction (:func:`_plan`).
- A reversal is never reversed itself.
"""

from __future__ import annotations

import math
import re
from typing import Any

from kompany.core.paid_expense import normalize_receipt, receipt_state, waiting_cards, whole_cents
from kompany.state.models import ApprovalRequest, LedgerCategory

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
    """Receipts without a standing booking of their own. One that is itself
    reversed to zero replaces nothing, nor does the row being reversed."""
    missing = []
    for receipt in receipts:
        booked, _ = receipt_state(engine, receipt)
        if booked is None or booked["id"] == ledger_id:
            missing.append(receipt)
    return missing


def _row_id(value: Any) -> int:
    """A usable row id, or a plain refusal. SQLite ids end at 2**63 - 1."""
    try:
        number = int(str(value).strip())
    except ValueError:
        number = 0
    if not 0 < number < 2**63:
        raise ValueError(f"{str(value)[:40]!r} is not a ledger row id (a whole number above 0)")
    return number


def _exact(amount: float) -> str:
    """Two decimals, more when the amount has more: the card must show what
    the ledger gets."""
    return f"{amount:.2f}" if abs(round(amount, 2) - amount) <= 1e-9 else f"{amount:.6f}"


def _notes(row: dict[str, Any]) -> list[str]:
    """What the founder has to know about the months involved."""
    month = str(row["timestamp"])[:7]
    notes = [f"Counts in {month}, the month of the reversed row, not in the month of the reversal."]
    if row["category"] == LedgerCategory.SUBSCRIPTION_FEE.value:
        named = re.search(r"\d{4}-\d{2}", row["description"] or "")
        notes.append(
            f"The subscription fee for {named.group() if named else month} "
            "will not be booked again automatically."
        )
    return notes


def _plan(engine: Any, ledger_id: int, amount: float | None, waiting: float = 0.0) -> dict[str, Any]:
    """Which rows one reversal touches, how much, and what it does to the
    balance and to the debt to the founder. Raises ``ValueError`` when it is
    not allowed. Request and approval both decide here, and only here.

    Founder-paid expenses: the expense and its advance are two sides of one
    payment, so either id stands for both and both shrink by the same
    amount. Cash stays, the debt goes down. When the founder has already
    been paid back so far that the debt would fall below zero, refuse: the
    repayment has to be dealt with first. The debt is one total: repayments
    are booked against it and not against single receipts. The same limit
    holds for an advance that has no expense row.
    """
    row = engine.ledger.get_row(ledger_id)
    if row is None:
        raise ValueError(f"ledger row {ledger_id} does not exist")
    if row.get("reverses_id") is not None:
        raise ValueError(f"ledger row {ledger_id} is itself a reversal")
    rows = engine.ledger.paired_rows(row)
    main_id = rows[0]["id"]
    left = min(engine.ledger.open_amount(r) for r in rows) - waiting
    if amount is None:
        amount = left
    amount = float(amount)
    if left <= 1e-9:
        raise ValueError(
            f"ledger row {main_id} has nothing left to reverse ({waiting:.2f} waiting for approval)"
        )
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("reversal amount must be > 0")
    if amount > left + 1e-9:
        raise ValueError(
            f"ledger row {main_id} has {left:.2f} left to reverse "
            f"({waiting:.2f} waiting for approval), asked for {amount:.2f}"
        )
    # Only the whole rest may be a fraction of a cent: AI costs are.
    if abs(amount - left) > 1e-9:
        amount = whole_cents(amount)
    balance = engine.ledger.get_balance()
    owed = engine.ledger.owed_to_founder()
    balance_after, owed_after = balance, owed
    for r in rows:
        change = amount if float(r["amount"]) < 0 else -amount
        balance_after += change
        if r["category"] == LedgerCategory.FOUNDER_ADVANCE.value:
            owed_after += change
    engine.ledger.check_debt(owed_after - owed)
    return {
        "ledger_id": main_id,
        "amount": amount,
        # Enough to recognise each row again: ids can change in a merge.
        "rows": [
            {k: r.get(k) for k in ("id", "timestamp", "amount", "category",
                                   "description", "project_id", "external_id")}
            for r in rows
        ],
        "balance_before": balance,
        "balance_after": balance_after,
        "owed_before": owed,
        "owed_after": owed_after,
        "left_after": max(left - amount, 0.0),
        "notes": _notes(rows[0]),
    }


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
    ledger_id = _row_id(ledger_id)
    row = engine.ledger.get_row(ledger_id)
    main_id = engine.ledger.paired_rows(row)[0]["id"] if row else ledger_id
    plan = _plan(engine, main_id, amount, waiting=_pending_total(engine, main_id))
    receipts = _clean_receipts(replaced_by)
    missing = _missing_receipts(engine, receipts, main_id)
    if missing:
        raise ValueError(
            "book these receipts first (paid-expense), they are not on the "
            f"ledger: {', '.join(missing)}"
        )

    payload = {**plan, "reason": reason, "replaced_by": receipts}
    named = " and ".join(
        f"ledger row {r['id']} ({r['category']}, {r['description']!r})" for r in plan["rows"]
    )
    links = f"; replaced by {', '.join(receipts)}" if receipts else ""
    project_id = plan["rows"][0]["project_id"]
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=ACTION_LEDGER_REVERSAL,
            summary=(
                f"Reverse {_exact(plan['amount'])} of {named}: {reason}{links}. "
                f"Balance {plan['balance_before']:.2f}, after {plan['balance_after']:.2f}; "
                f"owed to the founder {plan['owed_before']:.2f}, after {plan['owed_after']:.2f}; "
                f"{plan['left_after']:.2f} left to reverse. {' '.join(plan['notes'])}"
            ),
            payload=payload,
            project_id=project_id,
            requested_by="cli",
        )
    )
    engine.audit.record(
        "ledger.reversal_requested",
        f"Requested reversal of {plan['amount']:.2f} of ledger row {main_id}",
        detail={"approval_id": request.id, **payload},
        project_id=project_id,
    )
    return {"status": "pending_approval", "approval_id": request.id, **payload}


def approve_ledger_reversal(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    """Write the reversal rows. Joins the write transaction of
    ``apply_post_approve_effect``; every limit is checked again here, before
    the first row. An error while writing leaves through the transaction, so
    either every row and the stamp are stored or nothing is."""
    with engine.db.write_transaction():
        return _book(engine, request)


def _refused(why: str) -> dict[str, Any]:
    """No row, no stamp. ``apply_post_approve_effect`` puts the card back
    into the inbox with this reason."""
    return {"status": "refused", "detail": why}


def _book(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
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
    entries = engine.ledger.rows_by_reversal_key(_key(request.id))
    created = not entries
    if created:
        missing = _missing_receipts(engine, receipts, ledger_id)
        if missing:
            # No stamp: approving again after the receipts are booked works.
            return _refused(f"receipts not on the ledger: {', '.join(missing)}")
        try:
            plan = _plan(engine, ledger_id, amount)
        except ValueError as exc:
            return _refused(str(exc))
        if plan["rows"] != payload.get("rows"):
            return _refused(
                "the ledger rows are not the ones named on this card, so it has to be filed again"
            )
        links = f"; replaced by {', '.join(receipts)}" if receipts else ""
        entries = [
            engine.ledger.book_reversal(
                ledger_id=row["id"],
                amount=amount,
                external_id=_key(request.id),
                description=f"Reversal of {row['description']!r}: {reason}{links}",
                approved_by=APPROVED_BY,
            )[0]
            for row in plan["rows"]
        ]
    ids = [entry["id"] for entry in entries]
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "reversal_ledger_ids": ids}
    )
    balance, owed = engine.ledger.get_balance(), engine.ledger.owed_to_founder()
    if created:
        engine.audit.record(
            "ledger.reversal",
            f"Reversed {amount:.2f} of ledger row {ledger_id}",
            detail={
                "approval_id": request.id,
                "ledger_ids": [row["id"] for row in plan["rows"]],
                "reversal_ledger_ids": ids,
                "amount": amount,
                "reason": reason,
                "replaced_by": receipts,
                "balance_before": plan["balance_before"],
                "balance_after": balance,
                "owed_before": plan["owed_before"],
                "owed_after": owed,
            },
            project_id=entries[0].get("project_id"),
        )
    return {
        "status": "reversed" if created else "already_reversed",
        "ledger_id": ledger_id,
        "reversal_ledger_ids": ids,
        "reversed_total": engine.ledger.reversed_total(ledger_id),
        "balance": balance,
        "owed_to_founder": owed,
    }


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
