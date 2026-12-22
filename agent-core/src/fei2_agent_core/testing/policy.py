"""Contract checks for the authorisation rules: grants, policy decisions and origin.

Each check takes the rule under test as a callable and defaults to the reference
implementation, so a product that re-implements a rule can pass its own.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Callable

from ..origin import ApprovalRefused, Origin, owner_grant_from_origin
from ..policy import ApprovalKind, Grant, PolicyDecision, decide
from ..principal import PrincipalKind
from ._fixtures import HOUR, T0, check, principal

Decide = Callable[..., PolicyDecision]
OwnerGrantFromOrigin = Callable[..., Grant]

OWNER = principal("owner-1", PrincipalKind.OWNER)
AGENT = "agent-1"
SCOPE = "workspace:w1/project:p1"


def _grant(**overrides) -> Grant:
    fields = dict(
        id="g1", principal_id=AGENT, action="spend", scope=SCOPE, valid_from=T0,
        valid_until=T0 + 24 * HOUR, approver=OWNER, approval_kind=ApprovalKind.OWNER,
        basis="msg-1", idempotency_key="g-key", max_amount=Decimal("100"), currency="USD",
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
        valid_until=T0 + HOUR, idempotency_key="g-key",
    )

    def origin(author, *relayers) -> Origin:
        return Origin(message_id="msg-1", author=author, received_at=T0, relayers=tuple(relayers))

    direct = owner_grant(origin(OWNER), **fields)
    check(direct.approval_kind is ApprovalKind.OWNER and direct.approver == OWNER,
          "a direct message from the owner yields an owner approval")
    check(direct.basis == "msg-1", "the grant records the message it came from")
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


GRANT_CHECKS: dict[str, Callable[..., None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_matching_request_is_allowed,
        check_no_grant_is_denied_with_reason,
        check_expired_grant_is_refused,
        check_out_of_scope_request_is_refused,
        check_changed_request_is_not_covered,
    )
}
ORIGIN_CHECKS: dict[str, Callable[..., None]] = {
    "relay_never_becomes_owner_approval": check_relay_never_becomes_owner_approval,
}
