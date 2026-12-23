"""HarnessRunner protocol — the contract every loop vehicle implements.

The protocol and its value types moved to ``fei2_agent_core.harness.protocol``
(ADR-0012), where they are stdlib dataclasses (the core has no dependencies).
Kompany keeps pydantic validation at its own boundary: the four value types below
are pydantic dataclasses subclassing the core's, so what Kompany constructs is
validated and raises ``pydantic.ValidationError`` as before. The runners in the
core return plain core instances, so consumers read attributes and never test
``isinstance`` against these subclasses.

Egress harness layer: a harness CLI (claude / codex / opencode) acts as
Kompany's execution backend for agent tasks. Vehicle adapters are an
internal implementation detail — the founder picks a ModelSource, never a
runner (PRD D1).
"""

from __future__ import annotations

from fei2_agent_core.harness import protocol as _core
from fei2_agent_core.harness.protocol import EventCallback, EventKind, HarnessRunner
from pydantic.dataclasses import dataclass

__all__ = [
    "EventCallback",
    "EventKind",
    "HandoffBrief",
    "HarnessCaps",
    "HarnessEvent",
    "HarnessResult",
    "HarnessRunner",
]


@dataclass(frozen=True, kw_only=True)
class HarnessCaps(_core.HarnessCaps):
    pass


@dataclass(frozen=True, kw_only=True)
class HarnessEvent(_core.HarnessEvent):
    pass


@dataclass(frozen=True, kw_only=True)
class HarnessResult(_core.HarnessResult):
    pass


@dataclass(frozen=True, kw_only=True)
class HandoffBrief(_core.HandoffBrief):
    pass
