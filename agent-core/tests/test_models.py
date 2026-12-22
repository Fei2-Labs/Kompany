"""Invariants of the records and the pure rules."""

import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import fei2_agent_core as core
from fei2_agent_core import (
    ApprovalKind,
    CostEvent,
    EvidenceEvent,
    EvidenceOutcome,
    Grant,
    MetricPolicy,
    Origin,
    PolicyDecision,
    Principal,
    PrincipalKind,
    Seat,
    SeatKind,
    WorkItem,
    decide,
    scope_covers,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWNER = Principal(id="o", kind=PrincipalKind.OWNER, verified_via="session")
AGENT = Principal(id="a", kind=PrincipalKind.AGENT, verified_via="session")
SERVICE = Principal(id="svc", kind=PrincipalKind.SERVICE, verified_via="hmac")


def grant(**kw):
    base = dict(id="g", principal_id="a", action="x", scope="s", valid_from=T0, valid_until=T0 + timedelta(hours=1),
                approver=OWNER, approval_kind=ApprovalKind.OWNER, basis="m", idempotency_key="k",
                workspace_owner_id="o")
    base.update(kw)
    return Grant(**base)


def test_records_are_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        AGENT.id = "other"


@pytest.mark.parametrize(
    "bad",
    [datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=2)))],
    ids=["naive", "non-utc offset"],
)
def test_only_aware_utc_datetimes_are_accepted(bad):
    with pytest.raises(ValueError):
        WorkItem(id="w", title="t", created_at=bad, idempotency_key="k")
    with pytest.raises(ValueError):
        decide([], principal_id="a", action="x", scope="s", now=bad)


def test_seat_kind_must_match_principal_kind():
    with pytest.raises(ValueError):
        Seat(id="s", role_id="r", kind=SeatKind.HUMAN, principal=AGENT)
    with pytest.raises(ValueError):
        Seat(id="s", role_id="r", kind=SeatKind.EXTERNAL, principal=OWNER)
    Seat(id="s", role_id="r", kind=SeatKind.EXTERNAL, principal=AGENT)


def test_grant_invariants():
    with pytest.raises(ValueError, match="own grant"):
        grant(approver=Principal(id="a", kind=PrincipalKind.OWNER, verified_via="s"), principal_id="a")
    with pytest.raises(ValueError, match="OWNER approver"):
        grant(approver=Principal(id="b", kind=PrincipalKind.AGENT, verified_via="s"))
    with pytest.raises(ValueError, match="owner of the grant's workspace"):
        grant(workspace_owner_id=None)
    with pytest.raises(ValueError, match="owner of the grant's workspace"):
        grant(workspace_owner_id="someone-else")  # approver "o" is not that workspace's owner
    with pytest.raises(ValueError, match="SERVICE"):
        grant(approval_kind=ApprovalKind.POLICY_AUTOMATION)
    with pytest.raises(ValueError):
        grant(valid_until=T0)
    with pytest.raises(ValueError):
        grant(max_amount=Decimal("5"))  # a limit needs a currency
    with pytest.raises(ValueError):
        grant(basis=" ")
    assert grant(approver=SERVICE, approval_kind=ApprovalKind.POLICY_AUTOMATION)
    assert grant(approver=Principal(id="m", kind=PrincipalKind.MEMBER, verified_via="s"),
                 approval_kind=ApprovalKind.DELEGATION)


def test_deny_never_names_a_grant():
    with pytest.raises(ValueError):
        PolicyDecision(allowed=False, reason="no", grant_id="g")
    with pytest.raises(ValueError):
        PolicyDecision(allowed=True, reason="")


def test_scope_is_a_path_not_a_string_prefix():
    assert scope_covers("w1/p1", "w1/p1")
    assert scope_covers("w1/p1", "w1/p1/t1")
    assert not scope_covers("w1/p1", "w1/p10")
    assert not scope_covers("w1/p1", "w1")


def test_negative_amount_is_denied():
    g = grant(max_amount=Decimal("10"), currency="USD")
    d = decide([g], principal_id="a", action="x", scope="s", now=T0, amount=Decimal("-1"), currency="USD")
    assert not d.allowed


def test_cost_event_invariants():
    base = dict(id="c", provider="p", unit="tokens", units=Decimal(1), amount=Decimal(1), currency="USD",
                occurred_at=T0, idempotency_key="k", seat_id="s")
    CostEvent(**base)
    with pytest.raises(ValueError):
        CostEvent(**{**base, "seat_id": None})  # unattributed
    with pytest.raises(ValueError):
        CostEvent(**{**base, "currency": "usd"})
    with pytest.raises(ValueError):
        CostEvent(**{**base, "amount": Decimal(-1)})
    with pytest.raises(ValueError):
        CostEvent(**{**base, "amount": 1.5})  # floats are not money


def test_pass_ratio_is_not_subject_to_float_error():
    events = [EvidenceEvent(id=f"e{n}", kind="k", subject_id="s", actor_id="a", occurred_at=T0,
                            idempotency_key=f"k{n}",
                            outcome=EvidenceOutcome.PASS if n < 7 else EvidenceOutcome.FAIL) for n in range(10)]
    assert MetricPolicy(name="m", event_kind="k", pass_ratio=0.7).evaluate(events).status.value == "pass"


def test_origin_chain_separates_author_from_relayers():
    o = Origin(message_id="m", author=OWNER, received_at=T0, relayers=(AGENT, SERVICE))
    assert o.is_relayed and o.chain == (OWNER, AGENT, SERVICE) and o.author == OWNER
    assert not Origin(message_id="m", author=OWNER, received_at=T0).is_relayed


def test_every_exported_name_exists_once():
    assert all(hasattr(core, name) for name in core.__all__)
    assert len(core.__all__) == len(set(core.__all__))
