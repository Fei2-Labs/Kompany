"""Reverse a ledger row, in full or in parts (issue #210).

A row booked by mistake, or an estimate that a real receipt replaces, is
never changed or deleted. A reversal is a new row of the opposite sign that
points at the original with ``reverses_id``. Several reversals may cancel
one row step by step; together they never exceed the original amount, and
one approval card lands at most once.
"""

from __future__ import annotations

from typing import Any

from kompany.state.models import ApprovalRequest

ACTION_LEDGER_REVERSAL = "ledger_reversal"


def request_ledger_reversal(
    engine: Any,
    ledger_id: int,
    amount: float | None,
    reason: str,
    replaced_by: list[str],
) -> dict[str, Any]:
    raise NotImplementedError


def approve_ledger_reversal(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    raise NotImplementedError


def reject_ledger_reversal(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    raise NotImplementedError


__all__ = [
    "ACTION_LEDGER_REVERSAL",
    "approve_ledger_reversal",
    "reject_ledger_reversal",
    "request_ledger_reversal",
]
