"""Approval policy, the PolicyDecision outcome, and the generic tool context."""

from decimal import Decimal

import dataclasses
import pickle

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
    assert PolicyDecision(allowed=True, reason="ok").effective_outcome is PolicyOutcome.ALLOW
    deny = PolicyDecision(allowed=False, reason="no")
    assert deny.effective_outcome is PolicyOutcome.DENY and not deny.needs_approval
    assert PolicyDecision(allowed=True, reason="ok") == PolicyDecision(allowed=True, reason="ok")


def test_outcome_must_agree_with_allowed():
    with pytest.raises(ValueError):
        PolicyDecision(allowed=True, reason="ok", outcome=PolicyOutcome.NEEDS_APPROVAL)
    with pytest.raises(ValueError):
        PolicyDecision(allowed=False, reason="no", outcome=PolicyOutcome.ALLOW_THEN_NOTIFY)
    with pytest.raises(ValueError):
        PolicyDecision(allowed=False, reason="wait", outcome=PolicyOutcome.NEEDS_APPROVAL, grant_id="g")


def test_replace_flipping_allowed_works_as_in_0_3_0():
    allow = PolicyDecision(allowed=True, reason="ok", grant_id="g")
    deny = dataclasses.replace(allow, allowed=False, grant_id=None, reason="revoked")
    assert deny == PolicyDecision(allowed=False, reason="revoked") and not deny.allowed
    assert dataclasses.replace(deny, allowed=True, reason="again").effective_outcome is PolicyOutcome.ALLOW
    held = decide_approval(RiskTier.APPROVE_BEFORE, estimated_cost=0, thresholds=LIMITS)
    assert dataclasses.replace(held, reason="again").needs_approval
    with pytest.raises(ValueError):
        dataclasses.replace(held, allowed=True)  # an explicit outcome still has to agree


def test_decisions_built_the_0_3_0_way_compare_print_and_pickle_unchanged():
    plain = PolicyDecision(allowed=True, reason="covered by grant g", grant_id="g")
    assert plain == PolicyDecision(allowed=True, reason="covered by grant g", grant_id="g", outcome=PolicyOutcome.ALLOW)
    assert hash(plain) == hash(PolicyDecision(allowed=True, reason="covered by grant g", grant_id="g"))
    assert repr(plain) == "PolicyDecision(allowed=True, reason='covered by grant g', grant_id='g')"
    assert pickle.loads(pickle.dumps(plain)) == plain
    assert "needs_approval" in repr(decide_approval(RiskTier.APPROVE_BEFORE, estimated_cost=0, thresholds=LIMITS))
    held = decide_approval(RiskTier.APPROVE_BEFORE, estimated_cost=0, thresholds=LIMITS)
    assert pickle.loads(pickle.dumps(held)) == held
    assert held != PolicyDecision(allowed=False, reason=held.reason)  # held is not the same answer as denied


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
    assert decision.effective_outcome is outcome
    assert decision.allowed == (outcome is not PolicyOutcome.NEEDS_APPROVAL)
    assert decision.reason and decision.grant_id is None


def test_basic_tool_context_satisfies_the_protocol_and_is_immutable():
    ctx = BasicToolContext(run_id="r", workspace_id="w", cost_sink=InMemoryCostSink(), memory=InMemoryMemoryStore())
    assert isinstance(ctx, ToolContext)
    assert ctx.project_id is None and ctx.grants == ()
    with pytest.raises(AttributeError):
        ctx.run_id = "other"  # type: ignore[misc]
