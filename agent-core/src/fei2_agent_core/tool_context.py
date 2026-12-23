"""The context a tool receives in any host: who runs it and the core seams it may use."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence, runtime_checkable

from .cost import CostSink
from .memory import MemoryStore
from .policy import Grant


@runtime_checkable
class ToolContext(Protocol):
    """What a tool in any host may rely on.

    A host's own context type satisfies this structurally — it needs the same
    attributes, not a shared base class, so a product can keep its context's
    constructor and fields exactly as they are. Every seam is optional: a host
    that provides none returns `None` (or no grants), and a tool must degrade
    rather than fail.
    """

    @property
    def run_id(self) -> str:
        """The run this call belongs to."""

    @property
    def workspace_id(self) -> str | None:
        """The workspace (company, team) the call runs in."""

    @property
    def project_id(self) -> str | None:
        """The project the call runs under."""

    @property
    def cost_sink(self) -> CostSink | None:
        """Where the tool reports what it spent."""

    @property
    def memory(self) -> MemoryStore | None:
        """The scoped memory the tool may read and write."""

    @property
    def grants(self) -> Sequence[Grant]:
        """The grants in force for this run, to pass to `decide`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class BasicToolContext:
    """A plain `ToolContext` for hosts that have no context type of their own."""

    run_id: str
    workspace_id: str | None = None
    project_id: str | None = None
    cost_sink: CostSink | None = None
    memory: MemoryStore | None = None
    grants: Sequence[Grant] = ()
