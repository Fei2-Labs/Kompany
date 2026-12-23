"""Approval tiers as policy: may this action run now, or does a human decide first?"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from .policy import PolicyDecision, PolicyOutcome

Cost = float | int | Decimal


class RiskTier(StrEnum):
    """How much human involvement an action needs, by its risk."""

    AUTO = "auto"  # low risk: runs on its own while it stays cheap
    NOTIFY_AFTER = "notify_after"  # medium risk: runs, the owner is told afterwards
    APPROVE_BEFORE = "approve_before"  # high risk: waits for a human, whatever it costs


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalThresholds:
    """The highest estimated cost each runs-without-approval tier may reach."""

    auto_max_cost: Cost
    notify_max_cost: Cost


def decide_approval(
    tier: RiskTier,
    *,
    estimated_cost: Cost | None,
    thresholds: ApprovalThresholds,
    paid: bool = False,
) -> PolicyDecision:
    """Decide whether an action of this risk tier may proceed, or needs approval first.

    `AUTO` and `NOTIFY_AFTER` proceed only while `estimated_cost` (None counts as 0)
    is at or below that tier's threshold — `NOTIFY_AFTER` proceeds as
    `ALLOW_THEN_NOTIFY`; above it, or for `APPROVE_BEFORE`, the answer is
    `NEEDS_APPROVAL`. `paid=True` marks an action that spends real money: a hard
    gate that always needs approval, whatever the tier or threshold. The rule fails
    closed: a tier that is not a `RiskTier` or a cost that is not a number is not
    allowed. It never denies outright — an action is held for a human, not refused.
    """
    try:
        tier = RiskTier(tier)
    except ValueError:
        return _hold(f"unknown risk tier {tier!r}")
    if paid:
        return _hold("paid actions never run without approval")
    if tier is RiskTier.APPROVE_BEFORE:
        return _hold("this risk tier always needs approval")
    cost = 0 if estimated_cost is None else estimated_cost
    if isinstance(cost, bool) or not isinstance(cost, (int, float, Decimal)) or cost != cost:
        return _hold("estimated cost is not a number")
    limit = thresholds.auto_max_cost if tier is RiskTier.AUTO else thresholds.notify_max_cost
    if not cost <= limit:
        return _hold(f"estimated cost {cost} is above the {tier.value} limit {limit}")
    outcome = PolicyOutcome.ALLOW if tier is RiskTier.AUTO else PolicyOutcome.ALLOW_THEN_NOTIFY
    return PolicyDecision(
        allowed=True,
        outcome=outcome,
        reason=f"{tier.value} tier, estimated cost {cost} is within the limit {limit}",
    )


def _hold(reason: str) -> PolicyDecision:
    return PolicyDecision(allowed=False, outcome=PolicyOutcome.NEEDS_APPROVAL, reason=reason)
