"""HarnessRunner protocol — the contract every loop vehicle implements.

A harness CLI (claude / codex / opencode) acts as a product's execution backend for
agent tasks: the product picks a model source, never a runner. The API is
synchronous. Streaming happens through the ``on_event`` callback, invoked from the
subprocess stdout reader as normalized :class:`HarnessEvent` objects.

The value types are frozen, keyword-only stdlib dataclasses (this package has no
runtime dependencies); ``HarnessEvent`` validates its ``kind`` on construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, get_args, runtime_checkable

EventKind = Literal[
    "session_started",
    "turn",
    "tool_use",
    "text",
    "cost_delta",
    "permission_denied",
    "completed",
    "failed",
]
EVENT_KINDS: frozenset[str] = frozenset(get_args(EventKind))


@dataclass(frozen=True, kw_only=True)
class HarnessCaps:
    """Per-run caps assigned at task decomposition time.

    ``extra_cli_args`` carries vehicle-specific flags injected by the executor —
    e.g. the claude vehicle's ``--permission-prompt-tool`` approval routing.
    Vehicles that don't understand the args simply ignore the field.
    """

    budget_cap_usd: float | None = None
    max_turns: int = 50
    extra_cli_args: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class HarnessEvent:
    """One normalized stream event, vehicle-agnostic.

    ``raw`` optionally carries the vehicle's original event for consumers
    that need passthrough fidelity (debugging, transcripts).
    """

    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"HarnessEvent.kind must be one of {sorted(EVENT_KINDS)}, got {self.kind!r}")


@dataclass(frozen=True, kw_only=True)
class HarnessResult:
    """Final outcome of one harness session run.

    ``cost_usd`` is the vehicle-reported authoritative spend; ``None``
    means non-authoritative (e.g. the run was killed before the final
    result event — killing forfeits ``total_cost_usd``).
    ``cost_is_estimate`` flags token-only vehicles (codex) whose USD is
    computed from a pricing table, never backend-reported — a ledger
    must not book it as authoritative.
    ``cost_already_recorded`` means the runner's individual LLM calls already
    booked this aggregate cost, so the outer executor must not book it again.
    ``permission_denials`` must surface every denied tool call — a run can
    exit 0 with blocked work.
    """

    final_text: str = ""
    session_id: str | None = None
    files_changed: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    cost_is_estimate: bool = False
    cost_already_recorded: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    permission_denials: list[dict[str, Any]] = field(default_factory=list)
    exit_status: str = "success"
    error: str | None = None


@dataclass(frozen=True, kw_only=True)
class HandoffBrief:
    """Normalized progress brief for cross-vehicle portability."""

    done: str
    stuck: str
    next_steps: str
    session_id: str | None = None
    vehicle: str


EventCallback = Callable[[HarnessEvent], None]


@runtime_checkable
class HarnessRunner(Protocol):
    """Contract for loop vehicles (claude_code, codex, opencode, native)."""

    @property
    def vehicle_name(self) -> str:
        """Stable identifier for this vehicle (engine-internal, never UI)."""
        ...

    def start(
        self,
        prompt: str,
        workspace: Path,
        caps: HarnessCaps,
        on_event: EventCallback | None = None,
    ) -> HarnessResult:
        """Run a new agentic session in ``workspace`` under ``caps``."""
        ...

    def resume(
        self,
        session_id: str,
        prompt: str,
        workspace: Path,
        caps: HarnessCaps,
        on_event: EventCallback | None = None,
    ) -> HarnessResult:
        """Continue a previous session identified by ``session_id``."""
        ...

    def handoff(self, result: HarnessResult) -> HandoffBrief:
        """Assemble a portability brief from a finished run (non-LLM)."""
        ...
