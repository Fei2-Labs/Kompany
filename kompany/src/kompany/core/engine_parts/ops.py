"""Health events, templates, config getters, suspend/resume, backups.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations

import sqlite3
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
    "Restart Kompany (the engine or the app) now. Until then this running Kompany approves "
    "nothing, changes no protected setting and sends nothing. It also keeps every "
    "setting it had before the restore: the dashboard token, the Telegram bot and chat ids, the "
    "mobile token and also the provider keys (for example an API key that was empty before the "
    "restore stays empty). The restored settings count after the restart; a missing key before "
    "it is not a broken key."
)
BUSY_TEXT_PREFIX = "the database is busy (another program or write holds it); nothing was changed. Retry in a moment"


class RestoreNotDone(RuntimeError):
    """The restore did not happen; the data is unchanged, an additional backup exists."""

    def __init__(self, text: str, cause: BaseException, extra_backup_id: str):
        super().__init__(text)
        self.cause = cause
        self.extra_backup_id = extra_backup_id


def _not_restored(exc: BaseException, auto_meta: dict) -> BaseException:
    """The failure of a restore after its automatic backup, said truthfully."""
    from kompany.core.data_folder import FolderBusy

    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return exc
    extra = (f"Your data is unchanged; an additional backup ({auto_meta['id']}) was made before "
             "the attempt.")
    busy = isinstance(exc, TimeoutError) or (
        isinstance(exc, sqlite3.OperationalError) and ("locked" in str(exc) or "busy" in str(exc))
    )
    if busy:
        return FolderBusy(f"the database stayed busy, so the restore did not happen. {extra} "
                          "Retry in a moment")
    return RestoreNotDone(f"the restore did not happen ({type(exc).__name__}: {exc}). {extra}",
                          exc, auto_meta["id"])


class _HeldConnection:
    """The minimal Database surface AuditLog needs, on the held connection (autocommit)."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params: tuple = ()):
        return self._conn.execute(sql, params)

    def commit(self) -> None:
        pass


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

        Succeeds completely or leaves the data as it was, also when it is cut
        off:

        1. other programs: the folder's lock file is held alone (refused, with
           names, when another process holds it); in this process every
           database object is held with no transaction open (a write half way
           is waited for, never cut) and its connection is closed;
        2. SQLite's exclusive lock is taken on the live database and the list
           of processes is checked (``state/exclusive_check.py``): refused
           when anybody else has it open; from here until the swap is
           committed nobody else can read or write it;
        3. the snapshot is copied next to the live file (0600), checked and
           brought to the current schema; a snapshot under another vault key
           is refused; up to here nothing at all has changed;
        4. an automatic backup of the live database and its audit row;
        5. the seen note and the ``backup.restored`` audit row are written
           into the copy, and SQLite's online backup writes the copy into the
           live database in one transaction, through the connection that
           holds the exclusive lock.

        A failure in steps 4 and 5 leaves the data as it was; the answer says
        that an additional backup was made. Once step 5 is committed the
        answer is "restored"; a failure after it is a separate field.
        """
        from kompany.core.data_folder import FolderBusy, OTHER_PROGRAM_TEXT
        from kompany.state.exclusive_check import hold_exclusive

        folder = self._data_folder()
        # From the start, nothing in this thread is let in: opening an engine
        # for the folder, a protected change or a second restore.
        folder.begin_restore()
        try:
            with folder.exclusive(), folder.quiet():
                try:
                    hold = hold_exclusive(
                        self.db.db_path, extra_paths=[folder.lock_path] if folder.lock_path else [],
                        in_use_text=OTHER_PROGRAM_TEXT, refuse_unknown=False,
                    )
                except sqlite3.OperationalError as exc:
                    raise FolderBusy(f"{BUSY_TEXT_PREFIX}: {exc}") from exc
                try:
                    outcome = self._restore_while_held(backup_id, actor, hold)
                finally:
                    hold.release()
        finally:
            folder.end_restore()
        # The swap is committed: the restore happened. Until the restart this
        # process approves nothing, changes no protected setting, sends nothing.
        from kompany.core.restart_needed import mark_restored

        mark_restored(self.settings.data_dir, backup_id)
        folder.restores += 1
        self._restore_generation = folder.restores
        self._token_seen_cached = False
        result = {
            **meta,
            "restored": True,
            "restored_at": outcome["restored_at"],
            "auto_pre_restore_id": outcome["auto_meta"]["id"],
            "restart_required": True,
            "note": RESTORE_RESTART_NOTE,
            "other_programs": outcome["other_programs"],
            "changed_protected_settings": outcome["changed"],
            "protected_note": (
                "Log out everywhere (Settings, or kompany dashboard-logout-everywhere): an old backup "
                "brings back old login sessions. "
                + ("These protected settings differ from before the restore: "
                   + ", ".join(outcome["changed"]) + ". If one of them had been changed because it "
                   "leaked, change it again now." if outcome["changed"] else
                   "No protected setting differs from before the restore.")
            ),
        }
        if folder.lock_problem:
            result["folder_lock"] = folder.lock_problem
        problems = []
        try:
            self._rebind_after_restore()
        except Exception as exc:  # noqa: BLE001 — the restore happened; say what failed after it
            import logging

            logging.getLogger(__name__).exception("A step after the restore failed")
            problems.append(f"{type(exc).__name__}: {exc}")
        try:
            get_event_hub().publish("audit.backup.restored", outcome["event"])
        except Exception:  # noqa: BLE001 — best-effort live feed
            pass
        if problems:
            result["after_restore_error"] = (
                "restored; restart Kompany; this step after the restore failed: " + "; ".join(problems)
            )
        return result

    def _restore_while_held(self, backup_id: str, actor, hold) -> dict:
        """Steps 3 to 5, with SQLite's exclusive lock held by ``hold.conn``."""
        import logging

        from kompany.core.data_folder import FolderBusy

        report = hold.report
        other_programs = {"checked": report.status, "unreadable": report.unreadable}
        if report.status == "unknown":
            other_programs["note"] = (
                f"Other programs could not be checked ({report.error}); the database lock protected "
                "the restore. Stop every program that uses this data folder before you restart"
            )
            logging.getLogger(__name__).warning("Restore: %s", other_programs["note"])
        live_audit = AuditLog(_HeldConnection(hold.conn))
        try:
            prepared = self.backups.prepare_restore(backup_id)
        except sqlite3.OperationalError as exc:
            raise FolderBusy(f"{BUSY_TEXT_PREFIX}: {exc}") from exc
        try:
            # A snapshot under another vault key is refused before anything
            # in the live database changes.
            self._refuse_snapshot_under_other_key(prepared, backup_id, actor, live_audit)
            auto_meta = self.backups.create_backup(
                label=f"pre-restore-{backup_id}", kind="auto", source=hold.conn,
            )
            try:
                live_audit.record(
                    "backup.auto_created",
                    f"Auto-pre-restore backup: {auto_meta['id']}",
                    detail={"id": auto_meta["id"], "for_restore": backup_id},
                )
                # Whether a login was ever there is read now, with every
                # writer held: from the live database or the running settings.
                seen_row = hold.conn.execute(
                    "SELECT 1 FROM company_config WHERE key = ?", (self._TOKEN_SEEN_KEY,)
                ).fetchone()
                token_seen = seen_row is not None or bool(
                    str(getattr(self.settings, "web_dashboard_token", "") or "")
                )
                changed = self._protected_settings_that_differ(hold.conn, prepared.db)
                restored_at = datetime.now(UTC).isoformat()
                event = self._write_into_restore_copy(prepared, backup_id, auto_meta, actor, token_seen)
                self.backups.swap_in(prepared, hold.conn)
            except BaseException as exc:
                raise _not_restored(exc, auto_meta) from exc
        finally:
            prepared.discard()
        return {"restored_at": restored_at, "auto_meta": auto_meta, "event": event,
                "other_programs": other_programs, "changed": changed}

    def _protected_settings_that_differ(self, live_conn, copy_db) -> list[str]:
        """Names (never values) of protected settings whose restored value differs from the live one."""
        from cryptography.fernet import Fernet, InvalidToken

        from kompany.core.approval_identity import PROTECTED_CREDENTIALS

        try:
            fernet = Fernet(str(self.settings.vault_key).encode("utf-8"))
        except (ValueError, TypeError):
            return sorted(PROTECTED_CREDENTIALS)  # cannot compare: name them all

        def values(rows) -> dict[str, bytes | None]:
            out = {}
            for name, ciphertext in rows:
                if name in PROTECTED_CREDENTIALS:
                    try:
                        out[name] = fernet.decrypt(str(ciphertext).encode("utf-8"))
                    except InvalidToken:
                        out[name] = None
            return out

        sql = "SELECT name, ciphertext FROM credential_vault"
        live = values(live_conn.execute(sql).fetchall())
        restored = values([(r["name"], r["ciphertext"]) for r in copy_db.execute(sql).fetchall()])
        return sorted(n for n in PROTECTED_CREDENTIALS if live.get(n) != restored.get(n))

    def _refuse_snapshot_under_other_key(self, prepared, backup_id: str, actor, live_audit) -> None:
        from kompany.state.backup import BackupUnderOtherKey, refuse_unless_vault_opens

        recorded = prepared.meta.get("vault_key_fingerprint")
        try:
            refuse_unless_vault_opens(prepared.db, getattr(self.settings, "vault_key", ""), recorded)
            return
        except BackupUnderOtherKey as refusal:
            refused = refusal
        try:
            live_audit.record(
                "backup.restore_refused",
                f"Restore refused: {backup_id}",
                detail={"id": backup_id, "reason": "damaged or mixed vault" if type(refused).__name__ == "BackupVaultDamaged" else "made under another vault key",
                        **(actor.record() if actor is not None else {})},
            )
        except Exception:  # noqa: BLE001 — the refusal stands; only the log says so
            import logging

            logging.getLogger(__name__).exception("Could not write the audit row for a refused restore")
        raise refused

    def _write_into_restore_copy(self, prepared, backup_id: str, auto_meta: dict, actor,
                                 token_seen: bool) -> dict:
        """The seen note and the audit row go into the copy, so they are live with it.

        The row is written without the live event; the caller publishes the
        returned event only after the swap is committed.
        """
        import json as _json

        from kompany.core.run_context import current_run_id

        copy = prepared.db
        detail = {
            "id": backup_id,
            "auto_pre_restore_id": auto_meta["id"],
            "restored_from": str(prepared.meta.get("path", "")),
            **(actor.record() if actor is not None else {}),
        }
        action = f"Backup restored: {backup_id}"
        run_id = current_run_id()
        with copy.write_transaction():
            if token_seen:
                copy.execute(
                    """INSERT INTO company_config (key, value, updated_at)
                       VALUES (?, '1', datetime('now'))
                       ON CONFLICT(key) DO NOTHING""",
                    (self._TOKEN_SEEN_KEY,),
                )
            copy.execute(
                """INSERT INTO audit_log (event_type, agent_role, action, detail, directive_id,
                   project_id, run_id) VALUES (?, NULL, ?, ?, NULL, NULL, ?)""",
                ("backup.restored", action, _json.dumps(detail), run_id),
            )
        copy.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"event_type": "backup.restored", "action": action, "agent_role": None,
                "detail": _json.dumps(detail), "directive_id": None, "project_id": None, "run_id": run_id}

    def _rebind_after_restore(self) -> None:
        # The connections were closed for the restore and reopen on next use.
        # The stores are made again so nothing cached from before stays.
        # Settings from the restored vault are NOT put into the running
        # engine (not even into empty ones): they count after the restart.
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
        # The vault key stays the one chosen at start (a restore refuses a
        # backup whose stored credentials the key does not open).
        self.credentials = CredentialVaultStore(self.db, self.settings.vault_key)
        self.tool_authorization = ToolAuthorizationStore(self.db)
        # Re-wire after backup restore: same hub instance, fresh ledger.
        self.shadow_costs = ShadowCostStore(self.db)
        self.cost_tracker = CostTracker(
            self.ledger,
            event_hub=get_event_hub(),
            settings=self.settings,
            shadow_costs=self.shadow_costs,
        )
        # The running ticker holds its stores: point them at the same Database.
        self.daemon_ticks.db = self.db
        self.self_update_proposals.db = self.db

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
