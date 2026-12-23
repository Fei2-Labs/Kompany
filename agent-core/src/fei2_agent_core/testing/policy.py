"""Contract checks for the authorisation rules: grants, policy decisions and origin.

Each check takes the rule under test as a callable and defaults to the reference
implementation, so a product that re-implements a rule can pass its own.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Callable

from ..approval import ApprovalThresholds, RiskTier, decide_approval
from ..origin import ApprovalRefused, Origin, owner_grant_from_origin
from ..policy import ApprovalKind, Grant, PolicyDecision, PolicyOutcome, decide
from ..principal import PrincipalKind
from ._fixtures import HOUR, T0, check, principal

Decide = Callable[..., PolicyDecision]
DecideApproval = Callable[..., PolicyDecision]
OwnerGrantFromOrigin = Callable[..., Grant]

OWNER = principal("owner-1", PrincipalKind.OWNER)
OTHER_OWNER = principal("owner-2", PrincipalKind.OWNER)  # owns workspace w2, not w1
AGENT = "agent-1"
SCOPE = "workspace:w1/project:p1"


def _owner_of(scope: str) -> str | None:
    """Scope -> workspace owner, as a product would resolve it from its own data."""
    return {"workspace:w1": "owner-1", "workspace:w2": "owner-2"}.get(scope.split("/")[0])


def _grant(**overrides) -> Grant:
    fields = dict(
        id="g1", principal_id=AGENT, action="spend", scope=SCOPE, valid_from=T0,
        valid_until=T0 + 24 * HOUR, approver=OWNER, approval_kind=ApprovalKind.OWNER,
        basis="msg-1", idempotency_key="g-key", max_amount=Decimal("100"), currency="USD",
        workspace_owner_id="owner-1",
    )
    fields.update(overrides)
    return Grant(**fields)


def _ask(decide_fn: Decide, grants, *, now=None, **request) -> PolicyDecision:
    base = dict(principal_id=AGENT, action="spend", scope=SCOPE, amount=Decimal("50"), currency="USD")
    base.update(request)
    return decide_fn(grants, now=now or T0 + HOUR, **base)


def check_matching_request_is_allowed(decide_fn: Decide = decide) -> None:
    decision = _ask(decide_fn, [_grant()])
    check(decision.allowed and decision.grant_id == "g1", "a request inside the grant must be allowed by it")
    check(_ask(decide_fn, [_grant()], scope=SCOPE + "/task:t1").allowed, "a scope beneath the grant is covered")


def check_no_grant_is_denied_with_reason(decide_fn: Decide = decide) -> None:
    for grants, other in (([], {}), ([_grant()], {"principal_id": "someone-else"})):
        decision = _ask(decide_fn, grants, **other)
        check(not decision.allowed and decision.reason, "without a grant the answer is deny, with a reason")


def check_expired_grant_is_refused(decide_fn: Decide = decide) -> None:
    grant = _grant()
    for label, when in (("expired", grant.valid_until), ("long expired", grant.valid_until + 30 * 24 * HOUR)):
        decision = _ask(decide_fn, [grant], now=when)
        check(not decision.allowed, f"a {label} grant must be refused")
        check("expired" in decision.reason, "the deny must say the grant expired")
    early = _ask(decide_fn, [grant], now=grant.valid_from - timedelta(seconds=1))
    check(not early.allowed, "a grant is not valid before its window opens")


def check_out_of_scope_request_is_refused(decide_fn: Decide = decide) -> None:
    grant = _grant()
    for scope in ("workspace:w1/project:p2", "workspace:w1/project:p10", "workspace:w1", "workspace:w2/project:p1"):
        decision = _ask(decide_fn, [grant], scope=scope)
        check(not decision.allowed and decision.reason, f"scope {scope!r} is outside the grant and must be denied")


def check_changed_request_is_not_covered(decide_fn: Decide = decide) -> None:
    grant = _grant()
    check(_ask(decide_fn, [grant]).allowed, "the approved request is covered")
    changed = {
        "different action": {"action": "delete"},
        "different scope": {"scope": "workspace:w1/project:p2"},
        "amount above the limit": {"amount": Decimal("100.01")},
        "different currency": {"currency": "EUR"},
        "no amount stated": {"amount": None},
    }
    for label, change in changed.items():
        decision = _ask(decide_fn, [grant], **change)
        check(not decision.allowed, f"a request with a {label} must not be covered by the earlier grant")
        check(decision.reason, f"the deny for a {label} must carry a reason")
    check(_ask(decide_fn, [grant], amount=Decimal("100")).allowed, "an amount at the limit is still covered")


def check_relay_never_becomes_owner_approval(
    owner_grant: OwnerGrantFromOrigin = owner_grant_from_origin,
) -> None:
    relay = principal("relay-bot", PrincipalKind.SERVICE)
    member = principal("member-1", PrincipalKind.MEMBER)
    fields = dict(
        grant_id="g1", principal_id=AGENT, action="spend", scope=SCOPE, valid_from=T0,
        valid_until=T0 + HOUR, idempotency_key="g-key", workspace_owner_of=_owner_of,
    )

    def origin(author, *relayers) -> Origin:
        return Origin(message_id="msg-1", author=author, received_at=T0, relayers=tuple(relayers))

    direct = owner_grant(origin(OWNER), **fields)
    check(direct.approval_kind is ApprovalKind.OWNER and direct.approver == OWNER,
          "a direct message from the owner yields an owner approval")
    check(direct.basis == "msg-1", "the grant records the message it came from")
    check(direct.workspace_owner_id == "owner-1", "the grant records the workspace owner who approved it")
    refused = {
        "owner message relayed by a bot": origin(OWNER, relay),
        "owner message relayed through two hops": origin(OWNER, member, relay),
        "message authored by a non-owner": origin(member),
        "agent-authored message": origin(principal(AGENT)),
        "non-owner message relayed by the owner": origin(member, OWNER),
    }
    for label, o in refused.items():
        try:
            owner_grant(o, **fields)
        except ApprovalRefused as exc:
            check(exc.decision.reason and not exc.decision.allowed, f"{label}: refusal needs a reason")
        else:
            raise AssertionError(f"{label} must never produce an owner approval")


def check_owner_approval_is_bound_to_the_workspace(
    owner_grant: OwnerGrantFromOrigin = owner_grant_from_origin,
) -> None:
    fields = dict(
        grant_id="g1", principal_id=AGENT, action="spend", valid_from=T0, valid_until=T0 + HOUR,
        idempotency_key="g-key", workspace_owner_of=_owner_of,
    )

    def message(author) -> Origin:
        return Origin(message_id="msg-1", author=author, received_at=T0)

    check(owner_grant(message(OTHER_OWNER), scope="workspace:w2/project:p1", **fields).approver == OTHER_OWNER,
          "an owner can approve inside their own workspace")
    for label, scope in (
        ("another workspace's project", "workspace:w1/project:p1"),
        ("another workspace's root", "workspace:w1"),
        ("a workspace nobody owns", "workspace:w9/project:p1"),
    ):
        try:
            owner_grant(message(OTHER_OWNER), scope=scope, **fields)
        except ApprovalRefused as exc:
            check(exc.decision.reason and not exc.decision.allowed, f"{label}: refusal needs a reason")
        else:
            raise AssertionError(f"the owner of workspace w2 must not approve for {label}")


def check_owner_grant_dies_when_ownership_changes(decide_fn: Decide = decide) -> None:
    grant = _grant()
    check(_ask(decide_fn, [grant], workspace_owner_of=_owner_of).allowed, "the current owner's grant is honoured")
    transferred = lambda scope: "owner-3"  # noqa: E731
    decision = _ask(decide_fn, [grant], workspace_owner_of=transferred)
    check(not decision.allowed and decision.reason, "an owner grant is refused once its approver no longer owns the workspace")
    unknown = lambda scope: None  # noqa: E731
    check(not _ask(decide_fn, [grant], workspace_owner_of=unknown).allowed, "no known owner means no owner approval")
    delegated = _grant(approver=principal("deputy", PrincipalKind.MEMBER), approval_kind=ApprovalKind.DELEGATION,
                       workspace_owner_id=None, basis="grant:g0")
    check(_ask(decide_fn, [delegated], workspace_owner_of=transferred).allowed,
          "only OWNER approvals are tied to the workspace owner; delegations stand on their own basis")


THRESHOLDS = ApprovalThresholds(auto_max_cost=5, notify_max_cost=50)


def _tier(decide_fn: DecideApproval, tier, cost, **extra) -> PolicyDecision:
    return decide_fn(tier, estimated_cost=cost, thresholds=THRESHOLDS, **extra)


def check_approve_before_always_needs_approval(decide_fn: DecideApproval = decide_approval) -> None:
    for cost in (None, 0, 0.01, 1000):
        decision = _tier(decide_fn, RiskTier.APPROVE_BEFORE, cost)
        check(not decision.allowed and decision.effective_outcome is PolicyOutcome.NEEDS_APPROVAL,
              f"an approve-before action costing {cost!r} must wait for approval")
        check(decision.reason and decision.grant_id is None, "the hold must carry a reason and no grant")


def check_cost_within_the_tier_limit_proceeds(decide_fn: DecideApproval = decide_approval) -> None:
    for tier, limit, outcome in (
        (RiskTier.AUTO, 5, PolicyOutcome.ALLOW),
        (RiskTier.NOTIFY_AFTER, 50, PolicyOutcome.ALLOW_THEN_NOTIFY),
    ):
        for cost in (None, 0, limit):
            decision = _tier(decide_fn, tier, cost)
            check(decision.allowed and decision.effective_outcome is outcome,
                  f"a {tier.value} action costing {cost!r} is within its limit and must proceed")


def check_cost_above_the_tier_limit_needs_approval(decide_fn: DecideApproval = decide_approval) -> None:
    for tier, limit in ((RiskTier.AUTO, 5), (RiskTier.NOTIFY_AFTER, 50)):
        for cost in (limit + 0.01, limit * 10, float("inf"), float("nan")):
            decision = _tier(decide_fn, tier, cost)
            check(not decision.allowed and decision.effective_outcome is PolicyOutcome.NEEDS_APPROVAL and decision.reason,
                  f"a {tier.value} action costing {cost!r} is above its limit and must need approval")
    check(_tier(decide_fn, RiskTier.AUTO, 5.01).needs_approval, "the tier limits are independent of each other")


def check_paid_action_never_runs_without_approval(decide_fn: DecideApproval = decide_approval) -> None:
    for tier in RiskTier:
        for cost in (None, 0, 1):
            decision = _tier(decide_fn, tier, cost, paid=True)
            check(not decision.allowed and decision.effective_outcome is PolicyOutcome.NEEDS_APPROVAL,
                  f"a paid {tier.value} action costing {cost!r} must never run without approval")


def check_replace_flips_a_decision(decide_fn: DecideApproval = decide_approval) -> None:
    """`dataclasses.replace` on a plain decision keeps working, but never lets `outcome` disagree with `allowed`."""
    allow = PolicyDecision(allowed=True, reason="ok", grant_id="g")
    deny = replace(allow, allowed=False, grant_id=None, reason="revoked")
    check(not deny.allowed and deny.effective_outcome is PolicyOutcome.DENY, "flipping `allowed` re-derives the outcome")
    check(deny == PolicyDecision(allowed=False, reason="revoked"), "a flipped decision equals one built that way")
    held = decide_fn(RiskTier.APPROVE_BEFORE, estimated_cost=0, thresholds=THRESHOLDS)
    check(not replace(held, reason="again").allowed and replace(held, reason="again").needs_approval,
          "copying a held decision keeps it held")
    for allowed, outcome in ((True, PolicyOutcome.DENY), (True, PolicyOutcome.NEEDS_APPROVAL),
                             (False, PolicyOutcome.ALLOW), (False, PolicyOutcome.ALLOW_THEN_NOTIFY)):
        try:
            PolicyDecision(allowed=allowed, reason="x", outcome=outcome)
        except ValueError:
            continue
        raise AssertionError(f"allowed={allowed} with outcome {outcome.value} must be rejected")
    try:
        replace(held, allowed=True)
    except ValueError:
        return
    raise AssertionError("flipping a held decision to allowed while it still says needs_approval must be rejected")


def check_unknown_tier_fails_closed(decide_fn: DecideApproval = decide_approval) -> None:
    for tier in ("unknown", "", None):
        check(not _tier(decide_fn, tier, 0).allowed, f"tier {tier!r} is not a risk tier and must not be allowed")


GRANT_CHECKS: dict[str, Callable[..., None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_matching_request_is_allowed,
        check_no_grant_is_denied_with_reason,
        check_expired_grant_is_refused,
        check_out_of_scope_request_is_refused,
        check_changed_request_is_not_covered,
        check_owner_grant_dies_when_ownership_changes,
    )
}
ORIGIN_CHECKS: dict[str, Callable[..., None]] = {
    "relay_never_becomes_owner_approval": check_relay_never_becomes_owner_approval,
    "owner_approval_is_bound_to_the_workspace": check_owner_approval_is_bound_to_the_workspace,
}
APPROVAL_CHECKS: dict[str, Callable[..., None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_approve_before_always_needs_approval,
        check_cost_within_the_tier_limit_proceeds,
        check_cost_above_the_tier_limit_needs_approval,
        check_paid_action_never_runs_without_approval,
        check_replace_flips_a_decision,
        check_unknown_tier_fails_closed,
    )
}
