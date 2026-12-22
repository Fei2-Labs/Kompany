"""Principal: a verified actor."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ._validation import require_text


class PrincipalKind(StrEnum):
    OWNER = "owner"  # the workspace owner (a human)
    MEMBER = "member"  # any other human
    AGENT = "agent"  # a native or external agent
    SERVICE = "service"  # automation: bots, schedulers, policy engines

    @property
    def is_human(self) -> bool:
        return self in (PrincipalKind.OWNER, PrincipalKind.MEMBER)


@dataclass(frozen=True, slots=True, kw_only=True)
class Principal:
    """A verified actor.

    Invariant: a Principal exists only after the product has authenticated the
    actor; `verified_via` records how (e.g. "session", "webhook-hmac") and is
    never empty. Only a `PrincipalKind.OWNER` principal can be an owner approver.
    """

    id: str
    kind: PrincipalKind
    verified_via: str

    def __post_init__(self) -> None:
        require_text(self.id, "Principal.id")
        require_text(self.verified_via, "Principal.verified_via")
        if not isinstance(self.kind, PrincipalKind):
            raise ValueError("Principal.kind must be a PrincipalKind")
