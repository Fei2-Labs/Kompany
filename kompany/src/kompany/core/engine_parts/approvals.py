"""Approvals inbox, approve/reject, revision threads, targets surface.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations

from typing import Callable

from kompany.core.approval_identity import execution_state, release_state, resolver_label
from kompany.core.budget_gate import ACTION_BUDGET_INCREASE, ACTION_ENVELOPE_TOPUP
from kompany.state.models import ApprovalRequest
from kompany.state.targets import CompanyTargets, TargetsBundle, get_bundle as get_targets_bundle, get_targets as get_company_targets, set_targets as set_company_targets



class ApprovalsMixin:
    def list_approvals(self) -> list[dict]:
        """List pending approval requests."""
        return [request.model_dump(mode="json") for request in self.approvals.list_pending()]

    def inbox(
        self,
        statuses: tuple[str, ...] = ("pending", "snoozed"),
    ) -> list[dict]:
        """Return the player's RPG inbox: actionable approvals + counts.

        ``pending`` and ``snoozed`` rows are surfaced by default — terminal
        states (``approved``/``rejected``/``revision_requested``/``cancelled``)
        are read via ``approval show <id>`` or the episode retrospective.

        Each row carries ``comment_count`` so the inbox renderer can show
        "3 comments" without a second per-row query.
        """
        rows: list[dict] = []
        for status in statuses:
            for request in self.approvals.list_by_status(status=status):
                payload = request.model_dump(mode="json")
                payload["resolved_by_label"] = resolver_label(request.resolved_by, request.payload)
                payload["approval_blocked"] = self.approval_blocked_reason(request)
                payload["comment_count"] = len(
                    self.approvals.list_comments(request.id)
                )
                rows.append(payload)
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows

    def ready_to_run(self) -> list[dict]:
        """Approved packets not yet started and approved deliveries not yet released."""
        rows = self.db.execute(
            """SELECT id FROM approval_requests
                WHERE status = 'approved'
                  AND ((action_type = 'decision_chain_execution'
                        AND json_extract(payload, '$.execution_claimed_at') IS NULL)
                    OR (action_type = 'delivery_approval'
                        AND json_extract(payload, '$.release_claimed_at') IS NULL
                        AND json_extract(payload, '$.released_at') IS NULL))
                ORDER BY resolved_at"""
        ).fetchall()
        out = []
        for row in rows:
            request = self.approvals.get(row["id"])
            if request is None:
                continue
            out.append({
                "id": request.id,
                "action_type": request.action_type,
                "summary": request.summary,
                "resolved_at": request.resolved_at,
                "resolved_by_label": resolver_label(request.resolved_by, request.payload),
                "run": "start" if request.action_type == "decision_chain_execution" else "release",
            })
        return out

    def get_approval(self, request_id: str) -> dict | None:
        """Return one approval + its full thread (predecessors + successors)
        + comments. Used by ``approval show`` across all four surfaces."""
        request = self.approvals.get(request_id)
        if request is None:
            return None
        thread = [r.model_dump(mode="json") for r in self.approvals.list_thread(request_id)]
        comments = [
            c.model_dump(mode="json")
            for c in self.approvals.list_comments(request_id)
        ]
        result = request.model_dump(mode="json")
        result["resolved_by_label"] = resolver_label(request.resolved_by, request.payload)
        result["execution_state"] = execution_state(request.payload)
        if result["execution_state"] is None and request.action_type == "tool_action":
            from kompany.core.tool_actions import tool_action_state

            result["execution_state"] = tool_action_state(request.payload)
        result["release_state"] = release_state(request.payload)
        result["approval_blocked"] = self.approval_blocked_reason(request)
        result["thread"] = thread
        result["comments"] = comments
        return result

    def agent_work_summary(self) -> dict[str, dict]:
        """Per-agent task-history summary (06-12-panel-truthfulness #22).

        Cheap GROUP BY over ``tasks.assigned_agent``: lets the UI tell
        "worked, but no project has closed yet" apart from "never
        worked" when ``project_episodes`` is still empty. Keys are
        lowercase roles; values carry stable keys ``delivered`` /
        ``completed`` / ``failed`` / ``total`` / ``last_active``
        (additive-only — Output Stability Rule).
        """
        rows = self.db.execute(
            """SELECT lower(assigned_agent) AS role,
                      SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) AS delivered,
                      SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                      SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                      COUNT(*) AS total,
                      MAX(updated_at) AS last_active
               FROM tasks
               GROUP BY lower(assigned_agent)"""
        ).fetchall()
        return {
            r["role"]: {
                "delivered": int(r["delivered"] or 0),
                "completed": int(r["completed"] or 0),
                "failed": int(r["failed"] or 0),
                "total": int(r["total"] or 0),
                "last_active": r["last_active"],
            }
            for r in rows
            if r["role"]
        }

    # ------------------------------------------------------------------
    # Self-update pipeline (06-12-self-update-pipeline) — governed code
    # self-modification. Logic lives in core/self_update/; thin delegates.
    # ------------------------------------------------------------------

    def self_update_propose(self, instruction: str) -> dict:
        """Run the governed propose flow; returns the proposal row."""
        from kompany.core.self_update.pipeline import propose_self_update

        text = (instruction or "").strip()
        if not text:
            raise ValueError("instruction must be a non-empty string")
        return propose_self_update(self, text)

    def self_update_list(self, limit: int = 20) -> list[dict]:
        return self.self_update_proposals.list(limit=limit)

    def self_update_show(self, proposal_id: str) -> dict | None:
        return self.self_update_proposals.get(proposal_id)

    def self_update_role(self) -> dict:
        """Installation role (07-24): what approve of a proposal will do here.

        Read-only. The role comes from a root-owned file the daemon cannot
        write (``core/installation_role.py``); there is deliberately no
        setter on any interface.
        """
        from kompany.core.installation_role import resolve_installation_role
        from kompany.core.self_update.promotion import DEFAULT_ALLOWED_REPOS

        role = resolve_installation_role()
        return {
            **role.as_dict(),
            "promotion": "push_and_pr" if role.can_promote else "patch_only",
            "allowed_repos": list(
                getattr(self.settings, "self_update_allowed_repos", None) or DEFAULT_ALLOWED_REPOS
            ),
        }

    def check_authority(
        self,
        actor,
        action: str,
        *,
        request: ApprovalRequest | None = None,
        detail: dict | None = None,
    ) -> None:
        """Raise :class:`ApprovalRefused` (with an audit row) unless allowed.

        The one place that decides what an entrance may do; interfaces only
        say which entrance they are (``core/approval_identity.py``).
        """
        from kompany.core.approval_identity import require_actor

        actor = require_actor(actor)
        reason = self.authority_reason(actor, action, request=request)
        if reason is None:
            return
        self.refuse(actor, action, reason, request=request, detail=detail)

    def authority_reason(self, actor, action: str, *, request: ApprovalRequest | None = None) -> str | None:
        """Why ``actor`` may not do ``action``; ``None`` when it may. Writes nothing."""
        from kompany.core.approval_identity import PROTECTED_SETTING, refusal
        from kompany.core.restart_needed import pending_text

        pending = pending_text()
        if pending is not None:
            return pending

        # Login, chat and vault settings: refusal() alone decides, so a local
        # browser always hears that the first login is set up in the terminal.
        reason = None if action == PROTECTED_SETTING else self._local_mode_refusal(actor)
        if reason is None:
            reason = refusal(
                actor,
                action,
                action_type=request.action_type if request is not None else None,
                settings=self.settings,
                payload=request.payload if request is not None else None,
                handled_types=frozenset(getattr(self, "_approval_effects", {}) or {}),
                approval_id=request.id if request is not None else None,
            )
        return reason

    def refuse(
        self,
        actor,
        action: str,
        reason: str,
        *,
        request: ApprovalRequest | None = None,
        detail: dict | None = None,
    ) -> None:
        """Write the approval.refused audit row and raise ApprovalRefused."""
        from kompany.core.approval_identity import ApprovalRefused

        record = {"action": action, **actor.record(), "reason": reason}
        if request is not None:
            record.update(approval_id=request.id, action_type=request.action_type)
        if detail:
            record.update(detail)
        self.audit.record(
            "approval.refused",
            f"Refused {action} from {actor.entrance}",
            detail=record,
            directive_id=request.directive_id if request is not None else None,
            project_id=request.project_id if request is not None else None,
        )
        from kompany.core.restart_needed import RESTART_TEXT, RestartRequired

        if reason == RESTART_TEXT:
            raise RestartRequired(reason)
        raise ApprovalRefused(reason)

    # -- installs without a dashboard token ---------------------------------

    _TOKEN_SEEN_KEY = "dashboard_token_seen"

    def remember_dashboard_token(self) -> None:
        """Note once that this engine has had a dashboard token.

        A token that disappears later must not turn local approval without
        login back on; :meth:`_local_mode_refusal` reads this note.
        """
        from kompany.config.workspaces import record_login_seen

        record_login_seen(str(self.settings.data_dir))  # for every workspace on this computer
        if getattr(self, "_token_seen_cached", False):
            return
        self.db.execute(
            """INSERT INTO company_config (key, value, updated_at)
               VALUES (?, '1', datetime('now'))
               ON CONFLICT(key) DO NOTHING""",
            (self._TOKEN_SEEN_KEY,),
        )
        self.db.commit()
        self._token_seen_cached = True

    _SESSION_SECRET_KEY = "dashboard_session_secret"

    def dashboard_session_secret(self) -> str:
        """Random secret kept on the server; part of every login cookie's signature.

        A missing secret is created; a damaged one (not 64 hex characters) is
        replaced, which ends all sessions, with an audit row.
        """
        import re
        import secrets

        row = self.db.execute("SELECT value FROM company_config WHERE key = ?", (self._SESSION_SECRET_KEY,)).fetchone()
        value = str(row["value"]) if row is not None else None
        if value is not None and re.fullmatch(r"[0-9a-f]{64}", value):
            return value
        with self.db.write_transaction():
            self.db.execute(
                "INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (self._SESSION_SECRET_KEY, secrets.token_hex(32)),
            )
            if value is not None:
                self.audit.record("dashboard.session_secret_replaced",
                                  "Replaced a damaged session secret; all login sessions ended",
                                  detail={"reason": "damaged"})
        return self.dashboard_session_secret()

    def end_all_dashboard_sessions(self, *, actor) -> dict:
        """Replace the session secret: every login cookie stops working."""
        import secrets

        from kompany.core.approval_identity import SESSIONS_END, require_actor

        actor = require_actor(actor)
        self.check_authority(actor, SESSIONS_END)
        with self.db.write_transaction():
            self.db.execute(
                "INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (self._SESSION_SECRET_KEY, secrets.token_hex(32)),
            )
            self.audit.record("dashboard.sessions_ended", "Ended all dashboard login sessions",
                              detail=actor.record())
        return {"status": "ended"}

    def dashboard_token_was_set(self) -> bool:
        row = self.db.execute(
            "SELECT value FROM company_config WHERE key = ?", (self._TOKEN_SEEN_KEY,)
        ).fetchone()
        return row is not None

    def _local_mode_refusal(self, actor) -> str | None:
        from kompany.core.approval_identity import DASHBOARD_LOCAL, LOGIN_STEPS

        if actor.entrance != DASHBOARD_LOCAL:
            return None
        if getattr(self.settings, "web_dashboard_token", ""):
            return "a dashboard token is set; log in to approve"
        from kompany.core.approval_identity import local_approval_off_reason

        exposed = local_approval_off_reason()
        if exposed is not None:
            return (
                f"local approval without login is off because {exposed}; "
                f"an engine reachable from elsewhere needs a login. {LOGIN_STEPS}"
            )
        if self.dashboard_token_was_set():
            import logging

            logging.getLogger(__name__).warning(
                "Local approval without login is off: a dashboard token was set on this engine before."
            )
            return (
                "a dashboard token was set on this engine before and is missing now, "
                f"so local approval without login stays off. {LOGIN_STEPS}"
            )
        from kompany.config.workspaces import local_approval_blocker

        blocked = local_approval_blocker(self.settings.data_dir, LOGIN_STEPS)
        if blocked:
            return blocked
        return None

    def approval_blocked_reason(self, request: ApprovalRequest) -> str | None:
        """Why a pending card cannot be approved here without a login, if so."""
        from kompany.core.approval_identity import APPROVE, DASHBOARD_LOCAL, Actor, refusal

        if getattr(self.settings, "web_dashboard_token", ""):
            return None
        if request.status.value not in ("pending", "snoozed"):
            return None
        actor = Actor(DASHBOARD_LOCAL)
        return self._local_mode_refusal(actor) or refusal(
            actor,
            APPROVE,
            action_type=request.action_type,
            payload=request.payload,
            handled_types=frozenset(getattr(self, "_approval_effects", {}) or {}),
        )

    def approve_request(
        self,
        request_id: str,
        *,
        actor,
        comment_body: str | None = None,
        audit_context: dict | None = None,
    ) -> dict | None:
        """Approve a pending request on behalf of ``actor`` (required).

        Refused entrances raise :class:`ApprovalRefused` and leave the card
        as it was. The card records who approved it in ``resolved_by``; a
        delegated approval also stores ``approval_identity`` in its payload.
        """
        from kompany.core.approval_identity import APPROVE, require_actor
        from kompany.state.models import ApprovalStatus

        actor = require_actor(actor)
        refused: str | None = None
        retry = False
        # The state check, the move to approved, the identity and the audit
        # row are one transaction: either all are stored or none.
        with self.db.write_transaction():
            existing = self.approvals.get(request_id)
            if existing is None:
                return None
            refused = self.authority_reason(actor, APPROVE, request=existing)
            if refused is None:
                if existing.status == ApprovalStatus.APPROVED:
                    retry = True  # effects may run again; no second approver
                else:
                    self.approvals._assert_transition(existing.status, ApprovalStatus.APPROVED)
                    self.approvals.transition(
                        request_id,
                        from_status=existing.status,
                        to_status=ApprovalStatus.APPROVED,
                        resolved_by=actor.recorded_as,
                        payload_patch={"approval_identity": actor.record()} if actor.delegated else None,
                    )
                    if comment_body:
                        self.approvals.add_comment(
                            approval_id=request_id, body=comment_body, by_type="user", by_id=actor.recorded_as,
                        )
                    self.audit.record(
                        "approval.approved",
                        "Approved pending request",
                        detail={
                            "approval_id": existing.id,
                            "action_type": existing.action_type,
                            **actor.record(),
                            **(audit_context or {}),
                        },
                        directive_id=existing.directive_id,
                        project_id=existing.project_id,
                    )
        if refused is not None:
            self.refuse(actor, APPROVE, refused, request=existing)
        from kompany.state.approvals_parts._shared import _publish_inbox_updated

        _publish_inbox_updated("resolved.approved", request_id)
        request = self.approvals.get(request_id)
        if request:
            if retry:
                self.audit.record(
                    "approval.effect_retried",
                    "Ran the effects of an approved card again",
                    detail={"approval_id": request.id, "action_type": request.action_type,
                            "resolved_by": request.resolved_by, **actor.record()},
                    directive_id=request.directive_id,
                    project_id=request.project_id,
                )
            # Action-type-specific post-resolve hook. Keep this list short
            # and inline so new action_types are easy to spot.
            # Plugin-registered gate (contract 1.1.0) wins over built-ins.
            plugin_effect = _plugin_approval_effect(self, request, "approve")
            if plugin_effect is not None:
                payload = request.model_dump(mode="json")
                payload["effect"] = plugin_effect
                return payload
            if request.action_type == "target_feasibility":
                self._finalize_target_feasibility(request, outcome="approved")
            if request.action_type == "glossary_review":
                self._finalize_glossary_review(request, outcome="approved")
            # Deferred tool action (#4/#5): the founder approved a
            # proposed external action (e.g. send email). Execute it for
            # real now — agent proposes → founder approves → it actually
            # happens, with a real-result audit. Logic lives in
            # core/tool_actions.py (routed via approval_effects below);
            # ``tool_result`` kept as the surface-facing result key.
            if request.action_type == "tool_action":
                from kompany.core import approval_effects

                effect = approval_effects.apply_post_approve_effect(self, request)
                payload = request.model_dump(mode="json")
                payload["effect"] = effect
                payload["tool_result"] = effect.get("result", effect)
                return payload
            # Harness budget approvals (PR5): approving must actually
            # fund the envelope / raise the task cap. Logic lives in
            # core/approval_effects.py (subscription_fee precedent);
            # the effect itself guards idempotency on replayed approves.
            from kompany.core import approval_effects

            if request.action_type in approval_effects.HARNESS_EFFECT_ACTIONS:
                effect = approval_effects.apply_post_approve_effect(self, request)
                payload = request.model_dump(mode="json")
                payload["effect"] = effect
                return payload
            return request.model_dump(mode="json")
        return None

    def reject_request(
        self,
        request_id: str,
        *,
        actor,
        reason: str | None = None,
        comment_body: str | None = None,
    ) -> dict | None:
        """Reject a pending request. Any entrance may reject; ``actor`` is recorded."""
        from kompany.core.approval_identity import require_actor

        from kompany.state.models import ApprovalStatus

        actor = require_actor(actor)
        with self.db.write_transaction():
            existing = self.approvals.get(request_id)
            if existing is None:
                return None
            if existing.status != ApprovalStatus.REJECTED:
                self.approvals._assert_transition(existing.status, ApprovalStatus.REJECTED)
                self.approvals.transition(
                    request_id, from_status=existing.status, to_status=ApprovalStatus.REJECTED,
                    resolved_by=actor.recorded_as, reason=reason,
                )
                if comment_body:
                    self.approvals.add_comment(
                        approval_id=request_id, body=comment_body, by_type="user", by_id=actor.recorded_as,
                    )
                self.audit.record(
                    "approval.rejected",
                    "Rejected pending request",
                    detail={
                        "approval_id": existing.id,
                        "action_type": existing.action_type,
                        "reason": reason,
                        **actor.record(),
                    },
                    directive_id=existing.directive_id,
                    project_id=existing.project_id,
                )
        from kompany.state.approvals_parts._shared import _publish_inbox_updated

        _publish_inbox_updated("resolved.rejected", request_id)
        request = self.approvals.get(request_id)
        if request:
            plugin_effect = _plugin_approval_effect(self, request, "reject")
            if plugin_effect is not None:
                payload = request.model_dump(mode="json")
                payload["effect"] = plugin_effect
                return payload
            if request.action_type == "target_feasibility":
                self._finalize_target_feasibility(request, outcome="rejected")
            if request.action_type == "glossary_review":
                self._finalize_glossary_review(request, outcome="rejected")
            # Harness budget approvals (PR5): a "no" still needs a real
            # next step on the task (re-scope / abandon), never a dead end.
            from kompany.core import approval_effects

            if request.action_type in approval_effects.HARNESS_EFFECT_ACTIONS:
                effect = approval_effects.apply_post_reject_effect(self, request)
                payload = request.model_dump(mode="json")
                payload["effect"] = effect
                return payload
            return request.model_dump(mode="json")
        return None

    # ------------------------------------------------------------------
    # Approval thread + RPG inbox (05-18-approval-thread-and-rpg)
    # ------------------------------------------------------------------

    def register_approval_effect(
        self,
        action_type: str,
        on_approve: Callable[[object, ApprovalRequest], dict] | None = None,
        on_reject: Callable[[object, ApprovalRequest], dict] | None = None,
    ) -> None:
        """Register post-resolve effects for one ``action_type`` (1.1.0).

        Symmetric to :meth:`register_revision_handler`. Each callable
        receives ``(engine, request)`` and returns a JSON-able summary
        dict. Effects MUST be idempotent — stamp ``effect_applied`` into
        the approval payload (``engine.approvals.update_payload``) and
        return ``{"status": "already_applied"}`` on replay, matching
        ``core/approval_effects.py``. Registered effects are consulted
        before the built-in chain; re-registering replaces.
        """
        if on_approve is not None and not callable(on_approve):
            raise TypeError("on_approve must be callable")
        if on_reject is not None and not callable(on_reject):
            raise TypeError("on_reject must be callable")
        self._approval_effects[action_type] = (on_approve, on_reject)

    def register_revision_handler(
        self,
        action_type: str,
        handler: Callable[[ApprovalRequest, str], ApprovalRequest],
    ) -> None:
        """Register a revision handler for one ``action_type``.

        The handler is invoked when a player ``request_revision`` lands
        with a counter-proposal hint. Signature:

            handler(original_approval: ApprovalRequest, hint_text: str)
                -> ApprovalRequest

        The handler must **persist** the returned ``ApprovalRequest`` (via
        ``self.approvals.create`` or equivalent) and set its
        ``predecessor_id`` to ``original_approval.id`` so ``list_thread``
        can link the two rows.

        Each ``action_type`` may have at most one handler; re-registering
        replaces the previous one (handy for tests and for swapping in an
        LLM-driven replacement at boot).
        """
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._revision_handlers[action_type] = handler

    def _default_revision_handler(
        self,
        original: ApprovalRequest,
        hint: str,
    ) -> ApprovalRequest:
        """Fallback when no caller-specific handler is registered.

        Copies the original ``payload``, stamps the player's counter
        proposal into ``payload['revision_hint']``, links via
        ``predecessor_id``, and re-submits as ``pending`` for player
        approval. **Critically**, the new approval is created with the
        same ``action_type`` but the handler does *not* trigger another
        revision pathway — that would loop.
        """
        new_payload = {**(original.payload or {}), "revision_hint": hint}
        successor = ApprovalRequest(
            action_type=original.action_type,
            summary=f"[Revised] {original.summary}",
            payload=new_payload,
            directive_id=original.directive_id,
            project_id=original.project_id,
            requested_by=original.requested_by,
            severity=original.severity,
            predecessor_id=original.id,
        )
        return self.approvals.create(successor)

    def request_approval_revision(
        self,
        request_id: str,
        counter: str,
        by_type: str = "user",
        by_id: str | None = None,
        comment_body: str | None = None,
    ) -> dict | None:
        """Player counter-proposal flow.

        1. Original approval -> ``revision_requested`` (terminal).
        2. The counter text lands as a comment on the original.
        3. The action-type's revision handler (or the default fallback)
           creates a fresh ``pending`` approval that links back via
           ``predecessor_id``.

        Returns a dict with ``original`` and ``successor`` payloads, or
        ``None`` if the original was not found.
        """
        original = self.approvals.get(request_id)
        if original is None:
            return None
        # Use comment_body for the "additional context" if provided; the
        # ``counter`` text is always preserved as its own thread comment.
        # The conditional status change, its comments and its audit row are
        # one transaction; the successor is created afterwards, because a
        # revision handler may take long (it must not hold the write lock).
        with self.db.write_transaction():
            original_after = self.approvals.request_revision(
                request_id=request_id,
                comment_body=counter,
                by_type=by_type,
                by_id=by_id,
            )
            if original_after is None:
                return None
            if comment_body:
                self.approvals.add_comment(
                    approval_id=request_id,
                    body=comment_body,
                    by_type=by_type,
                    by_id=by_id,
                )
            self.audit.record(
                "approval.revision_requested",
                "Player requested revision",
                detail={"approval_id": original.id, "action_type": original.action_type},
                directive_id=original.directive_id,
                project_id=original.project_id,
            )
        handler = self._revision_handlers.get(
            original.action_type, self._default_revision_handler
        )
        successor = handler(original, counter)
        self.audit.record(
            "approval.revision_successor",
            "Revision successor filed",
            detail={
                "approval_id": original.id,
                "successor_id": successor.id,
                "action_type": original.action_type,
            },
            directive_id=original.directive_id,
            project_id=original.project_id,
        )
        return {
            "original": original_after.model_dump(mode="json"),
            "successor": successor.model_dump(mode="json"),
        }

    def snooze_approval(
        self,
        request_id: str,
        minutes: int,
        by_type: str = "user",
        by_id: str | None = None,
        comment_body: str | None = None,
    ) -> dict | None:
        """Snooze an approval; the watchdog auto-unsnoozes when due."""
        with self.db.write_transaction():
            request = self.approvals.snooze(
                request_id=request_id,
                minutes=minutes,
                by_type=by_type,
                by_id=by_id,
                comment_body=comment_body,
            )
            if request is None:
                return None
            self.audit.record(
                "approval.snoozed",
                f"Approval snoozed for {minutes}m",
                detail={
                    "approval_id": request.id,
                    "minutes": minutes,
                    "snoozed_until": (
                        request.snoozed_until.isoformat()
                        if request.snoozed_until
                        else None
                    ),
                },
                directive_id=request.directive_id,
                project_id=request.project_id,
            )
        return request.model_dump(mode="json")

    def cancel_approval(
        self,
        request_id: str,
        reason: str | None = None,
        by_type: str = "user",
        by_id: str | None = None,
        comment_body: str | None = None,
    ) -> dict | None:
        """Cancel an approval (terminal): the player says 'don't pursue this'."""
        # Change, comment and audit row in one transaction; the decline
        # effect runs only when this call really cancelled the card.
        with self.db.write_transaction():
            request = self.approvals.cancel(
                request_id=request_id,
                reason=reason,
                by_type=by_type,
                by_id=by_id,
                comment_body=comment_body,
            )
            if request is None:
                return None
            self.audit.record(
                "approval.cancelled",
                "Approval cancelled",
                detail={
                    "approval_id": request.id,
                    "reason": reason,
                },
                directive_id=request.directive_id,
                project_id=request.project_id,
            )
        payload = request.model_dump(mode="json")
        # Withdrawing a budget request is a "no" as well: same effect.
        if request.action_type in (ACTION_BUDGET_INCREASE, ACTION_ENVELOPE_TOPUP):
            from kompany.core import approval_effects

            payload["effect"] = approval_effects.apply_post_reject_effect(self, request)
        return payload

    def comment_on_approval(
        self,
        request_id: str,
        body: str,
        by_type: str = "user",
        by_id: str | None = None,
    ) -> dict | None:
        """Append a free-form comment to an approval thread.

        Allowed on any state — terminal or not — so the player can leave
        retrospective notes on a closed thread.
        """
        if self.approvals.get(request_id) is None:
            return None
        comment = self.approvals.add_comment(
            approval_id=request_id,
            body=body,
            by_type=by_type,
            by_id=by_id,
        )
        return comment.model_dump(mode="json")

    # ------------------------------------------------------------------
    # Company targets + team feasibility review
    # ------------------------------------------------------------------

    def get_targets(self) -> CompanyTargets:
        """Return the authoritative targets (``agreed`` > founder fallback)."""
        return get_company_targets(self.db)

    def get_targets_bundle(self) -> TargetsBundle:
        """Return all three states + the review approval id."""
        return get_targets_bundle(self.db)

    def set_targets(self, targets: CompanyTargets) -> CompanyTargets:
        """Persist a target snapshot keyed by ``targets.source``."""
        return set_company_targets(self.db, targets)


def _plugin_approval_effect(
    engine: object, request: ApprovalRequest, outcome: str
) -> dict | None:
    """Run the plugin-registered effect for ``request`` if any; None otherwise.

    Module-level (not a mixin method) so partial engines that only borrow
    ``approve_request`` / ``reject_request`` still work.
    """
    handlers = getattr(engine, "_approval_effects", {}).get(request.action_type)
    if not handlers:
        return None
    fn = handlers[0] if outcome == "approve" else handlers[1]
    if fn is None:
        return None
    try:
        return fn(engine, request)
    except Exception as exc:  # noqa: BLE001 — surface, never lose the approval
        engine.audit.record(  # type: ignore[attr-defined]
            "approval_effect.failed",
            f"Plugin effect for {request.action_type} raised",
            detail={
                "approval_id": request.id,
                "outcome": outcome,
                "error": f"{type(exc).__name__}: {exc}",
            },
            directive_id=request.directive_id,
            project_id=request.project_id,
        )
        return {"status": "effect_failed", "error": f"{type(exc).__name__}: {exc}"}
