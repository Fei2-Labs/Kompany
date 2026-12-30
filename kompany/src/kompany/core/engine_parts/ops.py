"""Health events, templates, config getters, suspend/resume, backups.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from kompany.core.event_hub import get_event_hub
from kompany.core.drain import get_drain_registry
from kompany.core.harness_execution.selection import MAX_RETRY_TURNS
from kompany.core.run_context import current_run_id, run_scope
from kompany.llm.cost_tracker import CostTracker
from kompany.state.agent_status import AgentStatusStore
from kompany.state.approvals import ApprovalRequests
from kompany.state.audit import AuditLog
from kompany.state.checkpoints import CheckpointStore
from kompany.state.conversation import ConversationStore
from kompany.state.credentials import CredentialVaultStore
from kompany.state.database import Database
from kompany.state.journal import Journal
from kompany.state.ledger import Ledger
from kompany.state.debates import Debates
from kompany.state.episodes import Episodes
from kompany.state.health_events import HealthEvents
from kompany.state.projects import Projects
from kompany.state.memory import AgentMemory
from kompany.state.skills import SkillStore
from kompany.state.runtime import RuntimeStateStore
from kompany.state.remote_replay import RemoteReplayStore
from kompany.state.shadow_costs import ShadowCostStore
from kompany.state.templates import TemplateAlreadyApplied, TemplateNotFound
from kompany.state.tool_authorization import ToolAuthorizationStore

RESTORE_RESTART_NOTE = (
    "Restart the engine or the app: settings already loaded (the dashboard token, "
    "Telegram chat ids, the mobile token) keep their old values until then."
)


class EngineOpsMixin:
    # ------------------------------------------------------------------
    # Health events (resilience watchdog)
    # ------------------------------------------------------------------

    def list_health_events(
        self,
        status: str | None = None,
        project_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List health events, newest-first, optionally filtered."""
        return self.health_events.list(
            status=status,
            project_id=project_id,
            kind=kind,
            limit=limit,
        )

    def get_health_event(self, event_id: str) -> dict[str, Any] | None:
        """Fetch a single health event by id."""
        return self.health_events.get(event_id)

    def resolve_health_event(
        self,
        event_id: str,
        action: str,
        snooze_minutes: int | None = None,
        resolved_by: str = "player",
    ) -> dict[str, Any] | None:
        """Apply a player action (``continue`` / ``snooze`` / ``dismiss``)."""
        if action == "snooze" and snooze_minutes is None:
            snooze_minutes = self._get_int_config(
                "health_default_snooze_minutes", default=30
            )
        return self.watchdog.resolve(
            event_id=event_id,
            action=action,
            resolved_by=resolved_by,
            snooze_minutes=snooze_minutes,
        )

    def resolve_health_events(
        self, kind: str, before: str, dry_run: bool = False, resolved_by: str = "player"
    ) -> dict[str, Any]:
        """Resolve all open events of one kind created before a date (UTC)."""
        count = self.health_events.resolve_many(kind, before, resolved_by=resolved_by, dry_run=dry_run)
        if count and not dry_run:
            self.audit.record(
                "health.resolved",
                f"watchdog: {count} {kind} event(s) closed",
                detail={"kind": kind, "before": before, "count": count, "resolved_by": resolved_by},
            )
        return {"kind": kind, "before": before, "count": count, "dry_run": dry_run}

    def scan_stranded_tasks(self) -> list[dict[str, Any]]:
        """One-shot stranded-task sweep. Returns the events written."""
        if current_run_id() is None:
            with run_scope():
                return self.watchdog.scan_once()
        return self.watchdog.scan_once()

    def mark_task_stranded(
        self,
        task_id: str,
        project_id: str | None = None,
        reason: str = "llm_unavailable",
    ) -> dict[str, Any]:
        """Flip a task to ``stranded_in_progress`` + write health event.

        Called by the engine when an ``LLMUnavailable`` is caught after
        the watchdog's retry budget is exhausted.
        """
        if current_run_id() is None:
            with run_scope():
                return self._mark_task_stranded_inner(task_id, project_id, reason)
        return self._mark_task_stranded_inner(task_id, project_id, reason)

    def _mark_task_stranded_inner(
        self,
        task_id: str,
        project_id: str | None,
        reason: str,
    ) -> dict[str, Any]:
        task = self.projects.get_task(task_id)
        if task is None:
            return self.watchdog.record_stranded_in_progress(
                task_id=task_id, project_id=project_id, detail={"reason": reason},
            )
        # The run is over (LLM unavailable after the retry budget): requeue
        # under the watchdog's budget, or block with a reason once spent.
        return self.watchdog.recover_stranded(task, reason)

    def task_retry(
        self, task_id: str, reason: str = "", max_turns: int | None = None
    ) -> dict[str, Any]:
        """Founder/CEO retry of a blocked or failed task: back to ``pending``
        with a fresh watchdog retry budget. The ticker runs it on its next
        pass, continuing the saved session when there is one.

        A ``delivered`` task is retryable only when it stopped at the turn
        cap: that is unfinished work, not a deliverable. ``max_turns``
        sets the task's turn cap for the next run. Raises ``ValueError``
        for an unknown or non-retryable task, or an invalid ``max_turns``.
        """
        task = self.projects.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found")
        status = task.status.value if hasattr(task.status, "value") else str(task.status)
        result = task.result if isinstance(task.result, dict) else {}
        capped = result.get("exit_status") == "error_max_turns"
        if status not in ("blocked", "failed", "stranded_in_progress") and not (
            status == "delivered" and capped
        ):
            raise ValueError(
                f"Task '{task_id}' is {status}; only blocked or failed tasks, "
                "or tasks that stopped at the turn cap, can be retried"
            )
        if max_turns is not None:
            if not 1 <= int(max_turns) <= MAX_RETRY_TURNS:
                raise ValueError(f"max_turns must be between 1 and {MAX_RETRY_TURNS}")
            self.projects.set_task_max_turns(task_id, int(max_turns))
        why = f"retry requested{': ' + reason if reason else ''}"
        updated = self.projects.requeue_task(task_id, reason=why, reset_retries=True)
        self.audit.record(
            "task.retry", f"Task requeued: {task.title}",
            detail={"task_id": task_id, "previous_status": status, "previous_reason": task.block_reason,
                    "reason": reason, "max_turns": max_turns, "resumes_session": bool(task.harness_session_id)},
            project_id=task.project_id,
        )
        get_event_hub().publish("task.retry", {"task_id": task_id, "project_id": task.project_id})
        return {
            "task_id": task_id, "status": "pending", "previous_status": status,
            "block_reason": updated.block_reason if updated else why,
            "max_turns": updated.max_turns if updated else max_turns,
            "resumes_session": bool(task.harness_session_id),
        }

    # ------------------------------------------------------------------
    # Company templates (ready-to-play scenarios)
    # ------------------------------------------------------------------

    def list_templates(self) -> list[dict[str, Any]]:
        """Return all available company templates as dicts."""
        return [tpl.model_dump() for tpl in self.templates.list_templates()]

    def show_template(self, template_id: str) -> dict[str, Any]:
        """Return one template's manifest + rendered mission body."""
        try:
            tpl, mission = self.templates.show_with_mission(template_id)
        except TemplateNotFound as exc:
            raise ValueError(str(exc)) from exc
        payload = tpl.model_dump()
        payload["mission"] = mission
        return payload

    def apply_template(
        self,
        template_id: str,
        force: bool = False,
        override_budget: float | None = None,
        override_directive: str | None = None,
        override_revenue_target: float | None = None,
        override_customer_target: int | None = None,
        override_deadline: str | None = None,
    ) -> dict[str, Any]:
        """Apply a ready-to-play template to the current company.

        Wraps :meth:`Templates.apply` in an audit-friendly run scope and
        normalizes the structured errors into ``ValueError`` so every
        surface (CLI, REST, MCP, SDK) handles them uniformly.
        """
        if current_run_id() is None:
            with run_scope():
                return self._apply_template_inner(
                    template_id,
                    force=force,
                    override_budget=override_budget,
                    override_directive=override_directive,
                    override_revenue_target=override_revenue_target,
                    override_customer_target=override_customer_target,
                    override_deadline=override_deadline,
                )
        return self._apply_template_inner(
            template_id,
            force=force,
            override_budget=override_budget,
            override_directive=override_directive,
            override_revenue_target=override_revenue_target,
            override_customer_target=override_customer_target,
            override_deadline=override_deadline,
        )

    def _apply_template_inner(
        self,
        template_id: str,
        *,
        force: bool,
        override_budget: float | None,
        override_directive: str | None,
        override_revenue_target: float | None = None,
        override_customer_target: int | None = None,
        override_deadline: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = self.templates.apply(
                template_id,
                force=force,
                override_budget=override_budget,
                override_directive=override_directive,
                override_revenue_target=override_revenue_target,
                override_customer_target=override_customer_target,
                override_deadline=override_deadline,
            )
        except TemplateNotFound as exc:
            raise ValueError(str(exc)) from exc
        except TemplateAlreadyApplied as exc:
            raise ValueError(str(exc)) from exc
        return result.model_dump()

    def _get_int_config(self, key: str, default: int) -> int:
        """Read an integer config value from ``company_config``.

        Falls back to ``default`` if the row is missing or unparseable.
        """
        row = self.db.execute(
            "SELECT value FROM company_config WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return default
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return default

    def _get_float_config(self, key: str, default: float) -> float:
        """Read a float config value from ``company_config``.

        Falls back to ``default`` if the row is missing or unparseable.
        ``company_config`` is the founder-configurable settings store (cf.
        ``targets.*`` rows, watchdog interval overrides); this is the same
        seam the channel spend threshold uses.
        """
        row = self.db.execute(
            "SELECT value FROM company_config WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return default
        try:
            return float(row["value"])
        except (TypeError, ValueError):
            return default

    def suspend(self, reason: str = "manual") -> dict:
        """Suspend the engine. Idempotent: re-suspending is a no-op."""
        current = self.runtime.get()
        if current["state"] == "suspended":
            return {**current, "status": "already_suspended"}
        new_state = self.runtime.set("suspended", reason=reason)
        self.audit.record(
            "runtime.suspended",
            f"Engine suspended ({reason})",
            detail={"reason": reason},
        )
        return {**new_state, "status": "suspended"}

    def resume(self) -> dict:
        """Resume the engine. Idempotent: re-resuming is a no-op."""
        current = self.get_runtime_state()
        if current.get("handoff"):
            from kompany.state.export_bundle import HANDOFF_GUIDANCE

            return {**current, "status": "handoff_required", "message": HANDOFF_GUIDANCE}
        if current["state"] == "running":
            return {**current, "status": "already_running"}
        new_state = self.runtime.set("running", reason=None)
        self.audit.record(
            "runtime.resumed",
            "Engine resumed",
            detail={"previous_reason": current["reason"]},
        )
        return {**new_state, "status": "resumed"}

    def drain(self, reason: str = "deployment") -> dict:
        """Begin a deployment drain: suspends the runtime (rejecting new
        task attempts, ticker/channel polling, and outward-lane dispatch —
        the same gate ``suspend()`` already provides) and returns the
        initial drain status. Distinguishing ``reason`` from a manual
        founder suspend is cosmetic (audit/UI only) — the underlying
        runtime state machine is intentionally the same one, so no
        dispatch call site needs to learn a second state value.
        """
        result = self.suspend(reason=reason)
        return {**result, **self.drain_status()}

    def drain_status(self) -> dict:
        """Combine the persisted suspended state with the live in-memory
        active-operation counts (see ``core.drain``) into the
        ``ready_for_restart`` signal the deployment plan's Stage A step 6
        requires: true only once the runtime is suspended AND every
        tracked category (task attempts, channel handlers, harness
        children, connector calls) has drained to zero.
        """
        runtime = self.runtime.get()
        registry = get_drain_registry()
        active = registry.counts()
        ready = runtime["state"] == "suspended" and registry.total() == 0
        return {**runtime, "active_operations": active, "ready_for_restart": ready}

    def create_backup(self, label: str = "manual") -> dict:
        """Create a labeled SQLite snapshot of the live database."""
        meta = self.backups.create_backup(label=label, kind="manual")
        self.audit.record(
            "backup.created",
            f"Backup created: {meta['id']}",
            detail={
                "id": meta["id"],
                "label": label,
                "size_bytes": meta["size_bytes"],
            },
        )
        return meta

    def list_backups(self) -> list[dict]:
        """List all SQLite snapshots, newest first."""
        return self.backups.list_backups()

    def restore_backup(self, backup_id: str, *, actor) -> dict:
        """Restore a snapshot, automatically creating a pre-restore backup.

        Re-binds the stores to the restored database. Settings already loaded
        in the running engine (tokens, chat ids) keep their values until the
        engine is restarted; the answer says so. Raises ``FileNotFoundError``
        if the backup does not exist.

        A restore replaces login, chat and vault settings, so ``actor`` needs
        the right to change them (``core/approval_identity.py``): the dashboard
        login, the command line or the SDK. In this process, restores and
        changes of those settings for the same data folder run one after the
        other, through any engine object (``core/data_folder.py``). While the
        restore runs, every other read and write of the folder's database in
        this process waits; another program that has the database open makes
        the restore refuse (stop it first), and one that opens it meanwhile
        waits. The restore succeeds completely or changes nothing
        (:meth:`_restore_backup_file`). The note that a dashboard token was
        seen is read with every writer held and written into the restored
        content before it becomes live.
        """
        from kompany.core.approval_identity import PROTECTED_SETTING, require_actor

        actor = require_actor(actor)
        self._refuse_if_restore_runs_here()
        with self._protected_settings_lock():
            self._refuse_if_outdated(actor, "backup_restore", "restore")
            self.check_authority(
                actor, PROTECTED_SETTING,
                detail={"setting": "backup_restore", "change": "restore", "backup_id": backup_id},
            )
            meta = self.backups.get(backup_id)
            if meta is None:
                raise FileNotFoundError(f"Backup '{backup_id}' not found")
            return self._restore_backup_file(backup_id, meta, actor)

    def _restore_backup_file(self, backup_id: str, meta: dict, actor) -> dict:
        """The restore itself; the caller holds the settings lock and checked the actor.

        Succeeds completely or changes nothing, also when it is cut off:

        1. the folder is held against other programs (refused when one has
           the database open) and every database object of the folder in
           this process is held still, so no write lands in between;
        2. the snapshot is copied next to the live file, checked (digest,
           ``integrity_check``) and brought to the current schema; a snapshot
           whose vault the live key does not open is refused here, before
           anything in the live database changes;
        3. an automatic backup of the live database; the note that a login
           was seen and the ``backup.restored`` audit row are written into
           the copy;
        4. SQLite's online backup writes the copy into the live database in
           one transaction.

        A failure before step 4 ends leaves the live database as it was.
        """
        from kompany.core.data_folder import FolderBusy

        folder = self._data_folder()
        # From the start, nothing in this thread is let in: opening an engine
        # for the folder, a protected change or a second restore.
        folder.begin_restore()
        try:
            with folder.exclusive(), folder.quiet(self.db):
                prepared = self.backups.prepare_restore(backup_id)
                try:
                    # A snapshot under another vault key is refused before
                    # anything in the live database changes.
                    self._refuse_snapshot_under_other_key(prepared, backup_id, actor)
                    auto_meta = self.backups.create_backup(label=f"pre-restore-{backup_id}", kind="auto")
                    self.audit.record(
                        "backup.auto_created",
                        f"Auto-pre-restore backup: {auto_meta['id']}",
                        detail={"id": auto_meta["id"], "for_restore": backup_id},
                    )
                    # Whether a login was ever there is read now, with every
                    # writer held: from the live database or the running settings.
                    token_seen = self.dashboard_token_was_set() or bool(
                        str(getattr(self.settings, "web_dashboard_token", "") or "")
                    )
                    restored_at = datetime.now(UTC).isoformat()
                    self._write_into_restore_copy(prepared, backup_id, auto_meta, actor, token_seen)
                    # From here on the live content can change: every other
                    # engine object of this folder in this process is outdated
                    # for protected changes; this engine stays usable.
                    folder.restores += 1
                    self._restore_generation = folder.restores
                    try:
                        self.backups.swap_in(prepared, self.db.conn)
                    except TimeoutError as exc:
                        raise FolderBusy(str(exc)) from exc
                finally:
                    prepared.discard()
                self._token_seen_cached = False
                return self._rebind_after_restore(meta, auto_meta, restored_at)
        finally:
            folder.end_restore()

    def _refuse_snapshot_under_other_key(self, prepared, backup_id: str, actor) -> None:
        from kompany.state.backup import OTHER_KEY_TEXT, BackupUnderOtherKey
        from kompany.state.vault_check import vault_opens_with

        recorded = prepared.meta.get("vault_key_fingerprint")
        if vault_opens_with(prepared.db, getattr(self.settings, "vault_key", ""), recorded):
            return
        try:
            self.audit.record(
                "backup.restore_refused",
                f"Restore refused: {backup_id}",
                detail={"id": backup_id, "reason": "made under another vault key",
                        **(actor.record() if actor is not None else {})},
            )
        except Exception:  # noqa: BLE001 — the refusal stands; only the log says so
            import logging

            logging.getLogger(__name__).exception("Could not write the audit row for a refused restore")
        raise BackupUnderOtherKey(OTHER_KEY_TEXT)

    def _write_into_restore_copy(self, prepared, backup_id: str, auto_meta: dict, actor, token_seen: bool) -> None:
        """The seen note and the audit row go into the copy, so they are live with it."""
        copy = prepared.db
        with copy.write_transaction():
            if token_seen:
                copy.execute(
                    """INSERT INTO company_config (key, value, updated_at)
                       VALUES (?, '1', datetime('now'))
                       ON CONFLICT(key) DO NOTHING""",
                    (self._TOKEN_SEEN_KEY,),
                )
            AuditLog(copy).record(
                "backup.restored",
                f"Backup restored: {backup_id}",
                detail={
                    "id": backup_id,
                    "auto_pre_restore_id": auto_meta["id"],
                    "restored_from": str(prepared.meta.get("path", "")),
                    **(actor.record() if actor is not None else {}),
                },
            )
        copy.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _rebind_after_restore(self, meta: dict, auto_meta: dict, restored_at: str) -> dict:
        # The connection stays: it reads the restored content. The stores are
        # made again so nothing cached from before stays.
        self.ledger = Ledger(self.db)
        self.journal = Journal(self.db)
        self.projects = Projects(self.db)
        self.memory = AgentMemory(self.db)
        self.skills = SkillStore(self.db)
        self.audit = AuditLog(self.db)
        self.debates = Debates(self.db)
        self.episodes = Episodes(self.db)
        self.health_events = HealthEvents(self.db)
        self.approvals = ApprovalRequests(self.db)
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
        self.credentials = CredentialVaultStore(self.db, self.settings.vault_key)
        self._apply_vault_credentials()
        self.tool_authorization = ToolAuthorizationStore(self.db)
        # Re-wire after backup restore: same hub instance, fresh ledger.
        self.shadow_costs = ShadowCostStore(self.db)
        self.cost_tracker = CostTracker(
            self.ledger,
            event_hub=get_event_hub(),
            settings=self.settings,
            shadow_costs=self.shadow_costs,
        )
        # Daemon tick loop (06-12-daemon-tick-loop PR1): the tick store
        # captured the OLD (now closed) Database at construction, and the
        # running Ticker holds that store instance. Swap the connection
        # in place so post-restore ticks keep recording without
        # reconstructing the ticker.
        self.daemon_ticks.db = self.db
        self.self_update_proposals.db = self.db

        return {
            **meta,
            "restored_at": restored_at,
            "auto_pre_restore_id": auto_meta["id"],
            "restart_required": True,
            "note": RESTORE_RESTART_NOTE,
        }

    def export_company(
        self,
        passphrase: str,
        out_path: str | None = None,
        handoff: bool = False,
    ) -> dict[str, Any]:
        """Export the full engine state as a passphrase-encrypted bundle.

        Bundle = live DB snapshot + config.yaml + vault master key +
        any ``*.key`` files at the data_dir root. With ``handoff=True``
        the company on THIS machine is suspended and tombstoned so two
        machines never tick the same company (the bundle's new home is
        the live one).
        """
        from pathlib import Path

        from kompany.state.export_bundle import create_bundle, write_exported_marker

        meta = create_bundle(
            self.settings.data_dir,
            passphrase,
            Path(out_path) if out_path else None,
        )
        self.audit.record(
            "export.created",
            f"Company exported to bundle: {meta['path']}",
            detail={
                "path": meta["path"],
                "size_bytes": meta["size_bytes"],
                "files": meta["files"],
                "handoff": handoff,
            },
        )
        if handoff:
            self.suspend(reason=f"exported (handoff) to {meta['path']}")
            marker = write_exported_marker(self.settings.data_dir, meta["path"])
            self.audit.record(
                "export.handoff",
                "Company handed off — this machine is tombstoned",
                detail=marker,
            )
            meta = {**meta, "handoff": True, "exported_at": marker["exported_at"]}
        return meta

    # ------------------------------------------------------------------
    # kompany doctor (#41) — offline health tree, same payload on all surfaces
    # ------------------------------------------------------------------

    def skills_list(self, agent_role: str | None = None, scopes: list[str] | None = None) -> list[dict]:
        """Skills (08-29 R3): one role's visible skills, or every skill."""
        rows = self.skills.list(agent_role, scopes) if agent_role else self.skills.list_all(scopes)
        return [{k: v for k, v in r.items() if k != "code"} | {"has_code": bool(r.get("code"))} for r in rows]

    def skill_set_scope(self, agent_role: str, name: str, scope: str) -> dict | None:
        """Widen/narrow a skill's reuse: agent → company (or back). Audited."""
        row = self.skills.set_scope(agent_role, name, scope)
        if row is not None:
            self.audit.record("skill.scope_changed", f"Skill {name!r} of {agent_role} → scope {scope}",
                              detail={"agent_role": agent_role, "name": name, "scope": scope})
        return row

    def doctor(self, persist: bool = True) -> dict:
        """Health tree: what is broken and how to fix it. No LLM.

        ``persist=True`` (the local command) also saves the report and keeps
        the doctor health event in step; ``persist=False`` writes nothing.
        """
        from kompany.core.doctor import run_doctor

        return run_doctor(self, persist=persist)
