"""Pay the founder back in cash (issue #185).

Heads only; the bodies follow in the next commit.
"""

from __future__ import annotations

from typing import Any

from kompany.state.models import ApprovalRequest

ACTION_FOUNDER_REPAYMENT = "founder_repayment"


def request_founder_repayment(
    engine: Any, amount: float, reference: str, occurred_at: str | None = None
) -> dict[str, Any]:
    raise NotImplementedError


def approve_founder_repayment(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    raise NotImplementedError


def reject_founder_repayment(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    raise NotImplementedError


__all__ = [
    "ACTION_FOUNDER_REPAYMENT",
    "approve_founder_repayment",
    "reject_founder_repayment",
    "request_founder_repayment",
]
