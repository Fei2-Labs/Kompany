"""Approval policy, the PolicyDecision outcome, and the generic tool context."""

from decimal import Decimal

import pytest

from fei2_agent_core import (
    ApprovalThresholds,
    BasicToolContext,
    InMemoryCostSink,
    InMemoryMemoryStore,
    PolicyDecision,
    PolicyOutcome,
    RiskTier,
    ToolContext,
    decide_approval,
)

LIMITS = ApprovalThresholds(auto_max_cost=5.0, notify_max_cost=50.0)


def test_a_plain_decision_keeps_its_meaning():
    assert PolicyDecision(allowed=True, reason="ok").outcome is PolicyOutcome.ALLOW
    deny = PolicyDecision(allowed=False, reason="no")
    assert deny.outcome is PolicyOutcome.DENY and not deny.needs_approval
    assert PolicyDecision(allowed=True, reason="ok") == PolicyDecision(allowed=True, reason="ok")


def test_outcome_must_agree_with_allowed():
    with pytest.raises(ValueError):
        PolicyDecision(allowed=True, reason="ok", outcome=PolicyOutcome.NEEDS_APPROVAL)
    with pytest.raises(ValueError):
        PolicyDecision(allowed=False, reason="no", outcome=PolicyOutcome.ALLOW_THEN_NOTIFY)
    with pytest.raises(ValueError):
        PolicyDecision(allowed=False, reason="wait", outcome=PolicyOutcome.NEEDS_APPROVAL, grant_id="g")


@pytest.mark.parametrize(
    "tier, cost, paid, outcome",
    [
        (RiskTier.AUTO, None, False, PolicyOutcome.ALLOW),
        (RiskTier.AUTO, 5.0, False, PolicyOutcome.ALLOW),
        (RiskTier.AUTO, Decimal("5.01"), False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.NOTIFY_AFTER, 50, False, PolicyOutcome.ALLOW_THEN_NOTIFY),
        (RiskTier.NOTIFY_AFTER, 50.01, False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.APPROVE_BEFORE, 0, False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.AUTO, 0, True, PolicyOutcome.NEEDS_APPROVAL),
        ("auto", 1, False, PolicyOutcome.ALLOW),
        ("bogus", 0, False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.AUTO, "1", False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.AUTO, True, False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.AUTO, float("nan"), False, PolicyOutcome.NEEDS_APPROVAL),
        (RiskTier.AUTO, Decimal("NaN"), False, PolicyOutcome.NEEDS_APPROVAL),
    ],
)
def test_decide_approval(tier, cost, paid, outcome):
    decision = decide_approval(tier, estimated_cost=cost, thresholds=LIMITS, paid=paid)
    assert decision.outcome is outcome
    assert decision.allowed == (outcome is not PolicyOutcome.NEEDS_APPROVAL)
    assert decision.reason and decision.grant_id is None


def test_basic_tool_context_satisfies_the_protocol_and_is_immutable():
    ctx = BasicToolContext(run_id="r", workspace_id="w", cost_sink=InMemoryCostSink(), memory=InMemoryMemoryStore())
    assert isinstance(ctx, ToolContext)
    assert ctx.project_id is None and ctx.grants == ()
    with pytest.raises(AttributeError):
        ctx.run_id = "other"  # type: ignore[misc]
