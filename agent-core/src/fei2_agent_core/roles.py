"""RoleSpec and Seat: what a role is, and who fills it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ._validation import require_text
from .principal import Principal


@dataclass(frozen=True, slots=True, kw_only=True)
class RoleSpec:
    """A role definition, independent of who fills it.

    Invariant: `id` and `title` are non-empty. Soul/prompt content stays in the
    product; `mission` is the one-line statement of what the role is for.
    """

    id: str
    title: str
    mission: str = ""

    def __post_init__(self) -> None:
        require_text(self.id, "RoleSpec.id")
        require_text(self.title, "RoleSpec.title")


class SeatKind(StrEnum):
    NATIVE = "native"  # executed by the product's own LLM harness
    EXTERNAL = "external"  # a third-party agent or bot
    HUMAN = "human"


@dataclass(frozen=True, slots=True, kw_only=True)
class Seat:
    """Binds a role to the actor that fills it.

    Invariant: a HUMAN seat is held by a human principal; NATIVE and EXTERNAL
    seats are held by a non-human principal. A native and an external agent are
    otherwise treated identically by every rule in this package.
    """

    id: str
    role_id: str
    kind: SeatKind
    principal: Principal

    def __post_init__(self) -> None:
        require_text(self.id, "Seat.id")
        require_text(self.role_id, "Seat.role_id")
        if not isinstance(self.kind, SeatKind):
            raise ValueError("Seat.kind must be a SeatKind")
        if not isinstance(self.principal, Principal):
            raise ValueError("Seat.principal must be a Principal")
        if (self.kind is SeatKind.HUMAN) != self.principal.kind.is_human:
            raise ValueError("a HUMAN seat needs a human principal, any other seat a non-human one")
