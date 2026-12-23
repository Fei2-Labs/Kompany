"""Grant and PolicyDecision: least-privilege authorisation as pure data and a pure rule."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Callable, Iterable

from ._validation import require_amount, require_currency, require_text, require_utc
from .principal import Principal, PrincipalKind


# scope -> id of the owner of the workspace that scope belongs to (None if unknown)
WorkspaceOwnerOf = Callable[[str], "str | None"]


class ApprovalKind(StrEnum):
    OWNER = "owner"  # the workspace owner approved it directly
    DELEGATION = "delegation"  # the owner explicitly delegated the approval
    POLICY_AUTOMATION = "policy_automation"  # a standing policy approved it


@dataclass(frozen=True, slots=True, kw_only=True)
class Grant:
    """Permission for one principal to perform one action within one scope.

    Invariants: names principal, action, scope, validity window `[valid_from,
    valid_until)`, approver and approval kind, plus `basis` (the evidence for the
    approval: message id, delegating grant id or policy id). `max_amount`, when
    set, needs a currency. An OWNER approval needs an OWNER approver, a
    POLICY_AUTOMATION approval a SERVICE approver, and nobody approves their
    own grant. An OWNER approval is bound to a workspace: `workspace_owner_id`
    (the owner of the workspace the scope belongs to, as resolved by the product)
    must be set and equal the approver, so an owner of one workspace cannot be
    the approver of a grant in another. Scopes are "/"-separated paths: a grant
    covers its scope and everything beneath it. Products build OWNER grants only
    through `owner_grant_from_origin`.
    """

    id: str
    principal_id: str
    action: str
    scope: str
    valid_from: datetime
    valid_until: datetime
    approver: Principal
    approval_kind: ApprovalKind
    basis: str
    idempotency_key: str
    max_amount: Decimal | None = None
    currency: str | None = None
    workspace_owner_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("id", "principal_id", "action", "scope", "basis", "idempotency_key"):
            require_text(getattr(self, name), f"Grant.{name}")
        require_utc(self.valid_from, "Grant.valid_from")
        require_utc(self.valid_until, "Grant.valid_until")
        if self.valid_until <= self.valid_from:
            raise ValueError("Grant.valid_until must be after Grant.valid_from")
        if not isinstance(self.approver, Principal):
            raise ValueError("Grant.approver must be a Principal")
        if not isinstance(self.approval_kind, ApprovalKind):
            raise ValueError("Grant.approval_kind must be an ApprovalKind")
        if self.approver.id == self.principal_id:
            raise ValueError("a principal cannot approve its own grant")
        if self.approval_kind is ApprovalKind.OWNER and self.approver.kind is not PrincipalKind.OWNER:
            raise ValueError("an owner approval needs an OWNER approver")
        if self.approval_kind is ApprovalKind.OWNER and self.workspace_owner_id != self.approver.id:
            raise ValueError("an owner approval must come from the owner of the grant's workspace")
        if self.approval_kind is ApprovalKind.POLICY_AUTOMATION and self.approver.kind is not PrincipalKind.SERVICE:
            raise ValueError("a policy-automation approval needs a SERVICE approver")
        if self.max_amount is not None:
            require_amount(self.max_amount, "Grant.max_amount")
            require_currency(self.currency, "Grant.currency")
        elif self.currency is not None:
            raise ValueError("Grant.currency needs Grant.max_amount")


class PolicyOutcome(StrEnum):
    """What a product must do with a `PolicyDecision`."""

    ALLOW = "allow"  # proceed
    ALLOW_THEN_NOTIFY = "allow_then_notify"  # proceed, then tell the owner afterwards
    NEEDS_APPROVAL = "needs_approval"  # hold until a human approves; not refused outright
    DENY = "deny"  # refused


_ALLOWING = frozenset({PolicyOutcome.ALLOW, PolicyOutcome.ALLOW_THEN_NOTIFY})


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class PolicyDecision:
    """The answer to "may this happen?".

    `allowed` is True only when the action may proceed without a human decision
    now. `outcome` says why not when it is False: a DENY is refused, NEEDS_APPROVAL
    waits for a human, and ALLOW_THEN_NOTIFY proceeds but must be reported
    afterwards. Read the answer through `effective_outcome`: `outcome` itself holds
    only what was set beyond the default for `allowed` and is None otherwise (an
    explicit ALLOW or DENY is stored as None), so a decision built from `allowed`
    and `reason` alone (as `decide` does) is stored, compared, printed and copied
    exactly as in 0.3.0 — including `dataclasses.replace(d, allowed=...)`, which
    re-derives the default instead of tripping over a stale one.

    Invariants: always carries a non-empty reason, `effective_outcome` agrees with
    `allowed`, and a deny or an approval-wait never names a grant; an allow from
    `decide` names the covering grant.
    """

    allowed: bool
    reason: str
    grant_id: str | None = None
    outcome: PolicyOutcome | None = None

    def __post_init__(self) -> None:
        require_text(self.reason, "PolicyDecision.reason")
        if self.outcome is not None:
            if not isinstance(self.outcome, PolicyOutcome):
                raise ValueError("PolicyDecision.outcome must be a PolicyOutcome")
            if (self.outcome in _ALLOWING) != self.allowed:
                raise ValueError("PolicyDecision.outcome must agree with PolicyDecision.allowed")
            if self.outcome is self._default_outcome():
                object.__setattr__(self, "outcome", None)
        if not self.allowed and self.grant_id is not None:
            raise ValueError("a deny does not name a grant")

    def _default_outcome(self) -> PolicyOutcome:
        return PolicyOutcome.ALLOW if self.allowed else PolicyOutcome.DENY

    @property
    def effective_outcome(self) -> PolicyOutcome:
        """What a product must do with this decision."""
        return self.outcome if self.outcome is not None else self._default_outcome()

    @property
    def needs_approval(self) -> bool:
        return self.effective_outcome is PolicyOutcome.NEEDS_APPROVAL

    def __repr__(self) -> str:
        shown = f"allowed={self.allowed!r}, reason={self.reason!r}, grant_id={self.grant_id!r}"
        return f"PolicyDecision({shown})" if self.outcome is None else f"PolicyDecision({shown}, outcome={self.outcome!r})"


def scope_covers(granted: str, requested: str) -> bool:
    """True if `requested` equals `granted` or lies beneath it ("a/b" is beneath "a", "ab" is not)."""
    return requested == granted or requested.startswith(granted.rstrip("/") + "/")


def decide(
    grants: Iterable[Grant],
    *,
    principal_id: str,
    action: str,
    scope: str,
    now: datetime,
    amount: Decimal | None = None,
    currency: str | None = None,
    workspace_owner_of: WorkspaceOwnerOf | None = None,
) -> PolicyDecision:
    """Allow only if one grant covers this exact request right now; otherwise deny with a reason.

    A grant covers a request when principal and action match, the scope is within
    the grant's scope, `now` is inside the validity window, and any amount limit
    holds (a limited grant needs the request to state an amount in its currency).
    A request that differs from what was approved — another action, another scope,
    a larger amount — is simply not covered. The default is deny.

    With `workspace_owner_of` (scope -> current owner id, or None), an OWNER-approved
    grant also stops counting once its approver is no longer the owner of the
    workspace its scope belongs to, e.g. after ownership changed.
    """
    require_utc(now, "now")
    if amount is not None and (not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0):
        return PolicyDecision(allowed=False, reason="amount must be a finite, non-negative Decimal")
    reasons: list[str] = []
    for grant in grants:
        if grant.principal_id != principal_id:
            continue
        reason = _mismatch(grant, action, scope, now, amount, currency, workspace_owner_of)
        if reason is None:
            return PolicyDecision(allowed=True, reason=f"covered by grant {grant.id}", grant_id=grant.id)
        reasons.append(f"grant {grant.id}: {reason}")
    return PolicyDecision(allowed=False, reason="; ".join(reasons) or "no grant for this principal")


def _mismatch(
    grant: Grant,
    action: str,
    scope: str,
    now: datetime,
    amount: Decimal | None,
    currency: str | None,
    workspace_owner_of: WorkspaceOwnerOf | None,
) -> str | None:
    if now < grant.valid_from:
        return "not yet valid"
    if now >= grant.valid_until:
        return "expired"
    if (
        workspace_owner_of is not None
        and grant.approval_kind is ApprovalKind.OWNER
        and workspace_owner_of(grant.scope) != grant.approver.id
    ):
        return f"approver {grant.approver.id} is not the owner of the grant's workspace"
    if action != grant.action:
        return f"covers action {grant.action!r}, not {action!r}"
    if not scope_covers(grant.scope, scope):
        return f"scope {scope!r} is outside {grant.scope!r}"
    if grant.max_amount is not None:
        if amount is None:
            return "request states no amount but the grant is limited"
        if currency != grant.currency:
            return f"limit is in {grant.currency}, request is in {currency}"
        if amount > grant.max_amount:
            return f"amount {amount} is above the granted limit {grant.max_amount}"
    return None
