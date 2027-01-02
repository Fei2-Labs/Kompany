"""Plugin contract — the five ABCs Pro / community packages implement.

Stability promise: every public symbol in this module is part of the
plugin contract and follows the version pinned by
:data:`kompany.plugins.__contract_version__`. Breaking changes bump the
major; additive changes bump the minor; doc-only changes bump the patch.
Plugin authors pin against the major in their ``pyproject.toml``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

# Contract 1.3.0: the judgment seam. The ABC and its value objects live in
# ``kompany.core.judgment`` (Core consumes them there); they are re-exported
# here because a plugin-implementable ABC belongs to the contract surface
# and follows ``__contract_version__``. Core names no judgment vendor —
# see the module docstring for the consent and fail-open rules.
from kompany.core.judgment import (  # noqa: F401 — contract re-export
    BooleanQuestion,
    ChoiceQuestion,
    Judgment,
    JudgmentProvider,
    Question,
    ScoreQuestion,
)

if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Shared value objects
# ---------------------------------------------------------------------------


class NoData(Exception):
    """Contract 1.5.0: a ``python_callable`` step found nothing to work on.

    Raise it with a short reason to end the workflow run at that step. No
    later step runs, so nothing is spent on a model call without input. The
    run is reported with ``status: no_data``: neither completed nor failed.
    Use an ordinary exception when the data exists but cannot be read.
    """


class SideEffect(str, Enum):
    """How invasive is a Tool call.

    Drives ledger / audit / AutonomyGate behavior. The engine refuses to
    auto-execute Tools whose declared ``SideEffect`` exceeds the operator's
    current autonomy tier without explicit approval.
    """

    READ = "read"
    """No state mutation, no external action. Free to invoke."""

    WRITE_LOCAL = "write_local"
    """Mutates local DB / ledger / audit. Logged but auto-approved."""

    EXTERNAL_ACTION = "external_action"
    """Calls an external service (e.g. send Slack message). May be reversible."""

    SPEND = "spend"
    """Costs the operator real money. ALWAYS routed through AutonomyGate."""


class AutonomyTier(str, Enum):
    """Required operator involvement for a Tool call."""

    AUTO = "auto"
    """Engine may invoke without prompting."""

    APPROVAL = "approval"
    """Engine must obtain founder approval before invoking."""

    HUMAN_ONLY = "human_only"
    """Engine may only surface the suggestion; founder must execute manually."""


@dataclass(frozen=True)
class CostEstimate:
    """Pre-execution cost projection for a Tool call.

    All values in USD. ``llm_usd`` covers Kompany-internal LLM spend that
    would happen as part of executing the tool (most Tools don't trigger
    additional LLM calls; leave 0). ``external_usd`` covers money paid to
    the third-party service (e.g. Stripe processing fee, ad spend).
    """

    llm_usd: float = 0.0
    external_usd: float = 0.0
    confidence: float = 1.0
    """0..1 — how confident the plugin is in this estimate."""

    @property
    def total_usd(self) -> float:
        return self.llm_usd + self.external_usd


class OutwardHandle:
    """Narrow facade over ``enqueue_outward`` exposed as ``ToolContext.outward``.

    Contract 1.6.0. A Tool can queue an outward action for the outward lane
    without receiving the engine object. The handle only forwards to
    :func:`kompany.channels.outbox.enqueue_outward`; the lane still resolves
    auto/gated, runs pre-flight, and requires approval as before. ``None``
    when the host has no outward lane, so plugins MUST tolerate ``None``.
    """

    def __init__(self, engine: Any):
        self._engine = engine

    def enqueue(
        self,
        channel: str,
        text: str,
        *,
        payload: dict[str, Any] | None = None,
        action_class: str = "",
        deliverable_class: str = "",
        side_effect: str = "",
        estimated_cost_usd: float = 0.0,
        source: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Queue an outward action and return its queue row.

        ``payload`` is an optional structured dict carried through to the
        ``OutwardExecutor`` (title, media references, per-platform fields).
        While an action with the same ``idempotency_key`` is live,
        re-enqueueing returns the existing row instead of queueing a second
        send.
        """
        from kompany.channels.outbox import enqueue_outward

        return enqueue_outward(
            self._engine,
            channel,
            text,
            payload=payload,
            action_class=action_class,
            deliverable_class=deliverable_class,
            side_effect=side_effect,
            estimated_cost_usd=estimated_cost_usd,
            source=source,
            idempotency_key=idempotency_key,
        )


@dataclass
class ToolContext:
    """Runtime services injected into ``Tool.execute``.

    Plugin authors receive this so a Tool can: read the ledger, write
    audit events, propagate the active run id, look up credentials by
    Integration id. Concrete attribute set is intentionally narrow — add
    fields here when a new contract minor bumps.
    """

    run_id: str
    ledger: Any  # kompany.state.ledger.Ledger
    audit: Any  # kompany.state.audit.AuditLog
    credentials: Any  # kompany.state.credentials.Credentials
    settings: Any  # kompany.config.settings.KompanySettings

    # --- contract 1.1.0 additions (all optional; None when the host does
    # not provide them, e.g. a standalone agentic-loop registry). Plugins
    # MUST tolerate None and degrade rather than crash. ---
    company_id: str | None = None
    """Operating company scope, when the host runs multi-company."""
    project_id: str | None = None
    """Project the call runs under (scopes documents / artifacts)."""
    documents: Any = None  # kompany.state.documents.ProjectDocumentStore
    """Versioned, domain-neutral document store (draft/propose/approve...)."""
    artifacts: Any = None  # kompany.state.artifacts.ArtifactStore
    """Artifact registry + document dependencies for stale-marking."""
    approvals: Any = None  # kompany.state.approvals.ApprovalRequests
    """Existing approval inbox — plugins file gates here, never their own."""
    journal: Any = None  # kompany.state.journal.Journal
    """Append-only decision journal."""
    events: Any = None  # kompany.core.event_hub.EventHub
    """Process-local pub/sub for live UI feeds (``publish(type, payload)``)."""
    outward: Any = None  # kompany.plugins.contract.OutwardHandle
    """Contract 1.6.0: enqueue outward actions (``enqueue(...)``); ``None``
    when the host has no outward lane. Plugins MUST tolerate ``None``."""


# ---------------------------------------------------------------------------
# The 5 plugin ABCs
# ---------------------------------------------------------------------------


class Tool(ABC):
    """A callable action an agent can invoke.

    Thick by design: every Tool declares its ``side_effect``, an
    ``autonomy_tier`` floor, and a cost preview hook so the engine can
    apply cost-visibility discipline (PREVIEW / STREAM / LEDGER) and
    AutonomyGate without the Tool author writing that plumbing.
    """

    name: str = ""
    """Dotted identifier, e.g. ``"stripe.create_invoice"``."""

    description: str = ""
    """LLM-facing description; agents use this to decide whether to call."""

    input_schema: type[BaseModel] | None = None
    output_schema: type[BaseModel] | None = None

    side_effect: SideEffect = SideEffect.READ
    autonomy_tier: AutonomyTier = AutonomyTier.AUTO

    @abstractmethod
    def estimate_cost(self, inputs: BaseModel) -> CostEstimate:
        """Return a pre-execution cost projection for ``inputs``."""

    @abstractmethod
    def execute(self, inputs: BaseModel, ctx: ToolContext) -> BaseModel:
        """Run the tool. Engine has already applied AutonomyGate by here."""


class AgentSoul(ABC):
    """A new role (C-level or subagent) Pro / community packages add.

    Two flavors:

    * **YAML-only (recommended for 80% of cases):** subclass ``AgentSoul``,
      set ``soul_yaml`` to the path of a YAML file describing persona,
      tone, allowed tools, debate behavior. The engine runs it via
      :class:`kompany.agents.soul_agent.SoulAgent` — no extra Python.
    * **Python escape hatch:** override ``run`` to inject custom behavior
      (specialized debate participation, custom tool selection logic,
      etc.).

    MUST add a NEW role identifier — never collide with Core's 11 C-suite
    or 5 subagents. Pro is additive, never replacement.
    """

    role: str = ""
    display_name: str = ""
    tier: str = "c_level"  # "c_level" | "subagent"
    squad: str = ""  # only meaningful for c_level
    soul_yaml: "Path | str | None" = None

    def run(self, *args: Any, **kwargs: Any) -> Any:
        """Default = delegate to SoulAgent (loaded from ``soul_yaml``).

        Subclass and override only if YAML cannot express the behavior.
        Core wires the default path; subclassing is the escape hatch.
        """
        raise NotImplementedError(
            "AgentSoul.run() must be overridden, OR ``soul_yaml`` set "
            "so the engine's SoulAgent runtime can drive this role."
        )


class Workflow(ABC):
    """A multi-step business recipe (e.g. ``14-day-saas-launch``).

    Hybrid shape: top-level orchestration is declarative (YAML step list)
    so the engine can compute cost previews, AutonomyGate decisions,
    audit trails, and evidence-traced debate hooks BEFORE running. Steps
    that need imperative logic point to a Python callable via
    ``python_callables``.
    """

    workflow_id: str = ""
    display_name: str = ""
    yaml_path: "Path | str | None" = None

    python_callables: dict[str, Callable[..., Any]] | None = None
    """Map of ``step_id -> callable`` for YAML steps that need Python."""

    @abstractmethod
    def estimate_cost(self) -> CostEstimate:
        """Sum of all step cost estimates. Engine calls before run."""

    def bind(self, engine: Any) -> None:
        """Boot-time hook (contract 1.1.0) — attach to the running engine.

        Called once per discovered Workflow when the engine initializes.
        The default is a no-op. Override to register approval-gate effects
        (``engine.register_approval_effect``) or revision handlers
        (``engine.register_revision_handler``) for the ``action_type``s
        this workflow files. Must not perform LLM calls, spend, or block;
        exceptions are caught by the engine and surfaced as a plugin-bind
        error so one broken plugin never blocks boot.
        """
        return None


class Integration(ABC):
    """A connector to an external service (Stripe, Polar, Notion, Slack...).

    Pure tool source + credential declaration: Integration declares which
    credentials it needs and which Tools it exposes. No passive state, no
    scheduled tasks (deferred — add via additive minor bump if ever needed).

    The engine prompts the operator to fill declared credentials once;
    they land in :class:`kompany.state.credentials.Credentials` (OS-keychain
    backed) and are injected via :class:`ToolContext`.
    """

    integration_id: str = ""
    display_name: str = ""

    required_credentials: tuple[str, ...] = ()
    """Credential keys this integration needs, e.g. ``("api_key",)``."""

    @abstractmethod
    def tools(self) -> list[Tool]:
        """Return the Tools this Integration exposes to agents."""

    def bind(self, services: ToolContext) -> None:
        """Boot-time hook (contract 1.6.0) — receive engine services once.

        Called exactly once per engine load after discovery, with the same
        :class:`ToolContext` a Tool receives (including ``outward``). The
        default is a no-op, so existing integrations load unchanged. Override
        to keep a plugin-owned store or capture services instead of relying
        on a host module-level ``configure(...)``. Must not perform LLM
        calls, spend, or block; exceptions are caught and audited as
        ``plugin.bind_failed`` so one broken plugin never blocks boot.
        """
        return None


class Template(ABC):
    """A pre-bundled company starter (e.g. ``saas-pro-starter``).

    Extends Core's ``manifest.json`` schema with Pro-specific fields. Bundles
    workflows / souls / integrations by ID (reference, not embed) so a
    single Workflow can be referenced by multiple Templates without
    duplication.

    The engine surfaces Pro Templates in the same onboarding faction-card
    list as Core templates, marked with a Pro badge.
    """

    template_id: str = ""
    display_name: str = ""
    manifest_path: "Path | str | None" = None

    bundled_workflow_ids: tuple[str, ...] = ()
    enabled_pro_soul_ids: tuple[str, ...] = ()
    required_integration_ids: tuple[str, ...] = ()


class OutwardExecutor(ABC):
    """A project-supplied executor that performs an outward action (ADR-0008).

    The engine owns the outward lane, its lease/serialization, the outward
    queue, the per-action-class pre-authorization policy, and the mandatory
    pre-flight quality gates. It does NOT own the concrete way a post / send /
    submit actually reaches a channel — that is a project adapter (e.g. a
    CDP/browser flow into the operating company's own accounts). Such an
    adapter ships an ``OutwardExecutor`` registered through the same
    entry-point loader as the other plugin kinds (group ``kompany.outward``).

    The engine ships NO built-in executor: discovery returns ``[]`` and the
    outward lane parks every action with reason ``no executor`` until a
    project supplies one. That is the safe default, never a silent drop.

    Matching: the lane routes an action to the executor whose
    :attr:`channel` (or :attr:`kind`) matches the action's ``channel`` field.
    """

    kind: str = "outward_executor"
    """Stable identifier for this executor kind (debugging / audit)."""

    executor_id: str = ""
    """Dotted id, e.g. ``"myproject.x_post"``."""

    display_name: str = ""

    channel: str = ""
    """The outward queue ``channel`` this executor handles (e.g. ``"x"``)."""

    @abstractmethod
    def execute(
        self, action: dict[str, Any], ctx: ToolContext | None = None
    ) -> dict[str, Any]:
        """Perform the outward action.

        ``action`` is the outward-queue row dict (``id``, ``channel``,
        ``text``, ``source``, plus the ADR-0008 fields ``action_class`` /
        ``deliverable_class`` / ``side_effect`` / ``estimated_cost_usd``)
        and, since contract 1.6.0, ``payload`` — the decoded structured
        payload queued by the caller, or ``None`` for plain-text actions.
        The engine has ALREADY resolved the action to ``auto`` and passed
        every pre-flight gate by the time this is called.

        Contract 1.6.0: the lane passes the ToolContext as a second argument
        when the executor accepts it (``execute(self, action, ctx)``); an
        existing one-argument ``execute(self, action)`` keeps working
        unchanged. Use ``ctx.credentials`` / ``ctx.documents`` / friends to
        resolve credentials or record results without global state.

        Returns a result dict with:

        * ``ok`` (bool) — did the outward action succeed,
        * ``detail`` (str) — human-readable outcome / error,
        * ``external_ref`` (str | None) — the external id of the posted /
          sent artifact, when the channel returns one.
        """
