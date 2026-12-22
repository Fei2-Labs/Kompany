"""Origin: the relay chain of a message, and why a relay can never approve as the owner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ._validation import require_text, require_utc
from .policy import ApprovalKind, Grant, PolicyDecision, WorkspaceOwnerOf
from .principal import Principal, PrincipalKind


@dataclass(frozen=True, slots=True, kw_only=True)
class Origin:
    """Where a message came from: its author, then every relayer in order.

    Invariant: the author is the verified speaker; relayers only forwarded the
    words and never become the author. A message with any relayer is "relayed".
    """

    message_id: str
    author: Principal
    received_at: datetime
    relayers: tuple[Principal, ...] = ()

    def __post_init__(self) -> None:
        require_text(self.message_id, "Origin.message_id")
        require_utc(self.received_at, "Origin.received_at")
        if not isinstance(self.author, Principal):
            raise ValueError("Origin.author must be a Principal")
        if not isinstance(self.relayers, tuple) or not all(isinstance(p, Principal) for p in self.relayers):
            raise ValueError("Origin.relayers must be a tuple of Principals")

    @property
    def is_relayed(self) -> bool:
        return bool(self.relayers)

    @property
    def chain(self) -> tuple[Principal, ...]:
        return (self.author, *self.relayers)


class ApprovalRefused(ValueError):
    """A message cannot produce the requested approval; `decision` says why."""

    def __init__(self, decision: PolicyDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


def owner_approval_decision(origin: Origin, *, scope: str, workspace_owner_of: WorkspaceOwnerOf) -> PolicyDecision:
    """Allow an owner approval only for a direct message from the owner of `scope`'s workspace.

    A relayed message never qualifies, whoever authored it and whoever relayed it:
    the relay is not the owner, and the owner cannot be impersonated by forwarding.
    Being an owner is not enough: the author must be the owner of the workspace the
    scope belongs to, as resolved by `workspace_owner_of` (unknown scope: refused).
    """
    if origin.is_relayed:
        names = ", ".join(p.id for p in origin.relayers)
        return PolicyDecision(
            allowed=False, reason=f"message from {origin.author.id} was relayed by {names}; relays are not owner approval"
        )
    if origin.author.kind is not PrincipalKind.OWNER:
        return PolicyDecision(allowed=False, reason=f"author {origin.author.id} is not the owner")
    owner_id = workspace_owner_of(scope)
    if owner_id is None:
        return PolicyDecision(allowed=False, reason=f"no workspace owner is known for scope {scope!r}")
    if owner_id != origin.author.id:
        return PolicyDecision(
            allowed=False, reason=f"author {origin.author.id} is not the owner of the workspace for scope {scope!r}"
        )
    return PolicyDecision(allowed=True, reason="direct message from the workspace owner")


def owner_grant_from_origin(
    origin: Origin,
    *,
    grant_id: str,
    principal_id: str,
    action: str,
    scope: str,
    valid_from: datetime,
    valid_until: datetime,
    idempotency_key: str,
    workspace_owner_of: WorkspaceOwnerOf,
    max_amount: Decimal | None = None,
    currency: str | None = None,
) -> Grant:
    """Build an OWNER-approved grant from a message, or raise `ApprovalRefused`.

    The only sanctioned way to turn a message into an owner approval; the grant is
    bound to the workspace owner who sent it.
    """
    decision = owner_approval_decision(origin, scope=scope, workspace_owner_of=workspace_owner_of)
    if not decision.allowed:
        raise ApprovalRefused(decision)
    return Grant(
        id=grant_id,
        principal_id=principal_id,
        action=action,
        scope=scope,
        valid_from=valid_from,
        valid_until=valid_until,
        approver=origin.author,
        approval_kind=ApprovalKind.OWNER,
        basis=origin.message_id,
        idempotency_key=idempotency_key,
        max_amount=max_amount,
        currency=currency,
        workspace_owner_id=origin.author.id,
    )
