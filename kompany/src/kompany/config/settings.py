"""Kompany configuration management."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field, PrivateAttr
from pydantic_settings import BaseSettings

from kompany.config.mcp_config import (
    default_role_mcp_servers,
    normalize_mcp_servers,
    normalize_role_mcp_servers,
)
from kompany.config.model_source import ModelSource


class KompanySettings(BaseSettings):
    """Settings loaded from env vars, then YAML defaults."""

    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    glm_api_key: str = Field(default="", alias="GLM_API_KEY")
    kimi_api_key: str = Field(default="", alias="KIMI_API_KEY")
    custom_api_key: str = Field(default="", alias="CUSTOM_LLM_API_KEY")
    custom_base_url: str = Field(default="", alias="CUSTOM_LLM_BASE_URL")
    # Optional web-search provider key for the in-loop web_search tool
    # (06-16-agentic-chat-engine P1). Tavily. When unset, web_search
    # returns a graceful "unconfigured" observation — never required.
    tavily_api_key: str = Field(default="", alias="TAVILY_API_KEY")
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")
    telegram_allowed_chat_ids: str = Field(default="", alias="TELEGRAM_ALLOWED_CHAT_IDS")
    mobile_remote_token: str = Field(default="", alias="MOBILE_REMOTE_TOKEN")
    # Browser intake hook (issue #23). Falls back to mobile_remote_token
    # when unset so founders with mobile remote configured need no extra step.
    intake_token: str = Field(default="", alias="INTAKE_TOKEN")
    web_dashboard_token: str = Field(default="", alias="WEB_DASHBOARD_TOKEN")
    # Login cookie lifetime. 30 days: the founder types the token once per
    # device, not every morning. Override with DASHBOARD_SESSION_TTL_SECONDS.
    dashboard_session_ttl_seconds: int = Field(
        default=30 * 24 * 60 * 60,
        alias="DASHBOARD_SESSION_TTL_SECONDS",
    )
    vault_key: str = Field(default="", alias="KOMPANY_VAULT_KEY")
    credential_broker_endpoint: str = Field(
        default="",
        alias="KOMPANY_CREDENTIAL_BROKER_ENDPOINT",
    )
    credential_broker_token: str = Field(
        default="",
        alias="KOMPANY_CREDENTIAL_BROKER_TOKEN",
    )
    credential_broker_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        le=60,
        alias="KOMPANY_CREDENTIAL_BROKER_TIMEOUT_SECONDS",
    )
    vault_keychain_service: str = Field(default="kompany", alias="KOMPANY_VAULT_KEYCHAIN_SERVICE")
    vault_keychain_account: str = Field(default="vault-master-key", alias="KOMPANY_VAULT_KEYCHAIN_ACCOUNT")
    remote_replay_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        alias="REMOTE_REPLAY_TTL_SECONDS",
    )

    data_dir: Path = Field(default=Path("~/.kompany").expanduser())
    company_name: str = ""
    company_goal: str = ""
    company_stage: str = "solo"
    company_time_horizon: str = ""
    company_exclusions: str = ""
    currency: str = "EUR"

    # Founder profile + rules (#6/#7). Source of truth is the
    # ``company_config`` DB rows (core/founder_config.py); the engine
    # mirrors them here at boot/set so agents — which only see settings
    # — can build the founder-context prompt block without a DB handle.
    founder_profile: dict | None = None
    founder_rules: dict | None = None

    # Model tiers
    model_apex: str = "claude-opus-4-20250514"
    model_primary: str = "claude-sonnet-4-20250514"
    model_economy: str = "claude-haiku-4-20250414"

    # Active ModelSource (06-11-harness-execution-leg PR3). MVP keeps a
    # single active source. ``None`` preserves pre-PR3 behavior exactly:
    # api billing for everything, built-in PRICING table, no monthly fee.
    model_source: ModelSource | None = None

    # Harness execution feature flag (06-11-harness-execution-leg PR4).
    # Default ON per the PRD DoD — but the harness path only activates
    # when a ``model_source`` is configured too; ``model_source=None``
    # always means the legacy single-call path regardless of this flag.
    # Flip to False to force the single-call fallback for all tasks.
    harness_execution_enabled: bool = True

    # Harness permission routing (06-11-harness-execution-leg PR5, PRD
    # D5): claude-vehicle sessions route permission prompts through the
    # ``kompany_permission_gate`` MCP tool into the founder approval
    # inbox. False restores plain ``--permission-mode`` behavior.
    harness_permission_routing: bool = True

    # NativeRunner vehicle (issue #20, 06-12-native-runner). When ON and
    # the active ModelSource is custom_api, harness sessions run the
    # Kompany-owned loop instead of the opencode CLI. Default OFF — the
    # rented vehicles stay the default until native proves itself.
    native_runner_enabled: bool = False

    # Envelope overdraw (founder investment model). When ON, the harness
    # executor's pre-run envelope guard does NOT park a task whose project
    # envelope is exhausted — the task runs, token cost is booked to the
    # ledger as usual (treasury goes more negative), and the deficit is
    # expected to be offset by future revenue. Default OFF preserves the
    # hard-cap semantics (an empty envelope parks the task and proposes a
    # top-up approval). Founders running on a negative-balance investment
    # model turn this on; founders enforcing per-project budget discipline
    # leave it off.
    allow_envelope_overdraw: bool = False

    # Agentic CEO chat (06-16-agentic-chat-engine P2). When ON, a real
    # ``answer``/``execute`` request in the board chat runs the upgraded
    # NativeRunner loop AS the CEO (persona system prompt + in-loop tools +
    # streaming + inline approval gate) instead of a single ``ceo.answer()``
    # /handler call. Requires a native-tool-capable model (Anthropic /
    # OpenAI-compatible); the engine silently falls back to the legacy
    # single-call path when the model can't do native tool_use, so the
    # board contract is never broken. Default OFF — the single-call path
    # stays the default until the agentic chat proves itself.
    agentic_chat_enabled: bool = False
    # Per-chat-session caps for the agentic loop (cost-visibility + safety).
    agentic_chat_budget_cap_usd: float = 0.50
    agentic_chat_max_turns: int = 16

    # Learned-skill / memory compounding (06-16-agentic-chat-engine P5).
    # After a SUCCESSFUL agentic chat the engine distills "what worked" into
    # a reusable skill (SOP + trigger words) via one cheap LLM call, stored
    # in ``agent_skills`` and retrieved by trigger words on later similar
    # requests. Default ON but gated: only crystallizes on success, dedupes
    # against existing skills, and skips trivial chats below the tool-use
    # floor (so a one-tool answer never makes a skill). Flip OFF to disable.
    skill_crystallization_enabled: bool = True
    # Minimum distinct tool calls in a session before it is worth
    # crystallizing — keeps trivial one-shot chats out of the skill tree.
    skill_crystallize_min_tools: int = 2
    # Max skills injected into the chat system prompt as "relevant past
    # skills" (token-bounded retrieval).
    skill_retrieve_limit: int = 3
    # History compression for the agentic loop (GenericAgent ~30K-context
    # trick): when the running transcript grows past this many turns, older
    # turns are folded into a single rolling summary so long sessions stay
    # token-bounded; the latest working checkpoint is preserved intact. 0
    # disables compression.
    agentic_history_compress_after_turns: int = 8

    # External MCP servers the in-loop MCP client connects to (06-16 P4,
    # role-scoped in issue #154). A list of dicts: {name, transport:
    # "stdio"|"sse"|"http", command/args/env or url/headers,
    # read_only?: bool, read_only_tools?: [str]}. Each server's tools are
    # registered as ``mcp__<server>__<tool>`` — EXTERNAL_ACTION (gated)
    # by default unless marked read-only. Unreachable servers are skipped
    # with a health note; never required. Configured via YAML (env can't
    # carry a list cleanly).
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    # Per-role allowlist: role id -> names from ``mcp_servers``. Empty
    # mapping means every role gets every server. Defaults mirror the
    # Kiro Crew bot setup (CTO: context7/vercel, CMO: context7/gmail/aihot,
    # CRO: context7/gmail, CFO/CoS: gmail). Use ``"*"`` for a server shared
    # by every role.
    role_mcp_servers: dict[str, list[str]] = Field(
        default_factory=default_role_mcp_servers
    )

    # Browser CDP endpoint for the agentic loop's browser tools. The founder
    # runs a real browser (Brave/Edge/Chrome) with --remote-debugging-port=N
    # and a dedicated --user-data-dir so the agent reuses the logged-in
    # profile (e.g. LinkedIn sessions). Default 9223 matches the Kompany
    # desktop convention; VPS deployments with a different port (e.g. 9335
    # for the linkedin-growth Brave instance) override via env or YAML.
    browser_cdp_endpoint: str = Field(
        default="http://127.0.0.1:9223",
        alias="KOMPANY_BROWSER_CDP_ENDPOINT",
    )

    # Remote backup config block (07-14 cloud-deploy-backup-restore step 5).
    # Raw dict — parsed by RemoteBackupConfig.from_dict in state/remote_backup.
    # YAML example:
    #   remote_backup:
    #     endpoint_url: https://<acct>.r2.cloudflarestorage.com
    #     bucket: kompany-backups
    #     access_key_id: ...
    #     secret_access_key: ...
    #     passphrase: ...
    #     retain: 7
    remote_backup: dict[str, Any] = Field(default_factory=dict)

    # Webhooks (issue #155). Notify external systems on engine events.
    # YAML example:
    #   webhooks:
    #     task_assigned:
    #       url: https://hooks.example.com/kompany
    #       secret: $KOMPANY_WEBHOOK_SECRET
    #       roles: [cto, cmo, cro, cfo, cos]  # or ["all"]
    webhooks: dict[str, Any] = Field(default_factory=dict)

    # Daemon tick loop (06-12-daemon-tick-loop PR1): wake interval of the
    # autonomous ticker, and the advance-work gate (PRD D3 step 3 — at
    # most one pending task of one active project per tick). Flip
    # ``daemon_auto_execute`` to False to keep ticking (heartbeat,
    # housekeeping, recording) without autonomous task execution.
    tick_interval_seconds: int = 300
    daemon_auto_execute: bool = True
    soul_cycle_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Scheduled workflow triggers (issue #164), run by the ticker.
    # YAML example (fields and rules in core/scheduled_workflows.py):
    #   scheduled_workflows:
    #     - id: x-ops-daily
    #       workflow_id: x-ops-self-update
    #       cron: "0 6 * * *"
    #       timezone: Europe/Stockholm
    #       inputs: {account_a_project: project-a, account_b_project: project-b}
    #       occurrence_inputs: {today: date}   # local date of each due time
    # Typed ``Any`` on purpose: the ticker validates each entry and reports
    # a bad one; a typed list would make one bad entry stop the engine.
    scheduled_workflows: Any = Field(default_factory=list)

    # Self-update pipeline (06-12-self-update-pipeline PRD D5). Code work
    # is heavier than the task default ($0.50/30) — the dedicated session
    # cap is $2 / 40 turns. ``self_update_test_cmd`` runs inside the
    # clone's ``kompany/`` directory with PYTHONPATH pinned to the
    # clone's ``src`` (PRD D4).
    self_update_budget_cap_usd: float = 2.0
    self_update_max_turns: int = 40
    self_update_test_cmd: str = "python -m pytest tests/ -q"
    # Upstream promotion (07-24-installation-role): where a maintainer
    # instance may push proposal branches, and whether the daemon user's
    # ambient git/gh credentials may be used when no scoped App token
    # file exists. The installation role itself is NOT a setting — it is
    # a root-owned file (core/installation_role.py).
    self_update_allowed_repos: list[str] = Field(
        default_factory=lambda: ["Fei2-Labs/Kompany", "Fei2-Labs/kompany-pro"]
    )
    self_update_ambient_credentials: bool = True

    # Artifact-evolution lane (08-29 self-evolution R2): full-auto apply of
    # soul / workflow YAML into <data_dir>/artifacts with doctor-gated
    # auto-revert. One structured LLM call per proposal on the given tier;
    # the daily cap halts new proposals (anti-Mobius lesson).
    artifact_evolution_enabled: bool = True
    artifact_evolution_daily_cap_usd: float = 2.0
    artifact_evolution_model_tier: str = "economy"

    # Off-machine judgment consent (ADR-0010). The judgment seam in
    # ``core/judgment.py`` resolves a plugin-supplied provider only when
    # the founder has opted in here; an ``is_external`` provider found
    # while this is OFF is skipped, and every caller keeps the verdict it
    # would have produced anyway. Default OFF is deliberate: a judgment
    # call carries company state (directives, outward copy, financial
    # context) to a third party, and a self-hosted install must not do
    # that without the founder saying so. A local provider
    # (``is_external = False``) is unaffected by this flag.
    external_judgment_enabled: bool = False

    founder_report_cadence: str = "daily_plus_weekly"
    founder_report_delivery: str = "auto"
    heartbeat_push_on_change: bool = True
    distill_auto_enabled: bool = True
    distill_min_new_episodes: int = 10
    distill_max_gap_days: int = 7
    auto_evolution_enabled: bool = True
    auto_evolution_failure_threshold: int = 2
    auto_evolution_health_threshold: int = 3
    evolution_probation_enabled: bool = True
    evolution_probation_trials: int = 5
    evolution_probation_window_days: int = 14
    evolution_probation_max_days: int = 30

    # One-button update (Stage C step 9). ``manual`` only reports that a
    # release exists; ``automatic_when_idle`` lets the ticker apply it when no
    # agent is working. The founder's choice made in Settings is persisted
    # in company_config('update_mode') and wins over YAML at engine boot.
    update_mode: str = "manual"
    update_check_interval_hours: float = 6.0

    # Anima persona layer (06-12-anima-persona). ``anima_enabled``
    # registers the emotion + diary tick intents; ``anima_diary_enabled``
    # gates ONLY the daily economy-tier diary call (emotion stays pure
    # code and free). Both flags off → ticker actions list unchanged.
    anima_enabled: bool = True
    anima_diary_enabled: bool = True

    # Bidirectional channels (06-12-channels). ``anima_outbox_enabled``
    # gates the diary → outbox-draft hook (PRD D3, default OFF — drafts
    # only, never auto-posted). Email-in (PRD D4) polls IMAP inside the
    # ticker every ``email_poll_every_ticks`` ticks; the password lives
    # in the credential vault under ``email_imap_password``, never here.
    anima_outbox_enabled: bool = False
    email_imap_host: str = Field(default="", alias="KOMPANY_EMAIL_IMAP_HOST")
    email_imap_user: str = Field(default="", alias="KOMPANY_EMAIL_IMAP_USER")
    email_imap_folder: str = Field(
        default="INBOX", alias="KOMPANY_EMAIL_IMAP_FOLDER"
    )
    email_poll_every_ticks: int = 12

    # ``extra="ignore"`` is critical: a founder's machine may have any
    # number of unrelated env vars or .env entries (e.g. SWEDEAPI_*
    # custom-provider keys from earlier testing). Without this, engine
    # boot crashes with ``Extra inputs are not permitted`` and the UI
    # gets a 500 on /status + /targets, which then silently hides the
    # team-review proposal card. Diagnosed 2026-05-26.
    # web_dashboard_token as written in config.yaml. Not used directly: the
    # token comes from the environment, then the vault, then this file
    # (core/effective_settings.py, pick_dashboard_token).
    _file_dashboard_token: str = PrivateAttr(default="")
    # Names of stored credentials the vault key does not open (set by the engine at start).
    _unopened_credentials: tuple[str, ...] = PrivateAttr(default=())

    model_config = {
        "env_prefix": "KOMPANY_",
        "env_file": ".env",
        "extra": "ignore",
    }

    def get_model_for_tier(self, tier: str) -> str:
        return {
            "apex": self.model_apex,
            "primary": self.model_primary,
            "economy": self.model_economy,
        }.get(tier, self.model_primary)

    def fallback_model_pool(self) -> list[str]:
        """Distinct tier models used as the ADR-0005 model-fallback pool.

        When a call's primary model is unavailable, the LLM client retries
        each of these (skipping the one already tried) so a single-model
        outage can't stall a lane-worker. Order: apex → primary → economy.
        """
        pool: list[str] = []
        for m in (self.model_apex, self.model_primary, self.model_economy):
            if m and m not in pool:
                pool.append(m)
        return pool

    def get_api_key_for_provider(self, provider: str) -> str:
        """Return the API key for a given provider name."""
        return {
            "anthropic": self.anthropic_api_key,
            # The claude-code provider shells out to the local `claude`
            # CLI, which carries its own subscription auth. The sentinel
            # keeps empty-key validation paths green without implying a
            # real credential exists.
            "claude_code": "no-key-required",
            # Same deal for the generic CLI providers (issue #18): the
            # local `codex` / `opencode` binaries carry their own saved
            # login (ChatGPT subscription / opencode auth).
            "codex_cli": "no-key-required",
            "opencode_cli": "no-key-required",
            "openai": self.openai_api_key,
            "gemini": self.gemini_api_key,
            "glm": self.glm_api_key,
            "kimi": self.kimi_api_key,
            "custom": self.custom_api_key,
        }.get(provider, "")

    @classmethod
    def load(cls, config_path: str | None = None) -> "KompanySettings":
        # No explicit config → the founder's persisted ``<data_dir>/
        # config.yaml`` IS the config file (full parse, not just the
        # model_source fallback below). Without this, ``KompanyEngine()``
        # boots (sidecar, daemon, MCP) silently ignored models / tick /
        # flag settings the founder had saved. Live-verification finding,
        # 06-12-daemon-tick-loop.
        # Workspace registry (issue #15): when KOMPANY_DATA_DIR is NOT
        # set, the active workspace from ~/.kompany-workspaces.json
        # supplies the data dir. Env always bypasses the registry; a
        # ``data_dir`` key inside the chosen workspace's config.yaml
        # still applies after (issue #21 ordering unchanged):
        # env > YAML data_dir > active workspace > ~/.kompany default.
        from kompany.config import workspaces as _workspaces
        from kompany.config.settings_autopilot import apply_overrides as _apply_autopilot_overrides

        overrides: dict[str, Any] = {}
        ws_dir = _workspaces.active_data_dir()
        if ws_dir is not None:
            overrides["data_dir"] = ws_dir
        if config_path is None:
            base_dir = ws_dir if ws_dir is not None else cls().data_dir
            candidate = base_dir / "config.yaml"
            if candidate.exists():
                config_path = str(candidate)
        data: dict[str, Any] = {}
        file_token = ""
        if config_path and Path(config_path).exists():
            with open(config_path) as f:
                data = yaml.safe_load(f) or {}
            company = data.get("company", {})
            # update(), not assignment — the workspace data_dir override
            # above must survive the YAML parse (issue #15).
            overrides.update({
                "company_name": company.get("name", ""),
                "company_goal": company.get("goal", ""),
                "company_stage": company.get("stage", "solo"),
                "company_time_horizon": company.get("time_horizon", ""),
                "company_exclusions": company.get("exclusions", ""),
                "currency": company.get("currency", "EUR"),
            })
            # Model tier overrides from YAML
            models = data.get("models", {})
            if "apex" in models:
                overrides["model_apex"] = models["apex"]
            if "primary" in models:
                overrides["model_primary"] = models["primary"]
            if "economy" in models:
                overrides["model_economy"] = models["economy"]
            # Explicit YAML values override env; use aliases so Pydantic
            # does not silently discard these constructor overrides.
            custom = data.get("custom_llm", {})
            if "api_key" in custom:
                overrides["CUSTOM_LLM_API_KEY"] = custom["api_key"]
            # Dashboard login token from this file: kept aside, used only when
            # neither the environment nor the vault has one (a forgotten old
            # entry must not replace the token in use). Warn when the file is
            # readable by others.
            if data.get("web_dashboard_token"):
                file_token = str(data["web_dashboard_token"])
                try:
                    mode = Path(config_path).stat().st_mode
                    if mode & 0o077:
                        import logging

                        logging.getLogger(__name__).warning(
                            "%s holds the dashboard token and is readable by other users; "
                            "run: chmod 600 %s", config_path, config_path,
                        )
                except OSError:
                    pass
            if "base_url" in custom:
                overrides["CUSTOM_LLM_BASE_URL"] = custom["base_url"]
            # Active model source from YAML (kind, billing_mode,
            # monthly_fee_usd, price_overrides). Validation errors
            # surface at load time — a misconfigured source must not
            # silently fall back to api billing.
            source = data.get("model_source")
            if source:
                overrides["model_source"] = ModelSource.model_validate(source)
            # Harness execution flags (06-11-harness-execution-leg).
            for flag in (
                "harness_execution_enabled",
                "harness_permission_routing",
                "native_runner_enabled",
                "allow_envelope_overdraw",
            ):
                if flag in data:
                    overrides[flag] = bool(data[flag])
            # Daemon tick loop settings (06-12-daemon-tick-loop PR1).
            if "tick_interval_seconds" in data:
                overrides["tick_interval_seconds"] = int(data["tick_interval_seconds"])
            if "daemon_auto_execute" in data:
                overrides["daemon_auto_execute"] = bool(data["daemon_auto_execute"])
            if "soul_cycle_overrides" in data:
                raw = data["soul_cycle_overrides"]
                overrides["soul_cycle_overrides"] = (
                    raw if isinstance(raw, dict) else {}
                )
            # Anima persona flags (06-12-anima-persona).
            for flag in ("anima_enabled", "anima_diary_enabled"):
                if flag in data:
                    overrides[flag] = bool(data[flag])
            # Bidirectional channels (06-12-channels).
            if "anima_outbox_enabled" in data:
                overrides["anima_outbox_enabled"] = bool(
                    data["anima_outbox_enabled"]
                )
            for key in ("email_imap_host", "email_imap_user", "email_imap_folder"):
                if key in data:
                    overrides[key] = str(data[key])
            if "email_poll_every_ticks" in data:
                overrides["email_poll_every_ticks"] = int(
                    data["email_poll_every_ticks"]
                )
            # data_dir from YAML (issue #21): silently ignoring this key
            # caused a real production-contamination incident — an
            # isolated config's data_dir was dropped and the engine wrote
            # to ~/.kompany. Honor it (env KOMPANY_DATA_DIR still wins,
            # pydantic-settings env precedence is unchanged).
            if (
                "data_dir" in data
                and data["data_dir"]
                and not os.environ.get("KOMPANY_DATA_DIR")
            ):
                # Init kwargs beat env in pydantic-settings, so guard
                # explicitly: KOMPANY_DATA_DIR remains the strongest
                # override (the daemon plist and all interfaces rely on it).
                overrides["data_dir"] = Path(str(data["data_dir"])).expanduser()
            # Self-update pipeline settings (06-12-self-update-pipeline).
            if "self_update_budget_cap_usd" in data:
                overrides["self_update_budget_cap_usd"] = float(
                    data["self_update_budget_cap_usd"]
                )
            if "self_update_max_turns" in data:
                overrides["self_update_max_turns"] = int(
                    data["self_update_max_turns"]
                )
            if "self_update_test_cmd" in data:
                overrides["self_update_test_cmd"] = str(
                    data["self_update_test_cmd"]
                )
            if isinstance(data.get("self_update_allowed_repos"), list):
                overrides["self_update_allowed_repos"] = [
                    str(r) for r in data["self_update_allowed_repos"]
                ]
            if "self_update_ambient_credentials" in data:
                overrides["self_update_ambient_credentials"] = bool(
                    data["self_update_ambient_credentials"]
                )
            if "artifact_evolution_enabled" in data:
                overrides["artifact_evolution_enabled"] = bool(data["artifact_evolution_enabled"])
            if "artifact_evolution_daily_cap_usd" in data:
                overrides["artifact_evolution_daily_cap_usd"] = float(data["artifact_evolution_daily_cap_usd"])
            if "artifact_evolution_model_tier" in data:
                overrides["artifact_evolution_model_tier"] = str(data["artifact_evolution_model_tier"])
            # Autopilot keys + external_judgment_enabled (ADR-0010) from YAML.
            _apply_autopilot_overrides(data, overrides)
            if "update_mode" in data:
                overrides["update_mode"] = str(data["update_mode"])
            if "update_check_interval_hours" in data:
                overrides["update_check_interval_hours"] = float(data["update_check_interval_hours"])
            # Remote backup config block (07-14 step 5).
            if "remote_backup" in data and isinstance(data["remote_backup"], dict):
                overrides["remote_backup"] = data["remote_backup"]
            # Webhooks (issue #155).
            if "webhooks" in data and isinstance(data["webhooks"], dict):
                overrides["webhooks"] = data["webhooks"]
            # Scheduled workflow triggers (issue #164).
            # Passed through as-is (even when not a list) so the ticker
            # reports a malformed value instead of silently ignoring it.
            if "scheduled_workflows" in data:
                overrides["scheduled_workflows"] = data["scheduled_workflows"]
            # External MCP servers + per-role allowlist (issue #154).
            if "mcp_servers" in data:
                overrides["mcp_servers"] = normalize_mcp_servers(
                    data["mcp_servers"]
                )
            if "role_mcp_servers" in data:
                overrides["role_mcp_servers"] = normalize_role_mcp_servers(
                    data["role_mcp_servers"]
                )
        settings = cls(**overrides)
        settings._file_dashboard_token = file_token
        # ModelSource fallback (06-11-harness-execution-leg PR5b): the
        # founder surfaces persist the active source to
        # ``<data_dir>/config.yaml`` (model_source_ops). Engines usually
        # boot with ``config_path=None``, so read that file back here —
        # an explicit config that already set ``model_source`` wins.
        if settings.model_source is None and "model_source" not in data:
            default_cfg = settings.data_dir / "config.yaml"
            if default_cfg.exists():
                try:
                    extra = yaml.safe_load(default_cfg.read_text()) or {}
                except (OSError, yaml.YAMLError):
                    extra = {}
                source = extra.get("model_source") if isinstance(extra, dict) else None
                if source:
                    # Validation errors surface at load time — a
                    # misconfigured source must not silently fall back
                    # to api billing (same contract as the explicit
                    # config path above).
                    settings.model_source = ModelSource.model_validate(source)
        return settings
