"""ModelSource/founder/anima/workspaces/channels/credentials/tool surfaces.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations

from typing import Any

from kompany.state.credentials import CredentialVaultStore
from kompany.state.models import ApprovalRequest, ApprovalStatus

_UNSET = object()



class FounderSurfacesMixin:
    # ----- ModelSource founder surface (06-11-harness-execution-leg PR5b)
    # Thin wrappers — logic lives in ``core/model_source_ops.py``.

    def get_model_source(self) -> dict | None:
        """Active model source as a plain dict; ``None`` = legacy billing."""
        from kompany.core import model_source_ops

        return model_source_ops.get_model_source(self)

    def set_model_source(self, payload: dict | None) -> dict:
        """Set (or clear, with ``None``) the active model source."""
        from kompany.core import model_source_ops

        return model_source_ops.set_model_source(self, payload)

    def detect_agent_clis(self) -> dict:
        """Probe PATH for agent CLIs that unlock zero-key model sources."""
        from kompany.core import model_source_ops

        return model_source_ops.detect_agent_clis()

    # ----- Founder profile + rules (#6/#7)
    # Thin wrappers — logic lives in ``core/founder_config.py``.

    def get_founder_profile(self) -> dict | None:
        """Founder profile dict (address/comms prefs); ``None`` = unset."""
        from kompany.core import founder_config

        return founder_config.get_founder_profile(self)

    def set_founder_profile(self, payload: dict | None) -> dict:
        """Merge-set (or clear, with ``None``) the founder profile."""
        from kompany.core import founder_config

        return founder_config.set_founder_profile(self, payload)

    def get_founder_rules(self) -> dict | None:
        """Founder rules dict (``{hard, soft}``); ``None`` = unset."""
        from kompany.core import founder_config

        return founder_config.get_founder_rules(self)

    def set_founder_rules(self, payload: dict | None) -> dict:
        """Merge-set (or clear, with ``None``) the founder rules."""
        from kompany.core import founder_config

        return founder_config.set_founder_rules(self, payload)

    # ----- Anima persona surface (06-12-anima-persona PRD D5)
    # Thin wrappers — logic lives in ``core/anima.py``.

    def anima_state(self, persist: bool = True) -> dict:
        """Current persona state (valence, energy, tone, last_diary_date)."""
        from kompany.core import anima

        return anima.anima_state_op(self, persist=persist)

    def anima_diary_list(self, limit: int = 30) -> list[dict]:
        """Most recent diary entries, newest first."""
        from kompany.core import anima

        return anima.anima_diary_list_op(self, limit=limit)

    # ----- Workspaces (issue #15, multi-brand). Thin wrappers — logic
    # lives in ``config/workspaces.py``. A workspace IS a data dir;
    # switching only flips the registry — callers (REST switch endpoint,
    # CLI) must rebuild their engine so stores rebind to the new dir.

    def workspaces_list(self) -> dict:
        """Registry payload: active name, env_override flag, entries."""
        from kompany.config import workspaces

        return workspaces.workspaces_list()

    def workspace_switch(self, name: str) -> dict:
        """Mark ``name`` active. THIS engine instance stays bound to its
        original data dir — the payload says so honestly: callers must
        re-init (REST calls ``reset_engine()``; CLI exits anyway).

        ``restart_required`` is True when ``KOMPANY_DATA_DIR`` pins the
        process to a dir the registry cannot change (daemon plist), or
        for any long-lived consumer that cannot rebuild its engine."""
        import os

        from kompany.config import workspaces

        entry = workspaces.set_active(name)
        entry["restart_required"] = bool(
            os.environ.get("KOMPANY_DATA_DIR", "").strip()
        )
        return entry

    def workspace_create(self, name: str, label: str = "") -> dict:
        """Create + register a fresh workspace dir (not yet active)."""
        from kompany.config import workspaces

        return workspaces.create(name, label=label)

    # ----- Channels surface (06-12-channels PRD D5)
    # Thin wrappers — logic lives in ``channels/ops.py``.

    def channels_status(self) -> dict:
        """Adapter health (telegram worker, email poller) + outbox counts."""
        from kompany.channels import ops as channel_ops

        return channel_ops.channels_status_op(self)

    def outbox_list(self, limit: int = 20) -> list[dict]:
        """Most recent channel outbox rows, newest first."""
        from kompany.channels import ops as channel_ops

        return channel_ops.outbox_list_op(self, limit=limit)

    def list_credentials(self) -> list[dict]:
        return [entry.model_dump(mode="json") for entry in self.credentials.list()]

    def _data_folder(self):
        """The shared state of this engine's data folder (``core/data_folder.py``).

        The one the engine opened with; engines built without ``__init__``
        (tests) look it up.
        """
        folder = self.__dict__.get("_folder")
        if folder is None:
            from kompany.core.data_folder import data_folder

            folder = data_folder(self.settings.data_dir)
        return folder

    def _protected_settings_lock(self):
        """The lock of this data folder, shared by every engine object in this process.

        Changes of login, chat and vault settings, restores and the opening
        of an engine's database for the same folder run one after the other.
        """
        return self._data_folder().lock

    def _refuse_if_restore_runs_here(self) -> None:
        """In the thread that runs a restore of this folder, refuse at once.

        The lock is reentrant, so it would let the same thread in. Only the
        log says so: the database is being replaced.
        """
        from kompany.core.approval_identity import RESTORE_RUNNING_TEXT, RestoreRunning

        if self._data_folder().restore_running_here():
            import logging

            logging.getLogger(__name__).warning("Refused during a restore in the same thread: %s",
                                                RESTORE_RUNNING_TEXT)
            raise RestoreRunning(RESTORE_RUNNING_TEXT)

    def _refuse_if_outdated(self, actor, setting: str, verb: str) -> None:
        """Refuse when a backup was restored after this engine opened its database.

        Call with the folder lock held. The audit row is written through a
        fresh connection, because this engine's connection is from before
        the restore.
        """
        from kompany.core.approval_identity import PROTECTED_SETTING, EngineOutdated

        opened_at = getattr(self, "_restore_generation", None)
        if opened_at is None:  # built without __init__ (tests): nothing to compare
            return
        if opened_at == self._data_folder().restores:
            return
        reason = ("a backup was restored meanwhile in this process; this engine still uses the "
                  "database from before. Open the engine again (restart the app or the engine) and retry")
        from kompany.state.audit import AuditLog
        from kompany.state.database import Database

        try:
            fresh = Database(self.settings.data_dir)
            try:
                AuditLog(fresh).record(
                    "approval.refused",
                    f"Refused {PROTECTED_SETTING} from {actor.entrance}",
                    detail={"action": PROTECTED_SETTING, **actor.record(), "reason": reason,
                            "setting": setting, "change": verb},
                )
            finally:
                fresh.close()
        except Exception:  # noqa: BLE001 — e.g. a restore that failed half way; the refusal stands
            import logging

            logging.getLogger(__name__).exception("Could not write the audit row for a refused change")
        raise EngineOutdated(reason)

    def _protected_change(self, setting: str, actor, verb: str, write):
        """Check the actor and write in one transaction; refuse with an audit row.

        The check runs where the value is written, under the database write
        lock, so a login removed or a second request in between cannot get
        around it. Audit rows name the setting and the entrance, never a value.
        When the write fails and is rolled back, the running settings keep
        their values from before.
        """
        from kompany.core.approval_identity import PROTECTED_SETTING, require_actor

        actor = require_actor(actor)
        self._refuse_if_restore_runs_here()
        with self._protected_settings_lock():
            self._refuse_if_outdated(actor, setting, verb)
            saved_value = getattr(self.settings, setting, _UNSET)
            saved_store = self.credentials
            saved_store_key = getattr(saved_store, "vault_key", None)
            saved_seen = getattr(self, "_token_seen_cached", False)
            try:
                with self.db.write_transaction():
                    reason = self.authority_reason(actor, PROTECTED_SETTING)
                    if reason is None:
                        return write(actor)
            except BaseException:
                if saved_value is not _UNSET:
                    try:
                        setattr(self.settings, setting, saved_value)
                    except (ValueError, TypeError):
                        pass
                self.credentials = saved_store
                if saved_store_key is not None:
                    saved_store.vault_key = saved_store_key
                self._token_seen_cached = saved_seen
                raise
            self.refuse(actor, PROTECTED_SETTING, reason, detail={"setting": setting, "change": verb})
        raise AssertionError("refuse() always raises")  # pragma: no cover

    def check_protected_setting(self, name: str, actor, verb: str = "set") -> None:
        """Refuse early, with an audit row, when ``actor`` may not change ``name``.

        Only a courtesy for routes that do slow work first; the write itself
        checks again (:meth:`set_credential`).
        """
        from kompany.core.approval_identity import PROTECTED_CREDENTIALS, PROTECTED_SETTING, require_actor

        if name not in PROTECTED_CREDENTIALS:
            return
        self.check_authority(require_actor(actor), PROTECTED_SETTING, detail={"setting": name, "change": verb})

    def set_credential(self, name: str, value: str, *, actor=None) -> dict:
        """Store a credential. Login and chat settings need an allowed ``actor``."""
        from kompany.core.approval_identity import PROTECTED_CREDENTIALS

        if name in PROTECTED_CREDENTIALS:
            return self._protected_change(name, actor, "set", lambda who: self._store_credential(name, value, who))
        return self._store_credential(name, value, None)

    def _store_credential(self, name: str, value: str, actor) -> dict:
        entry = self.credentials.set(name, value)
        if name == "web_dashboard_token" and value:
            self.remember_dashboard_token()
        # Always apply live — this is an explicit, user-initiated write
        # (API/CLI/UI), so it must take effect immediately even when the
        # field was already populated from an env var or config.yaml at
        # boot. Unlike boot-time ``_apply_vault_credentials()`` (which
        # intentionally leaves env/YAML values alone), a live credential
        # update with no visible effect is just a silent bug: the vault
        # would report the new value while the running engine keeps using
        # the stale one. Some ``ALLOWED_CREDENTIALS`` (smtp_*, resend_*,
        # openai_oauth_tokens, ...) aren't declared ``KompanySettings``
        # fields, so ``setattr`` raises ``ValueError`` for those — vault
        # storage remains the source of truth for those either way.
        try:
            setattr(self.settings, name, value)
        except (ValueError, TypeError):
            pass
        detail = {"name": name}
        if actor is not None:
            detail.update(actor.record())
        self.audit.record(
            "credential_vault.updated",
            f"Credential updated: {name}",
            detail=detail,
        )
        return entry.model_dump(mode="json")

    def delete_credential(self, name: str, *, actor=None) -> dict:
        """Delete a credential. Login and chat settings need an allowed ``actor``."""
        from kompany.core.approval_identity import PROTECTED_CREDENTIALS

        if name in PROTECTED_CREDENTIALS:
            return self._protected_change(name, actor, "delete", lambda who: self._remove_credential(name, who))
        return self._remove_credential(name, None)

    def _remove_credential(self, name: str, actor) -> dict:
        result = self.credentials.delete(name)
        detail = {"name": name, "deleted": result["deleted"]}
        if actor is not None:
            detail.update(actor.record())
        self.audit.record(
            "credential_vault.deleted",
            f"Credential deleted: {name}",
            detail=detail,
        )
        return result

    def rotate_credential_key(self, new_vault_key: str, *, actor) -> dict:
        """Re-encrypt the vault under a new key and store that key (needs an allowed ``actor``).

        The key file and, when it holds the current key, the keychain entry
        change with the vault, in an order where a failure or a crash at any
        step leaves a stored key that opens the vault
        (``state/vault_rotation.py``). A key from ``KOMPANY_VAULT_KEY`` (or
        handed to the engine directly) cannot be changed here: refused.
        Other programs and engine objects on the same data folder keep the
        old key until they are started again; their vault writes are refused
        meanwhile.
        """
        from kompany.core.approval_identity import (
            PROTECTED_SETTING,
            VAULT_KEY_FROM_ENVIRONMENT_TEXT,
            VaultKeyRotationRefused,
            require_actor,
        )
        from kompany.state.credentials import CredentialVaultError
        from kompany.state.vault_rotation import is_valid_key, key_file_lock

        actor = require_actor(actor)
        self._refuse_if_restore_runs_here()
        # Courtesy check first, so an entrance that may not rotate hears that,
        # not where the key lives; the write checks again in its transaction.
        self.check_authority(actor, PROTECTED_SETTING, detail={"setting": "vault_key", "change": "rotate"})
        state: dict = {}
        # Folder lock before key lock, the same order as everywhere else.
        with self._protected_settings_lock(), key_file_lock(self.settings.data_dir):
            self._refuse_if_outdated(actor, "vault_key", "rotate")
            if getattr(self, "_vault_key_source", None) == "given":
                self._refuse_rotation(actor, "the vault key comes from the environment")
                raise VaultKeyRotationRefused(VAULT_KEY_FROM_ENVIRONMENT_TEXT)
            if not is_valid_key(new_vault_key):
                raise CredentialVaultError("the new vault key is not a valid key")
            if new_vault_key == self.settings.vault_key:
                raise CredentialVaultError("the new vault key is the same as the current one")
            try:
                result = self._protected_change(
                    "vault_key", actor, "rotate",
                    lambda who: self._rotate_vault_and_stored_key(new_vault_key, who, state),
                )
            except BaseException:
                self._undo_prepared_rotation(state)
                raise
            self._place_new_key_file(state, actor)
        return result

    def _refuse_rotation(self, actor, reason: str) -> None:
        try:
            self.audit.record(
                "credential_vault.key_rotation_refused",
                "Vault key rotation refused",
                detail={"reason": reason, **actor.record()},
            )
        except Exception:  # noqa: BLE001 — the refusal stands; only the log says so
            import logging

            logging.getLogger(__name__).exception("Could not write the audit row for a refused rotation")

    def _rotate_vault_and_stored_key(self, new_vault_key: str, actor, state: dict) -> dict:
        """Steps 1 to 3 of a rotation; runs inside the protected write transaction."""
        from kompany.state.credentials import KEY_CHANGED_ELSEWHERE_TEXT, CredentialVaultError
        from kompany.state.vault_keys import get_vault_key_from_keychain, set_vault_key_in_keychain
        from kompany.state.vault_rotation import KeyPaths, read_key_file, write_key_file, fsync_folder

        old_key = self.settings.vault_key
        paths = KeyPaths(self.settings.data_dir)
        on_disk = read_key_file(paths.key)
        if on_disk is not None and on_disk != old_key:
            raise CredentialVaultError(KEY_CHANGED_ELSEWHERE_TEXT)
        if paths.new.exists() or paths.old.exists():
            raise CredentialVaultError(
                "an earlier vault key rotation was cut off; restart the engine so it is finished "
                "or undone, then rotate again"
            )
        service = getattr(self.settings, "vault_keychain_service", "kompany")
        account = getattr(self.settings, "vault_keychain_account", "vault-master-key")
        state.update(paths=paths, old_key=old_key, new_key=new_vault_key, service=service, account=account)

        # 1. Both keys on disk before anything else changes.
        write_key_file(paths.old, old_key)
        state["old_written"] = True
        write_key_file(paths.new, new_vault_key)
        state["new_written"] = True
        fsync_folder(paths.folder)

        # 2. The keychain, when it holds the current key (or is the source).
        keychain = get_vault_key_from_keychain(service, account)
        source = getattr(self, "_vault_key_source", None)
        if keychain == old_key or (source == "keychain" and keychain is not None):
            state["keychain_touched"] = True
            stored = set_vault_key_in_keychain(new_vault_key, service, account)
            if not stored or get_vault_key_from_keychain(service, account) != new_vault_key:
                raise CredentialVaultError(
                    "the new vault key could not be stored in the keychain; nothing was changed"
                )
            keychain_result = "changed"
        elif keychain is None:
            keychain_result = "not used"
        else:
            keychain_result = "holds another key; not changed"

        # 3. Vault rows, fingerprint and audit row in this one transaction.
        result = self._reencrypt_vault(new_vault_key)
        self.audit.record(
            "credential_vault.key_rotated",
            "Credential vault key rotated",
            detail={"rotated": result["rotated"], "names": result["names"],
                    "keychain": keychain_result, **actor.record()},
        )
        result = dict(result)
        result.update({
            "key_file": str(paths.key),
            "previous_key_file": str(paths.previous),
            "keychain": keychain_result,
            "note": ("The new key is stored in the key file. The key before it is kept in "
                     f"{paths.previous.name} for backups made under it. Other programs that use "
                     "this data folder must be restarted."),
        })
        return result

    def _undo_prepared_rotation(self, state: dict) -> None:
        """Undo steps 1 and 2 after a failure before the commit."""
        import logging

        from kompany.state.vault_keys import get_vault_key_from_keychain, set_vault_key_in_keychain
        from kompany.state.vault_rotation import remove_file

        paths = state.get("paths")
        if paths is None:
            return
        keep_new = False
        if state.get("keychain_touched") and (
            get_vault_key_from_keychain(state["service"], state["account"]) != state["old_key"]
        ):
            if not set_vault_key_in_keychain(state["old_key"], state["service"], state["account"]):
                # The next start sees .new, finds the old key still opens the
                # vault and puts it back into the keychain.
                keep_new = True
                logging.getLogger(__name__).error(
                    "The vault key rotation failed and the old key could not be put back into the "
                    "keychain; the next start will try again"
                )
        if not keep_new:
            if state.get("new_written"):
                remove_file(paths.new)
            if state.get("old_written"):
                remove_file(paths.old)

    def _place_new_key_file(self, state: dict, actor) -> None:
        """Step 4: the committed new key becomes the key file."""
        import logging

        from kompany.state.vault_rotation import replace_file

        paths = state["paths"]
        try:
            replace_file(paths.new, paths.key)
        except BaseException as exc:
            self._roll_back_committed_rotation(state, actor, exc)
            raise
        try:
            replace_file(paths.old, paths.previous)
        except OSError:
            logging.getLogger(__name__).warning(
                "The vault key was rotated, but the old key could not be moved to %s; it stays in %s",
                paths.previous.name, paths.old.name,
            )

    def _roll_back_committed_rotation(self, state: dict, actor, exc: BaseException) -> None:
        """The key file could not be replaced: re-encrypt the vault back to the old key."""
        import logging

        from kompany.state.credentials import CredentialVaultError
        from kompany.state.vault_keys import set_vault_key_in_keychain
        from kompany.state.vault_rotation import remove_file

        log = logging.getLogger(__name__)
        old_key = state["old_key"]
        try:
            with self.db.write_transaction():
                self._reencrypt_vault(old_key)
                self.audit.record(
                    "credential_vault.key_rotation_rolled_back",
                    "Vault key rotation rolled back: the key file could not be replaced",
                    detail={"error": type(exc).__name__, **actor.record()},
                )
        except BaseException:
            log.exception("The vault key file could not be replaced and the vault could not be "
                          "re-encrypted back; %s holds the new key and the next start uses it",
                          state["paths"].new.name)
            raise CredentialVaultError(
                "the vault was re-encrypted, but the key file could not be replaced and the vault "
                "could not be changed back. The new key is kept next to the key file and the next "
                "start finishes the rotation"
            ) from exc
        if state.get("keychain_touched") and not set_vault_key_in_keychain(
            old_key, state["service"], state["account"]
        ):
            log.error("Rotation rolled back, but the keychain entry still holds the new key; "
                      "the next start puts the old key back")
            raise CredentialVaultError(
                "the key file could not be replaced, so the vault was changed back to the old key; "
                "nothing else changed"
            ) from exc
        remove_file(state["paths"].new)
        remove_file(state["paths"].old)
        raise CredentialVaultError(
            "the key file could not be replaced, so the vault was changed back to the old key; "
            "nothing changed"
        ) from exc

    def _reencrypt_vault(self, new_vault_key: str) -> dict:
        result = self.credentials.rotate_key(new_vault_key)
        self.settings.vault_key = new_vault_key
        self.credentials = CredentialVaultStore(self.db, self.settings.vault_key)
        return result

    def list_tool_policies(self, agent_role: str | None = None) -> list[dict]:
        """List tool authorization policies."""
        return [
            policy.model_dump(mode="json")
            for policy in self.tool_authorization.list(agent_role=agent_role)
        ]

    def set_tool_policy(
        self,
        agent_role: str,
        tool_name: str,
        allowed: bool,
        reason: str = "",
        requires_approval: bool = False,
        *,
        actor,
    ) -> dict:
        """Create or update a tool authorization policy.

        Tightening is open to every entrance. Loosening (allowing a tool, or
        dropping its approval step) goes through the engine's approval check.
        """
        from kompany.core.approval_identity import POLICY_LOOSEN, require_actor

        actor = require_actor(actor)
        refused: str | None = None
        # Reading the policy, judging the change and writing it (with its
        # audit row) is one transaction, so the judgement always matches the
        # policy that is actually replaced, also across processes.
        with self.db.write_transaction():
            current = self.tool_authorization.get(agent_role, tool_name)
            loosens = bool(allowed) and (
                current is None
                or not current.allowed
                or (current.requires_approval and not requires_approval)
            )
            before = (
                {"allowed": current.allowed, "requires_approval": current.requires_approval}
                if current is not None else None
            )
            after = {"allowed": bool(allowed), "requires_approval": bool(requires_approval)}
            if loosens:
                for part in (agent_role, tool_name):
                    if not str(part or "").strip() or any(c in str(part) for c in "*?[]"):
                        raise ValueError("loosen one role and one tool at a time; wildcards are not accepted")
                refused = self.authority_reason(actor, POLICY_LOOSEN)
            if refused is None:
                policy = self.tool_authorization.set(
                    agent_role=agent_role,
                    tool_name=tool_name,
                    allowed=allowed,
                    reason=reason,
                    requires_approval=requires_approval,
                )
                payload = policy.model_dump(mode="json")
                self.audit.record(
                    "tool_authorization.policy_updated",
                    f"Tool policy updated for {agent_role}:{tool_name}",
                    detail={**payload, "actor": actor.record(), "loosened": loosens,
                            "before": before, "after": after},
                    agent_role=agent_role,
                )
        if refused is not None:
            self.refuse(
                actor, POLICY_LOOSEN, refused,
                detail={"agent_role": agent_role, "tool_name": tool_name, "before": before, "after": after},
            )
        if loosens and actor.delegated:
            self._notify_delegated_loosening(agent_role, tool_name, actor, before, after)
        return payload

    def _notify_delegated_loosening(self, agent_role, tool_name, actor, before, after) -> None:
        """Tell the founder: a Needs You card, and Telegram when configured."""
        from kompany.state.models import ApprovalRequest

        summary = (
            f"Tool policy loosened for the founder by {actor.delegate}: "
            f"{agent_role} / {tool_name} (verbal, unsigned)"
        )
        self.approvals.create(ApprovalRequest(
            action_type="system_alert",
            summary=summary,
            payload={
                "source": f"policy-loosened:{agent_role}:{tool_name}",
                "message": "Undo with `kompany tool-policy-undo "
                           f"{agent_role} {tool_name}` or POST /tools/policies/undo-loosening.",
                "agent_role": agent_role,
                "tool_name": tool_name,
                "before": before,
                "after": after,
                "by": actor.delegate,
                "owner_words": actor.owner_words,
            },
            requested_by="system",
            severity="high",
        ))
        try:
            self.dispatch_notifications(
                [{"kind": "policy_loosened", "summary": summary, "severity": "high"}],
                adapter="auto",
            )
        except Exception:  # noqa: BLE001 — the card above is the durable notice
            pass

    def list_loosened_policies(self) -> list[dict]:
        """Policies whose latest change was a loosening done for the founder."""
        latest: dict[tuple[str, str], dict] = {}
        rows = self.db.execute(
            "SELECT detail, timestamp FROM audit_log WHERE event_type = 'tool_authorization.policy_updated' "
            "ORDER BY id DESC"
        ).fetchall()
        import json as _json

        for row in rows:
            try:
                detail = _json.loads(row["detail"]) if isinstance(row["detail"], str) else (row["detail"] or {})
            except ValueError:
                continue
            key = (str(detail.get("agent_role")), str(detail.get("tool_name")))
            if key in latest:
                continue
            latest[key] = {**detail, "at": row["timestamp"]}
        out = []
        for (role, tool), detail in latest.items():
            who = detail.get("actor") or {}
            if detail.get("loosened") and who.get("on_behalf_of"):
                out.append({
                    "agent_role": role,
                    "tool_name": tool,
                    "by": who.get("by"),
                    "on_behalf_of": who.get("on_behalf_of"),
                    "signed": who.get("signed", False),
                    "owner_words": who.get("owner_words"),
                    "before": detail.get("before"),
                    "after": detail.get("after"),
                    "at": detail.get("at"),
                })
        return sorted(out, key=lambda r: r["at"] or "", reverse=True)

    def undo_policy_loosening(self, agent_role: str, tool_name: str, *, actor) -> dict:
        """Put a policy back to what it was before a loosening done for the founder.

        Undoing only tightens, so every entrance may do it.
        """
        match = next(
            (r for r in self.list_loosened_policies()
             if r["agent_role"] == agent_role and r["tool_name"] == tool_name),
            None,
        )
        if match is None:
            raise ValueError(f"No loosening done for the founder is open for {agent_role}/{tool_name}")
        before = match.get("before") or {"allowed": False, "requires_approval": True}
        payload = self.set_tool_policy(
            agent_role, tool_name, bool(before["allowed"]),
            reason="undo loosening done for the founder",
            requires_approval=bool(before["requires_approval"]),
            actor=actor,
        )
        self.audit.record(
            "tool_authorization.loosening_undone",
            f"Undid loosening of {agent_role}:{tool_name}",
            detail={"agent_role": agent_role, "tool_name": tool_name, "restored": before,
                    "undone_by": actor.record()},
            agent_role=agent_role,
        )
        return payload

    def authorize_tool(
        self,
        agent_role: str,
        tool_name: str,
        purpose: str = "",
    ) -> dict:
        """Check whether an agent role may use a named tool."""
        from kompany.state.models import ToolAuthorizationResult

        policy = self.tool_authorization.get(agent_role, tool_name)
        allowed = bool(policy and policy.allowed)
        reason = (
            policy.reason
            if policy
            else "No policy exists for this agent role and tool."
        )
        status = "allowed" if allowed else "denied"
        if allowed and policy and policy.requires_approval:
            status = "approval_required"
        result = ToolAuthorizationResult(
            agent_role=agent_role,
            tool_name=tool_name,
            allowed=allowed,
            status=status,
            reason=reason,
        ).model_dump(mode="json")
        self.audit.record(
            f"tool_authorization.{status}",
            f"Tool authorization {status}: {agent_role} -> {tool_name}",
            detail={**result, "purpose": purpose},
            agent_role=agent_role,
        )
        return result

    def use_tool(
        self,
        agent_role: str,
        tool_name: str,
        purpose: str = "",
        arguments: dict | None = None,
        handler=None,
        approval_id: str | None = None,
    ) -> dict:
        """Authorize and optionally execute a tool through the engine gate."""
        from kompany.state.models import ApprovalRequest, ApprovalStatus, ToolAuthorizationResult

        auth = self.authorize_tool(agent_role, tool_name, purpose=purpose)
        if not auth["allowed"]:
            return auth
        if auth["status"] == "approval_required":
            approval = self._matching_tool_use_approval(
                approval_id,
                agent_role,
                tool_name,
                purpose,
            )
            if not approval or approval.status != ApprovalStatus.APPROVED:
                request = approval or self.approvals.create(ApprovalRequest(
                    action_type="tool_use",
                    summary=f"Approve tool use: {agent_role} -> {tool_name}",
                    payload={
                        "agent_role": agent_role,
                        "tool_name": tool_name,
                        "purpose": purpose,
                    },
                    requested_by="ToolAuthorizationGate",
                    severity="critical",
                ))
                result = ToolAuthorizationResult(
                    agent_role=agent_role,
                    tool_name=tool_name,
                    allowed=True,
                    status="approval_required",
                    reason=auth["reason"],
                    approval_id=request.id,
                ).model_dump(mode="json")
                if approval is None:
                    self.audit.record(
                        "tool_authorization.approval_requested",
                        f"Tool use approval requested: {agent_role} -> {tool_name}",
                        detail={
                            "agent_role": agent_role,
                            "tool_name": tool_name,
                            "purpose": purpose,
                            "approval_id": request.id,
                        },
                        agent_role=agent_role,
                    )
                return result
        if handler is None:
            return ToolAuthorizationResult(
                agent_role=agent_role,
                tool_name=tool_name,
                allowed=True,
                status="allowed",
                reason=auth["reason"],
                approval_id=approval_id,
            ).model_dump(mode="json")
        try:
            output = handler(arguments or {})
        except Exception as exc:
            failure = ToolAuthorizationResult(
                agent_role=agent_role,
                tool_name=tool_name,
                allowed=True,
                status="failed",
                reason=f"{type(exc).__name__}: tool execution failed",
            ).model_dump(mode="json")
            self.audit.record(
                "tool_authorization.execution_failed",
                f"Tool execution failed: {agent_role} -> {tool_name}",
                detail=failure,
                agent_role=agent_role,
            )
            return failure
        executed = ToolAuthorizationResult(
            agent_role=agent_role,
            tool_name=tool_name,
            allowed=True,
            status="executed",
            reason=auth["reason"],
            approval_id=approval_id,
            result=output if isinstance(output, dict) else {"value": output},
        ).model_dump(mode="json")
        self.audit.record(
            "tool_authorization.executed",
            f"Tool executed: {agent_role} -> {tool_name}",
            detail={k: v for k, v in executed.items() if k != "result"},
            agent_role=agent_role,
        )
        return executed

    def _matching_tool_use_approval(
        self,
        approval_id: str | None,
        agent_role: str,
        tool_name: str,
        purpose: str,
    ):
        if not approval_id:
            return None
        request = self.approvals.get(approval_id)
        if request is None or request.action_type != "tool_use":
            return None
        payload = request.payload or {}
        if (
            payload.get("agent_role") == agent_role
            and payload.get("tool_name") == tool_name
            and payload.get("purpose", "") == purpose
        ):
            return request
        return None

    # ------------------------------------------------------------------
    # Deferred tool actions (#5) — propose → approval queue → execute
    # ------------------------------------------------------------------

    def _tool_registry(self) -> dict:
        """Map tool name → Tool instance (loader: builtins + plugins)."""
        from kompany.core import tool_actions

        return {
            name: entry["tool"]
            for name, entry in tool_actions.tool_registry(self).items()
        }

    def tools_list(self) -> list[dict]:
        """Registered tools with side_effect / tier / connection state."""
        from kompany.core import tool_actions

        return tool_actions.tools_list(self)

    def integrations_list(self) -> list[dict]:
        """Registered integrations with required credentials + connection
        state. Same shape on REST ``GET /integrations``, MCP
        ``kompany_integrations`` and the SDK (#8)."""
        from kompany.core import tool_actions

        return tool_actions.integrations_list(self)

    def execute_tool(self, tool_name: str, inputs: dict) -> dict:
        """Inline execution — read-only zero-cost tools only. Anything
        side-effecting or paid is refused with ``requires_approval``."""
        from kompany.core import tool_actions

        return tool_actions.execute_tool(self, tool_name, inputs)

    def propose_action(
        self,
        tool_name: str,
        inputs: dict,
        summary: str,
        *,
        severity: str = "medium",
        requested_by: str = "team",
        directive_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        reason: str | None = None,
        cycle_controls: dict | None = None,
    ) -> dict:
        """Queue a deferred external action for founder approval.

        The action does NOT run now — it lands in the inbox as a
        ``tool_action`` approval carrying the tool + inputs + cost
        preview. On approve, ``approve_request`` executes it for real.
        This is the founder's money/decision gate: nothing external
        happens without a yes. PAID actions are hard-gated here too —
        they can ONLY reach execution through this card.

        Founder-tunable auto-approve (#4): if a ``tool_authorization``
        policy exists for ``(requested_by, tool_name)`` with
        ``allowed=True`` and ``requires_approval=False``, the card is
        filed AND immediately auto-approved through the exact same
        ``approve_request`` pipeline a human click would use — so the
        founder still gets a full audit trail (visible in the inbox
        history as approved by ``auto_approve_policy``), they just
        don't have to tap it. Zero-cost READ/WRITE_LOCAL tools never
        reach this path (they run inline via ``execute_tool``); any
        real cost (SPEND or a non-zero estimate) is NEVER auto-approved
        regardless of policy — same hard invariant as
        ``AutonomyGate.check_tool``.
        """
        from kompany.core import tool_actions
        from kompany.state.models import ApprovalRequest

        entry = tool_actions.tool_registry(self).get(tool_name)
        if entry is None:
            raise ValueError(f"unknown tool: {tool_name}")
        tool = entry["tool"]
        from kompany.core.soul_cycle_controls import (
            enforce_cycle_proposal_gate,
            is_cycle_role,
        )

        with self.db.locked():
            enforce_cycle_proposal_gate(
                self,
                tool_name=tool_name,
                inputs=inputs,
                role=requested_by,
                project_id=project_id,
                task_id=task_id,
                controls=cycle_controls,
            )
            return self._propose_action_unlocked(
                tool_name,
                inputs,
                summary,
                tool=tool,
                severity=severity,
                requested_by=requested_by,
                directive_id=directive_id,
                project_id=project_id,
                task_id=task_id,
                reason=reason,
                # A cycle role acting outside a cycle has no cap to count
                # against, so a human decides instead of the policy.
                manual_approval_only=cycle_controls is None
                and is_cycle_role(self.settings, requested_by),
            )

    def _propose_action_unlocked(
        self,
        tool_name: str,
        inputs: dict,
        summary: str,
        *,
        tool: Any,
        severity: str,
        requested_by: str,
        directive_id: str | None,
        project_id: str | None,
        task_id: str | None,
        reason: str | None,
        manual_approval_only: bool,
    ) -> dict:
        # Founder hard rules (#6): a blocked action never even reaches
        # the inbox — refuse with the founder-readable reason.
        try:
            parsed_for_rules = (
                tool.input_schema(**inputs) if tool.input_schema else inputs
            )
            rule_cost = tool.estimate_cost(parsed_for_rules).total_usd
        except Exception:  # noqa: BLE001 — estimate failure ≠ rule bypass
            rule_cost = 0.0
        refusal = self.autonomy.check_rules(
            self.get_founder_rules(),
            tool_name=tool_name,
            side_effect=tool.side_effect.value,
            estimated_cost_usd=rule_cost,
            description=tool.description,
        )
        if refusal:
            self.audit.record(
                "tool_action.refused",
                f"Founder rule refused proposed action: {tool_name}",
                detail={"tool_name": tool_name, "reason": refusal},
                directive_id=directive_id,
                project_id=project_id,
            )
            raise ValueError(refusal)
        payload: dict = {
            "tool_name": tool_name,
            "inputs": inputs,
            "side_effect": tool.side_effect.value,
            "autonomy_tier": tool.autonomy_tier.value,
        }
        if reason:
            payload["reason"] = reason
        if task_id:
            payload["task_id"] = task_id
        try:
            parsed = tool.input_schema(**inputs) if tool.input_schema else inputs
            payload["estimated_cost_usd"] = tool.estimate_cost(parsed).total_usd
        except Exception as exc:  # noqa: BLE001 — preview must not block
            payload["estimate_error"] = f"{type(exc).__name__}: {exc}"
        request = self.approvals.create(ApprovalRequest(
            action_type="tool_action",
            summary=summary,
            payload=payload,
            requested_by=requested_by,
            severity=severity,
            directive_id=directive_id,
            project_id=project_id,
        ))
        self.audit.record(
            "tool_action.proposed",
            f"Proposed action for approval: {tool_name}",
            detail={"approval_id": request.id, "tool_name": tool_name},
            directive_id=directive_id,
            project_id=project_id,
        )
        if (
            not manual_approval_only
            and self._auto_approve_eligible(tool, payload, requested_by)
        ):
            from kompany.core.approval_identity import AUTO_APPROVE_POLICY, Actor

            auto = self.approve_request(
                request.id, actor=Actor(AUTO_APPROVE_POLICY)
            )
            if auto is not None:
                return auto
        return request.model_dump(mode="json")

    def _auto_approve_eligible(
        self, tool: Any, payload: dict, requested_by: str
    ) -> bool:
        """Founder-tunable auto-approve (#4) eligibility check.

        Consults the same ``tool_authorization`` policy the founder
        edits via ``kompany set-tool-policy`` / ``POST
        /tools/policies`` — a role+tool row with ``allowed=True`` and
        ``requires_approval=False`` means "run this inline, don't make
        me click approve". Never eligible for SPEND tools or any
        non-zero estimated/failed cost estimate, matching
        ``AutonomyGate.check_tool``'s hard no-auto-pay invariant.

        ADR-0011: once the policy allows it, a judgment provider (if
        one is installed and, when external, opted in) gets one more
        say — it can turn this into a hold, never grant eligibility the
        policy itself withheld. With no provider installed this is a
        no-op: the policy's own answer stands unchanged.
        """
        from kompany.plugins.contract import SideEffect

        if tool.side_effect == SideEffect.SPEND:
            return False
        if payload.get("estimate_error"):
            return False
        if float(payload.get("estimated_cost_usd") or 0.0) > 0.0:
            return False
        policy = self.tool_authorization.get(requested_by, tool.name)
        policy_ok = bool(
            policy and policy.allowed and not policy.requires_approval
        )
        if not policy_ok:
            return False

        from kompany.core.approval_judgment import (
            judgment_confirms_auto_approve,
        )

        return judgment_confirms_auto_approve(
            self,
            tool_name=tool.name,
            tool_description=tool.description,
            side_effect=tool.side_effect.value,
            estimated_cost_usd=float(payload.get("estimated_cost_usd") or 0.0),
            requested_by=requested_by,
        )
