"""KompanyEngine — the single entry point for all interfaces."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from kompany.agents.registry import AgentRegistry
from kompany.config.settings import KompanySettings
from kompany.core.answer_context import compose_answer_context
from kompany.core.autonomy import AutonomyGate
from kompany.core.directive import (
    Directive,
    DirectiveResult,
    DirectiveStatus,
    DirectiveType,
)
from kompany.core.event_hub import get_event_hub
from kompany.core.credential_broker import (
    CredentialBrokerClient,
    HttpCredentialBroker,
    UnavailableCredentialBroker,
)
from kompany.core.release_info import check_deployment_drift
from kompany.core.run_context import current_run_id, run_scope
from kompany.core.subscription_fee import book_subscription_fee_if_due
from kompany.core.anima import Anima
from kompany.core.ticker import Ticker
from kompany.core.watchdog import LLMUnavailable, Watchdog
from kompany.llm.client import LLMClient
from kompany.llm.cost_tracker import CostTracker
from kompany.notifications import build_notifier
from kompany.remote import RemoteCommandRequest, RemoteCommandResult, parse_remote_text
from kompany.state.agent_status import AgentStatusStore
from kompany.state.approvals import ApprovalRequests
from kompany.state.artifacts import ArtifactStore
from kompany.state.artifact_proposals import ArtifactProposalStore
from kompany.state.extensions import ExtensionStore
from kompany.state.audit import AuditLog
from kompany.state.checkpoints import CheckpointStore
from kompany.state.conversation import ConversationStore
from kompany.state.credentials import (
    ALLOWED_CREDENTIALS,
    CredentialDoesNotOpen,
    CLOSED_LOGIN_TEXT,
    CredentialVaultStore,
    closed_token,
)
from kompany.state.database import Database
from kompany.state.documents import ProjectDocumentStore
from kompany.state.journal import Journal
from kompany.state.ledger import Ledger
from kompany.state.models import (
    CLevelReview,
    CompanySnapshot,
    Decision,
    ApprovalRequest,
    ApprovalStatus,
    CEOApprovalPacket,
    COOExecutionPlan,
    DecisionChainPacket,
    DecisionSynthesis,
    DeliveryPackage,
    ExecutionReport,
    HeartbeatReport,
    NotificationEvent,
    ObservabilitySnapshot,
    RPGCharacter,
    RPGOfficeRoom,
    Reflection,
    Retrospective,
    FinancialEvaluation,
    LedgerCategory,
    Project,
    ProjectStatus,
    ProjectType,
    RevenueProposal,
    SESSION_TERMINAL_STATUSES,
    SessionStatus,
)
from kompany.state.backup import BackupManager
from kompany.state.debates import Debates
from kompany.state.episodes import Episodes
from kompany.state.health_events import HealthEvents
from kompany.state.projects import Projects
from kompany.state.delegations import DelegationStore
from kompany.state.memory import AgentMemory
from kompany.state.skills import SkillStore
from kompany.state.daemon_ticks import DaemonTickStore
from kompany.state.intake_queue import IntakeQueueStore
from kompany.core.lane_registry import LaneRegistry
from kompany.core.lane_dispatcher import LaneDispatcher
from kompany.core.outward_lane import OutwardLane
from kompany.state.self_update_proposals import SelfUpdateProposalStore
from kompany.state.runtime import RuntimeStateStore
from kompany.state.remote_replay import RemoteReplayStore
from kompany.state.shadow_costs import ShadowCostStore
from kompany.state.glossary import (
    CompanyGlossary,
    GlossaryEntry,
    GlossaryService,
    load_from_config as load_glossary_from_config,
)
from kompany.state.targets import (
    CompanyTargets,
    TargetsBundle,
    compose_summary as compose_targets_summary,
    get_bundle as get_targets_bundle,
    get_state as get_targets_state,
    get_targets as get_company_targets,
    set_review_thread_id as set_targets_review_thread_id,
    set_targets as set_company_targets,
)
from kompany.state.ui_preferences import (
    UIPreferences,
    get_preferences as get_ui_preferences,
    set_preferences as set_ui_preferences,
)
from kompany.state.templates import (
    Templates,
    TemplateAlreadyApplied,
    TemplateNotFound,
)
from kompany.state.outward_policies import OutwardActionPolicyStore
from kompany.state.tool_authorization import ToolAuthorizationStore


from kompany.core.directive_proposal import DirectiveProposalMixin
from kompany.core.target_review import TargetReviewMixin

from kompany.core.engine_parts import (
    AgenticChatMixin,
    SkillCrystallizationMixin,
    CompanyLifecycleMixin,
    ProjectExecutionMixin,
    LearningMixin,
    DistillationMixin,
    EngineOpsMixin,
    RuntimeOpsMixin,
    ObservabilityMixin,
    FounderSurfacesMixin,
    DirectiveProcessingMixin,
    ChannelRoutingMixin,
    CredentialBrokerMixin,
    ChannelActionsMixin,
    ApprovalsMixin,
    GovernanceMixin,
    DirectiveHandlersMixin,
    WorkflowsMixin,
    ExtensionsMixin,
    ArtifactEvolutionMixin,
    UpdateMixin,
)

log = logging.getLogger(__name__)


class EngineStopIncomplete(RuntimeError):
    """One or more background workers did not stop (each one was tried)."""


class KompanyEngine(
    UpdateMixin,
    ArtifactEvolutionMixin,
    ExtensionsMixin,
    AgenticChatMixin,
    SkillCrystallizationMixin,
    CompanyLifecycleMixin,
    ProjectExecutionMixin,
    LearningMixin,
    DistillationMixin,
    EngineOpsMixin,
    RuntimeOpsMixin,
    ObservabilityMixin,
    FounderSurfacesMixin,
    DirectiveProcessingMixin,
    ChannelRoutingMixin,
    CredentialBrokerMixin,
    ChannelActionsMixin,
    ApprovalsMixin,
    GovernanceMixin,
    DirectiveHandlersMixin,
    WorkflowsMixin,
    TargetReviewMixin,
    DirectiveProposalMixin,
):
    """Core engine. All interfaces (CLI, API, MCP, SDK) call this."""

    def __init__(self, config_path: str | None = None):
        # Remembered so ModelSource settings mutations persist to the
        # same YAML this engine was loaded from (model_source_ops).
        self._config_path = config_path
        self.settings = KompanySettings.load(config_path)
        from kompany.core.data_folder import create_data_folder

        create_data_folder(self.settings.data_dir)  # a new folder: owner only
        # Open the database only while no restore of this data folder runs in
        # this process, and remember which restore count it was opened at
        # (core/data_folder.py). In the thread that runs a restore, opening is
        # refused at once: the lock would let it in.
        from kompany.core.approval_identity import RESTORE_RUNNING_TEXT, RestoreRunning
        from kompany.core.data_folder import data_folder

        folder = data_folder(self.settings.data_dir)
        if folder.restore_running_here():
            raise RestoreRunning(RESTORE_RUNNING_TEXT)
        from kompany.core.restart_needed import clear_stale
        from kompany.core.restore_cli import check_mark_at_start

        clear_stale(self.settings.data_dir)  # a mark of a process that is gone means nothing
        # A restore that was cut off is settled before the database is opened.
        settled = check_mark_at_start(self.settings.data_dir)
        if settled:
            import logging

            logging.getLogger(__name__).warning("Restore check at start: %s", settled)
        with folder.lock:
            self.db = Database(self.settings.data_dir)
            self._restore_generation = folder.restores
            self._folder = folder
        self.ledger = Ledger(self.db)
        self.journal = Journal(self.db)
        self.projects = Projects(self.db)
        self.delegations = DelegationStore(self.db, self.projects)
        self.memory = AgentMemory(self.db)
        self.skills = SkillStore(self.db)
        self.audit = AuditLog(self.db)
        self.debates = Debates(self.db)
        self.episodes = Episodes(self.db)
        self.health_events = HealthEvents(self.db)
        self.approvals = ApprovalRequests(self.db)
        try:
            # Packets approved before the run-once claim existed get their
            # claim from the audit or project rows (core/executed_approvals.py).
            from kompany.core.executed_approvals import mark_legacy_executions

            mark_legacy_executions(self)
        except Exception:  # noqa: BLE001 — execution re-checks each card before it runs
            import logging

            logging.getLogger(__name__).exception("could not mark packets from before the run-once claim")
        # Generic versioned documents + artifacts (contract 1.1.0). Plugins
        # scope by namespace; Core never interprets the content.
        self.documents = ProjectDocumentStore(self.db)
        self.artifacts = ArtifactStore(self.db)
        # Customer extension layer (07-24 four-layer): own tables, own dir.
        self.extensions = ExtensionStore(self.db)
        self.artifact_proposals = ArtifactProposalStore(self.db)
        self.channel = ConversationStore(self.db)
        self.agent_status = AgentStatusStore(self.db)
        self.checkpoints = CheckpointStore(self.db)
        self.runtime = RuntimeStateStore(self.db)
        self.remote_replay = RemoteReplayStore(self.db)
        # Resolve the vault key BEFORE constructing the store so the
        # credential decrypt path works on first call. Without this,
        # Tauri sidecar (which doesn't get KOMPANY_VAULT_KEY in env)
        # boots with vault_key="" → _apply_vault_credentials silently
        # no-ops → custom_api_key + custom_base_url stay empty on every
        # subsequent engine instance → LLMClient routes via model-name
        # prefix (gpt-5.5 → openai.com) and the custom-provider key
        # 401s. Keychain lookup carries the key across sidecar restarts.
        self._open_vault_key()
        self._note_login_on_this_computer()
        self.credentials = CredentialVaultStore(self.db, self.settings.vault_key)
        broker_backend = (
            HttpCredentialBroker(
                self.settings.credential_broker_endpoint,
                auth_token=self.settings.credential_broker_token,
                timeout_seconds=(
                    self.settings.credential_broker_timeout_seconds
                ),
            )
            if self.settings.credential_broker_endpoint
            else UnavailableCredentialBroker()
        )
        self.credential_broker = CredentialBrokerClient(broker_backend)
        env_dashboard_token = getattr(self.settings, "web_dashboard_token", "") or ""
        self._apply_vault_credentials()
        self._apply_dashboard_token_order(env_dashboard_token)
        if getattr(self.settings, "web_dashboard_token", ""):
            # Remember that a login exists (also one kept in the vault), so
            # losing the token later does not turn local approval back on.
            self.remember_dashboard_token()
        self.tool_authorization = ToolAuthorizationStore(self.db)
        self.outward_policies = OutwardActionPolicyStore(self.db)
        self.templates = Templates(
            db=self.db,
            ledger=self.ledger,
            projects=self.projects,
            audit=self.audit,
        )
        self.glossary = GlossaryService(self.db)
        self.backups = BackupManager(self.settings.data_dir)
        self.backups.key_fingerprint = self._vault_key_fingerprint
        # STREAM layer of the cost visibility discipline: every LLM
        # cost recording fans out a ``llm.spend`` SSE event so the web
        # UI's dashboard chip / live cost meter stays in sync without
        # polling. See ``05-19-cost-visibility-discipline``.
        # ``settings`` + ``shadow_costs`` carry the billing_mode rules
        # (06-11-harness-execution-leg D2): subscription-billed calls
        # book shadow value instead of a real expense.
        self.shadow_costs = ShadowCostStore(self.db)
        self.cost_tracker = CostTracker(
            self.ledger,
            event_hub=get_event_hub(),
            settings=self.settings,
            shadow_costs=self.shadow_costs,
        )
        self.autonomy = AutonomyGate()

        # Stage C: did this data dir last run a GitHub release, and is the
        # code now something else? One deduped health event while drifted.
        try:
            self.deployment_drift = check_deployment_drift(
                self.health_events, self.audit, self.settings.data_dir
            )
        except Exception:  # noqa: BLE001 — identity is advisory, never blocks boot
            self.deployment_drift = {"drift": False}
        # Customer extensions: Core compatibility sweep (effects bind below,
        # once the approval-effect registry exists).
        try:
            self.extensions_compat = self.extensions_compat_check()
        except Exception:  # noqa: BLE001 — advisory, never blocks boot
            self.extensions_compat = {"blocked": [], "unblocked": []}
        # Resilience watchdog: silent-run + stranded-task supervisor.
        # Defaults live in code; ``company_config`` overrides take effect
        # at engine construction time.
        self.watchdog = Watchdog(
            health_events=self.health_events,
            projects=self.projects,
            audit=self.audit,
            scan_interval_seconds=self._get_int_config(
                "stranded_scan_interval_seconds", default=60
            ),
            stale_threshold_seconds=self._get_int_config(
                "task_stale_threshold_seconds", default=600
            ),
            approvals=self.approvals,
            # Wire the runway provider so each scanner tick can compare
            # projected burn against the agreed targets. Wrapped in a
            # try/except so a transient ledger error never breaks the
            # tick — see ``Watchdog._scan_runway`` for the contract.
            runway_provider=self._runway_snapshot,
            agent_status=self.agent_status,
            max_stranded_retries=self._get_int_config("task_max_stranded_retries", default=2),
        )

        # Daemon tick loop (06-12-daemon-tick-loop PR1): the autonomous
        # heartbeat that advances work with no founder session open.
        # Tick logic lives in core/ticker.py (engine.py is over the cap).
        self.daemon_ticks = DaemonTickStore(self.db)
        # Concurrent resilient runtime (ADR-0005): intake queue (dev-inbox),
        # lane registry (own-lease, no double-run), and the dispatcher the
        # ticker delegates ``advance`` to. ``ensure_default`` seeds a single
        # ``main`` lane so behaviour stays identical to the pre-lane ticker.
        self.intake_queue = IntakeQueueStore(self.db)
        self.lane_registry = LaneRegistry(self.db)
        self.lane_registry.ensure_default()
        self.lane_dispatcher = LaneDispatcher(
            engine=self,
            registry=self.lane_registry,
            intake=self.intake_queue,
        )
        # Outward-execution lane (ADR-0008 Step 4): drains the outward queue,
        # resolves auto/gated, runs pre-flight, then executes via a
        # project-supplied OutwardExecutor or PARKS for `kompany approve`. The
        # engine ships NO executor; ``outward_executors`` discovers [] until a
        # project installs one. Empty queue ⇒ dispatch_once is a no-op.
        try:
            from kompany.plugins.loader import registered as _registered

            self.outward_executors = _registered("outward_executor")
        except Exception:  # noqa: BLE001 — a broken plugin scan must not block boot
            self.outward_executors = []
        # Judgment providers (ADR-0010/0011): cached at boot for the same
        # reason as the executors above — ``_auto_approve_eligible`` runs on
        # every proposed action and must not pay an entry-point scan each
        # time. Core ships none, so this is [] until a plugin is installed.
        try:
            from kompany.plugins.loader import registered as _registered

            # Kind literal, like the neighbours above — importing
            # ``JUDGMENT_PLUGIN_KIND`` here would make engine.py a consumer
            # of the seam, which the ADR-0010 guard test deliberately blocks.
            self.judgment_providers = _registered("judgment")
        except Exception:  # noqa: BLE001 — broken scan must not block boot
            self.judgment_providers = []
        self.outward_lane = OutwardLane(
            engine=self, registry=self.lane_registry
        )
        self.self_update_proposals = SelfUpdateProposalStore(self.db)
        self.ticker = Ticker(
            engine=self,
            ticks=self.daemon_ticks,
            tick_interval_seconds=self.settings.tick_interval_seconds,
            auto_execute=self.settings.daemon_auto_execute,
        )
        # ADR-0008 Step 4: the outward lane runs as a ticker action so the
        # daemon acts outward unattended. No-op on an empty queue; honours
        # suspend via its own runtime gate.
        self.ticker.actions.append(
            ("outward", self.outward_lane.dispatch_once)
        )
        # One-button update (Stage C step 9): periodic release check; in
        # automatic_when_idle mode the ticker also applies it when idle.
        try:
            row = self.db.execute("SELECT value FROM company_config WHERE key = 'update_mode'").fetchone()
            if row and row["value"] in ("manual", "automatic_when_idle"):
                self.settings.update_mode = row["value"]
        except Exception:  # noqa: BLE001
            pass
        from kompany.core.updater.pipeline import tick_action as _update_tick

        self.ticker.actions.append(("update", lambda: _update_tick(self)))
        # Autopilot (09-26-autopilot-reports): auto distillation, auto
        # evolution proposals, periodic founder reports. See core/autopilot.py.
        from kompany.core.autopilot import install as _install_autopilot

        _install_autopilot(self)

        # Anima persona layer (06-12-anima-persona): emotion + diary tick
        # intents appended to the ticker's actions list (PRD D4 — the
        # suspend gate already precedes every action). Logic lives in
        # core/anima.py (engine.py is over the cap). The provisional
        # glossary term is seeded idempotently (one cheap read when it
        # already exists, PRD D1).
        self.anima: Anima | None = None
        if self.settings.anima_enabled:
            self.anima = Anima(self)
            self.ticker.actions.append(
                ("anima_emotion", self.anima.emotion_tick)
            )
            if self.settings.anima_diary_enabled:
                self.ticker.actions.append(
                    ("anima_diary", self.anima.diary_tick)
                )
            try:
                self.anima.ensure_glossary_entry()
            except Exception:  # noqa: BLE001 — glossary seed must never block boot
                pass

        # Bidirectional channels (06-12-channels). Telegram worker starts
        # with the engine's background workers iff a bot token is set
        # (PRD D2); email-in piggybacks on the ticker cadence (PRD D4) so
        # the daemon needs no extra worker. Logic lives in channels/
        # (engine.py is over the cap).
        self.telegram_worker = None
        if self.settings.telegram_bot_token:
            from kompany.channels.telegram import TelegramWorker

            self.telegram_worker = TelegramWorker(engine=self)
        self.email_poller = None
        if self.settings.email_imap_host and self.settings.email_imap_user:
            from kompany.channels.email_in import ImapPoller

            self.email_poller = ImapPoller(engine=self)
            self.ticker.actions.append(
                ("email_poll", self.email_poller.tick_action)
            )

        # OAuth-subscription token sink (06-16-agentic-chat-engine P3).
        # Backed by the same encrypted credential vault; threaded into the
        # LLMClient so ``chatgpt-oauth:*`` calls authenticate with the
        # stored (auto-refreshed) bearer token. `kompany auth openai`
        # populates it; absent a login the provider path raises a clear
        # "run kompany auth openai" error.
        from kompany.llm.oauth import OAuthTokenStore

        self.oauth_token_store = OAuthTokenStore(self.credentials)
        self.llm = LLMClient(
            settings=self.settings,
            cost_tracker=self.cost_tracker,
            provider_error_handler=self._handle_provider_error,
            audit_log=self.audit,
            watchdog=self.watchdog,
            silent_timeout_seconds=self._get_int_config(
                "llm_silent_timeout_seconds", default=90
            ),
            # ADR-0005: a lane-worker must survive a single-model outage.
            fallback_models=self.settings.fallback_model_pool(),
            oauth_token_store=self.oauth_token_store,
        )
        self.registry = AgentRegistry(
            self.llm, self.settings, self.ledger, self.projects
        )

        # Revision-handler registry. Keyed by ``ApprovalRequest.action_type``;
        # each handler receives ``(original_approval, hint_text)`` and must
        # return a freshly persisted ``ApprovalRequest`` whose
        # ``predecessor_id`` points back at the original. Action types
        # without a registered handler fall through to
        # ``_default_revision_handler`` (see below) so the player flow never
        # dead-ends. Registered here so callers can swap in
        # caller-specific LLM-driven re-plan paths in a later task.
        self._revision_handlers: dict[
            str,
            Callable[[ApprovalRequest, str], ApprovalRequest],
        ] = {}
        # Pluggable post-resolve effects keyed by ``action_type`` (contract
        # 1.1.0). Workflow plugins register their approval gates here from
        # ``Workflow.bind``; consulted before the built-in effect chain.
        self._approval_effects: dict[str, tuple[Callable | None, Callable | None]] = {}
        self._bind_extension_effects()  # extension_activate approve/reject (07-24)
        # The target_feasibility action_type uses a dedicated revision
        # handler so a founder counter-proposal carries the parsed numbers
        # forward into the successor approval (not just a hint string).
        self.register_revision_handler(
            "target_feasibility",
            self._target_feasibility_revision_handler,
        )
        # Glossary review revisions: founder can accept a subset of the
        # proposed corrections by leaving them in the payload and dropping
        # the rest in the ``revision_hint``. See
        # ``_glossary_review_revision_handler`` for the full contract.
        self.register_revision_handler(
            "glossary_review",
            self._glossary_review_revision_handler,
        )
        # ADR-0007: a founder "revise" on a held C-suite review stamps the
        # task with the feedback and re-files a fresh pending review card.
        from kompany.core.csuite_review import revision_requested_csuite_review

        self.register_revision_handler(
            "csuite_review",
            lambda original, hint: revision_requested_csuite_review(
                self, original, hint
            ),
        )
        # Contract 1.1.0: let discovered Workflow plugins attach their gate
        # effects / revision handlers. Never blocks boot (see mixin).
        self.plugin_bind_errors: list[tuple[str, str]] = self._bind_workflow_plugins()
        # Contract 1.6.0: discover Integration plugins once and give each its
        # ToolContext services via ``Integration.bind``. Cached for
        # tool_registry / integrations_list; failures never block boot.
        from kompany.core import tool_actions as _tool_actions

        self.plugin_integrations, self.integration_bind_errors = (
            _tool_actions.bind_integrations(self)
        )

    def get_delegation(self, delegation_id: str):
        return self.delegations.get(delegation_id)

    def cancel_delegation(self, delegation_id: str):
        delegation = self.delegations.cancel(delegation_id)
        if delegation is None:
            raise ValueError(f"delegation {delegation_id!r} not found")
        self.audit.record(
            "delegation.cancelled",
            "CEO cancelled background delegation",
            detail={"delegation_id": delegation_id},
            agent_role="ceo",
            directive_id=delegation.directive_id,
            project_id=delegation.project_id,
        )
        get_event_hub().publish(
            "delegation.milestone",
            {
                "delegation_id": delegation_id,
                "status": "cancelled",
                "session_id": delegation.session_id,
                "project_id": delegation.project_id,
            },
        )
        return delegation

    def _note_login_on_this_computer(self) -> None:
        """At every start: if any workspace here had a login, every workspace needs one (cheap)."""
        try:
            from kompany.config.workspaces import machine_login_state, record_login_seen

            state = machine_login_state(self.settings.data_dir)
            if state["seen"] and record_login_seen(state["seen"][0]):
                self.audit.record(
                    "workspaces.login_required_everywhere",
                    "A login was set on this computer: local approval without login is off in every workspace",
                    detail={"seen_in": state["seen"], "marked": state.get("marked", []),
                            "could_not_check": [u["workspace"] for u in state["unknown"]]},
                )
        except Exception:  # noqa: BLE001 — the approval check itself looks again and fails closed
            import logging

            logging.getLogger(__name__).exception("Could not look at the workspaces of this computer")

    def _vault_key_fingerprint(self) -> str | None:
        """Fingerprint of the live vault key for backup sidecars; never the key."""
        from kompany.state.vault_check import key_fingerprint

        key = getattr(self.settings, "vault_key", "") or ""
        return key_fingerprint(key) if key else None

    def _open_vault_key(self) -> None:
        """Choose the vault key from the data (``core/vault_start.py``, table A to I).

        ``KOMPANY_VAULT_KEY`` is only a source when a folder first moves to
        the key ring; afterwards the database's fingerprint decides. A start
        that cannot be made safe raises ``VaultStartRefused`` with the reason
        and the command to run.
        """
        from kompany.core.vault_start import choose_key

        choice = choose_key(self.settings.data_dir, self.db, self.audit)
        self.settings.vault_key = choice.key
        self._vault_start = choice
        import logging

        for note in choice.notes:
            logging.getLogger(__name__).warning("Vault key: %s", note)

    def _apply_dashboard_token_order(self, env_token: str) -> None:
        """Environment, then vault (already applied), then config.yaml."""
        from kompany.core.effective_settings import pick_dashboard_token, warn_if_file_token_ignored

        file_token = getattr(self.settings, "_file_dashboard_token", "") or ""
        current = getattr(self.settings, "web_dashboard_token", "") or ""
        vault_token = current if current and not env_token else None
        token, source = pick_dashboard_token(env_token, vault_token, file_token)
        if "web_dashboard_token" not in getattr(self.settings, "_unopened_credentials", ()):
            # Not while the stored login does not open: "the vault's token is in use" would be wrong then.
            warn_if_file_token_ignored(source, token, file_token)
        if token != current:
            try:
                self.settings.web_dashboard_token = token
            except (ValueError, TypeError):
                pass

    def _apply_vault_credentials(self) -> None:
        if self.settings.vault_key:
            # Project only credentials the settings model actually declares.
            # ``ALLOWED_CREDENTIALS`` has grown to cover integration creds
            # (resend_api_key, smtp_*, ...) that don't appear on
            # ``KompanySettings``; setattr-ing them raised ValueError and
            # crashed engine boot once those credentials were stored.
            declared = set(getattr(type(self.settings), "model_fields", {}) or ())
            for name in sorted(ALLOWED_CREDENTIALS):
                if declared and name not in declared:
                    continue
                if getattr(self.settings, name, ""):
                    continue
                try:
                    value = self.credentials.get(name)
                except CredentialDoesNotOpen as exc:
                    # Kompany starts all the same (CISO 6.3 point 7); the feature that needs it says why.
                    log.warning("%s", exc)
                    self.settings._unopened_credentials = (*getattr(self.settings, "_unopened_credentials", ()), name)
                    if name != "web_dashboard_token":
                        continue
                    log.warning("%s", CLOSED_LOGIN_TEXT[0].upper() + CLOSED_LOGIN_TEXT[1:])
                    value = closed_token()
                if not value:
                    continue
                try:
                    setattr(self.settings, name, value)
                except (ValueError, TypeError):
                    # Non-pydantic test fakes or fields not on the model —
                    # skip silently, the vault remains source of truth via
                    # credentials.get().
                    continue
        # Custom-provider tier override: onboarding writes the discovered
        # model id into company_config so every engine boot re-applies
        # the override. Without this, settings fall through to the
        # Anthropic-tier defaults (claude-sonnet-4-*) and LLMClient
        # routes the agent debate through the Anthropic SDK — which
        # auth-fails against a custom-provider API key.
        try:
            row = self.db.execute(
                "SELECT value FROM company_config WHERE key = ?",
                ("custom_model_picked",),
            ).fetchone()
        except Exception:  # noqa: BLE001 — pre-init absence is fine
            row = None
        if row and row["value"]:
            picked = row["value"]
            self.settings.model_apex = picked
            self.settings.model_primary = picked
            self.settings.model_economy = picked
        for attr, key in [
            ("company_name", "company_name"),
            ("company_goal", "company_goal"),
            ("company_stage", "company_stage"),
            ("company_time_horizon", "company_time_horizon"),
            ("company_exclusions", "company_exclusions"),
        ]:
            if not getattr(self.settings, attr, ""):
                try:
                    row = self.db.execute(
                        "SELECT value FROM company_config WHERE key = ?", (key,)
                    ).fetchone()
                except Exception:  # noqa: BLE001
                    row = None
                if row and row["value"]:
                    setattr(self.settings, attr, row["value"])
        # Founder profile + rules (#6/#7): mirror the company_config JSON
        # rows into settings so every agent prompt (BaseAgent reads only
        # settings) carries the founder context from boot.
        from kompany.core import founder_config

        self.settings.founder_profile = founder_config.get_founder_profile(self)
        self.settings.founder_rules = founder_config.get_founder_rules(self)

    def get_company_state(self) -> dict:
        """Get current company state for agent context."""
        return {
            "name": self.settings.company_name,
            "goal": self.settings.company_goal,
            "stage": self.settings.company_stage,
            "time_horizon": self.settings.company_time_horizon,
            "exclusions": self.settings.company_exclusions,
            "balance": self.ledger.get_balance(),
            "active_projects": self.projects.count_active(),
        }

    def _handle_provider_error(self, event: dict) -> None:
        if event.get("reason") != "quota_exhausted":
            return
        self.audit.record(
            "runtime.quota_exhausted",
            "LLM provider quota exhausted; suspending engine",
            detail=event,
            agent_role=event.get("agent_name"),
            directive_id=event.get("directive_id"),
        )
        self.suspend("quota_exhausted")

    async def start(self) -> None:
        """Start engine background workers (watchdog + ticker + channels).

        Runs one-shot startup reconciliation first (Stage A deployment
        plan: session-persistence gap) — this is the real daemon boot
        entry point, called exactly once per process lifetime, unlike a
        one-shot CLI ``KompanyEngine()`` construction that may run
        alongside an already-live daemon. Any task still ``active``/
        ``in_progress`` or ``agent_status`` row still ``working`` at this
        exact moment is provably orphaned from a previous process.
        """
        try:
            self.watchdog.reconcile_on_startup()
        except Exception:  # noqa: BLE001 — a reconciliation bug must never block boot
            log.exception("watchdog.reconcile_on_startup failed")
        self.watchdog.start()
        self.ticker.start()
        if self.telegram_worker is not None:
            self.telegram_worker.start()
        # Self-test gate (08-29 R1): doctor on every boot, off the event
        # loop, never blocking. Result lands in <data_dir>/doctor/ and, on
        # failure, as one `doctor_failed` health event.
        threading.Thread(target=self._boot_doctor, name="kompany-doctor", daemon=True).start()

    def _boot_doctor(self) -> None:
        try:
            self.doctor()
        except Exception:  # noqa: BLE001 — a broken self-test must never take the daemon down
            log.exception("boot doctor failed")
        # First boot after an update switch: doctor clean → done, else roll back.
        try:
            from kompany.core.updater.pipeline import verify_after_restart

            verify_after_restart(self)
        except Exception:  # noqa: BLE001
            log.exception("update verification failed")

    def _workers(self) -> list[tuple[str, Any]]:
        return [(name, worker) for name, worker in (("watchdog", self.watchdog), ("ticker", self.ticker),
                                                    ("telegram worker", self.telegram_worker))
                if worker is not None]

    def start_stopped_workers(self) -> list[str]:
        """Start again only the workers the last :meth:`stop` really stopped, in this same process.

        No start-up reconciliation (that is for a fresh process: here a task may
        still run) and no boot doctor; a worker that did not stop is not started
        a second time. Returns the names started.
        """
        stopped = set(getattr(self, "_stopped_workers", []))
        started = []
        for name, worker in self._workers():
            if name in stopped:
                worker.start()
                started.append(name)
        self._stopped_workers = []
        if hasattr(self.ticker, "resume"):
            self.ticker.resume()  # a ticker that was only held back ticks again
        return started

    async def stop(self, limit: float | None = None) -> None:
        """Stop engine background workers.

        Every worker is asked to stop, also when an earlier one fails; the
        failures are logged and raised together as :class:`EngineStopIncomplete`.

        With ``limit`` (seconds; the dashboard restore) nothing is stopped while
        the ticker still runs a task after that time: the ticker goes on as
        before and the refusal names it. Running agent work outside a tick
        (scheduled workflows, Telegram handlers) is waited for within the same
        limit; if it does not finish, the stop is refused. A worker whose stop
        takes longer than the limit is started again once when it has stopped
        after all, but only if no later stop was asked and no restore is running
        or waits for its restart.
        """
        from kompany.core import maintenance
        from kompany.core.drain import get_drain_registry

        failures: list[str] = []
        self._stopped_workers = []
        self._stop_calls = getattr(self, "_stop_calls", 0) + 1
        stop_call = self._stop_calls
        loop = asyncio.get_running_loop()
        deadline = None if limit is None else loop.time() + limit
        if deadline is not None and hasattr(self.ticker, "drain") and not await self.ticker.drain(limit):
            raise EngineStopIncomplete("an agent task that the ticker runs did not finish in time")
        for name, worker in self._workers():
            try:
                if deadline is None:
                    await worker.stop()
                else:
                    stopping = asyncio.ensure_future(worker.stop())

                    def _start_late(_task, w=worker, call=stop_call):
                        if call == getattr(self, "_stop_calls", 0) and not (
                                maintenance.active() and maintenance.copying()):
                            w.start()

                    try:
                        done, _ = await asyncio.wait({stopping}, timeout=max(0.1, deadline - loop.time()))
                    except asyncio.CancelledError:
                        # The restore request was cancelled while this worker was stopping. It is not in
                        # _stopped_workers yet; start it again when its stop ends (as for a timeout).
                        stopping.add_done_callback(_start_late)
                        raise
                    if not done:
                        stopping.add_done_callback(_start_late)
                        raise TimeoutError("it did not stop in time")
                    stopping.result()
            except Exception as exc:  # noqa: BLE001 -- the others are still stopped, then it is raised
                log.warning("The %s did not stop: %s", name, type(exc).__name__)
                failures.append(f"{name} ({type(exc).__name__}: {exc})")
            else:
                self._stopped_workers.append(name)
        if failures:
            raise EngineStopIncomplete("these background workers did not stop: " + ", ".join(failures))
        if deadline is not None:
            registry = get_drain_registry()
            while True:
                counts = {name: count for name, count in registry.counts().items() if count}
                if not counts:
                    break
                if loop.time() >= deadline:
                    busy = ", ".join(f"{name}: {count}" for name, count in sorted(counts.items()))
                    raise EngineStopIncomplete(
                        f"running agent work did not finish in time ({busy})")
                await asyncio.sleep(0.05)
