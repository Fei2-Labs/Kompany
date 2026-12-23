"""fei2-agent-core: shared agent-harness contracts.

Pure data models, protocols, rules and in-memory reference implementations, plus a
contract test kit in `fei2_agent_core.testing`. Standard library only.
See https://github.com/Fei2-Labs/Kompany/issues/167 and docs/adr/0012-shared-agent-core.md.
"""

from .approval import ApprovalThresholds, RiskTier, decide_approval
from .cost import CostEvent, CostSink, InMemoryCostSink
from .evidence import EvidenceEvent, EvidenceOutcome, MetricPolicy, MetricResult, MetricStatus
from .executor import ExecutorAdapter, InMemoryExecutor, run_claimed
from .memory import (
    InMemoryMemoryStore,
    MemoryRecord,
    MemoryScope,
    MemoryStore,
    Provenance,
    ScopeKind,
    Visibility,
)
from .origin import ApprovalRefused, Origin, owner_approval_decision, owner_grant_from_origin
from .policy import ApprovalKind, Grant, PolicyDecision, PolicyOutcome, WorkspaceOwnerOf, decide, scope_covers
from .principal import Principal, PrincipalKind
from .roles import RoleSpec, Seat, SeatKind
from .tool_context import BasicToolContext, ToolContext
from .work import (
    Claim,
    ClaimResult,
    InMemoryWorkStore,
    Receipt,
    ReceiptOutcome,
    ReceiptRejected,
    WorkItem,
    WorkStore,
)

__version__ = "0.4.0"

__all__ = [
    "ApprovalKind",
    "ApprovalRefused",
    "ApprovalThresholds",
    "BasicToolContext",
    "Claim",
    "ClaimResult",
    "CostEvent",
    "CostSink",
    "EvidenceEvent",
    "EvidenceOutcome",
    "ExecutorAdapter",
    "Grant",
    "InMemoryCostSink",
    "InMemoryExecutor",
    "InMemoryMemoryStore",
    "InMemoryWorkStore",
    "MemoryRecord",
    "MemoryScope",
    "MemoryStore",
    "MetricPolicy",
    "MetricResult",
    "MetricStatus",
    "Origin",
    "PolicyDecision",
    "PolicyOutcome",
    "Principal",
    "PrincipalKind",
    "Provenance",
    "Receipt",
    "ReceiptOutcome",
    "ReceiptRejected",
    "RiskTier",
    "RoleSpec",
    "ScopeKind",
    "Seat",
    "SeatKind",
    "ToolContext",
    "Visibility",
    "WorkItem",
    "WorkStore",
    "WorkspaceOwnerOf",
    "decide",
    "decide_approval",
    "owner_approval_decision",
    "owner_grant_from_origin",
    "run_claimed",
    "scope_covers",
]
