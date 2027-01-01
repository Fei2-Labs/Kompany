"""Override + directive processing pipeline.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict
from typing import Any

from kompany.channels.context import DirectiveContext
from kompany.channels.routing import plan_agent_route, resolve_project
from kompany.core.directive import (
    Directive,
    DirectiveResult,
    DirectiveStatus,
    DirectiveType,
)
from kompany.core.run_context import current_run_id, run_scope
from kompany.state.models import (
    CLevelReview,
    ConversationSession,
    Decision,
    ApprovalRequest,
    DecisionChainPacket,
    Project,
    ProjectType,
    SESSION_TERMINAL_STATUSES,
    SessionStatus,
)


# ---------------------------------------------------------------------------
# Directive-to-memory persistence (issue #151)
# ---------------------------------------------------------------------------

# Patterns that indicate the directive asks to persist something to memory.
_MEMORY_SAVE_RE = re.compile(
    r"记入.{0,20}记忆|记入记忆|记住|保存到记忆|写入记忆|记忆更新"
    r"|save\s+(?:to|into)\s+memory|remember\s+(?:this|that|the\s+following)"
    r"|persist\s+(?:to|into)\s+memory|store\s+(?:in|into)\s+memory"
    r"|write\s+(?:to|into)\s+memory",
    re.IGNORECASE,
)

# Split by role-labelled sections.  ``re.split`` alternates captured groups
# with the text between them: [prefix, ROLE, text, ROLE, text, …].
_ROLE_SECTION_RE = re.compile(
    r"(CEO|CFO|CTO|CMO|CRO|COO|COS|CISO|CPO|CSA|CV)"
    r"\s*(?:记忆|memory)\s*[：:]\s*",
    re.IGNORECASE,
)


def _extract_memory_items(raw_input: str) -> list[tuple[str, str]]:
    """Return ``(role, content)`` pairs from a memory-save directive.

    Tries role-specific sections first (``CEO 记忆：…``).  When none are
    found, falls back to saving the full directive text under ``ceo``.
    """
    items: list[tuple[str, str]] = []
    sections = _ROLE_SECTION_RE.split(raw_input)
    if len(sections) >= 3:
        for i in range(1, len(sections), 2):
            role = sections[i].lower()
            content = (sections[i + 1].strip() if i + 1 < len(sections) else "")
            if content:
                items.append((role, content))
    if not items:
        items.append(("ceo", raw_input.strip()))
    return items



class DirectiveProcessingMixin:
    def _materialize_packet_project(
        self,
        packet: DecisionChainPacket,
        request: ApprovalRequest,
    ) -> Project:
        """Create a Project and its Tasks from an approved decision packet."""
        from kompany.state.models import Task, TaskStatus

        from kompany.core.engine_parts.packet_plan import packet_project_fields

        # The stored payload predates the approval id; tasks cite it.
        packet.approval_id = packet.approval_id or request.id
        name, project_type, planned = packet_project_fields(packet)
        agents = [t.assigned_agent for t in planned]
        project = Project(
            name=name,
            type=project_type,
            target_amount=packet.revenue_proposal.target_amount,
            triggers_directive_id=request.directive_id,
            plan={"packet": packet.model_dump(mode="json")},
            assigned_agents=list(dict.fromkeys(["coo", *agents])),
        )
        self.projects.create(project)
        for item in planned:
            self.projects.create_task(Task(
                project_id=project.id,
                title=item.title,
                assigned_agent=item.assigned_agent,
                status=TaskStatus.PENDING,
                max_turns=item.max_turns,
            ))
        return project

    def _c_level_review(self, project: Project, run_result) -> list[CLevelReview]:
        """Deterministic C-level review of executed packet outputs."""
        from kompany.core.engine_parts.packet_plan import review_findings

        failed_count = run_result.tasks_failed
        completed_count = run_result.tasks_completed
        findings = review_findings(self, project)
        verdict = (
            "approved" if failed_count == 0 and not findings else "needs_revision"
        )

        notes_ok = (
            f"{completed_count} task(s) completed without failures."
        )
        notes_revision = (
            f"{failed_count} task(s) failed; "
            f"review failed task outputs before delivery."
        )
        if findings:
            notes_revision = "Not ready for delivery: " + "; ".join(findings) + "."
        base_note = notes_ok if verdict == "approved" else notes_revision

        roles = ["cro", "cfo", "cos", "ceo"]
        reviews: list[CLevelReview] = []
        for role in roles:
            review = CLevelReview(owner=role, verdict=verdict, notes=base_note)
            reviews.append(review)
            self.audit.record(
                "governed_execution.reviewed",
                f"{role.upper()} reviewed packet execution",
                detail=review.model_dump(),
                agent_role=role,
                project_id=project.id,
            )
        return reviews

    def process_override(self, text: str) -> dict:
        """Create a risk briefing and approval request for a user override."""
        if current_run_id() is None:
            with run_scope():
                return self._process_override_inner(text)
        return self._process_override_inner(text)

    def _process_override_inner(self, text: str) -> dict:
        directive = Directive(raw_input=text)
        directive.status = DirectiveStatus.AWAITING_APPROVAL
        briefing = {
            "summary": f"Override requested: {text}",
            "risks": [
                "May invalidate the current plan or assumptions.",
                "May affect budget, schedule, or active project priorities.",
                "May require revisiting prior team recommendations.",
            ],
            "required_confirmation": "Approve only after accepting these risks.",
            "will_execute_immediately": False,
        }
        request = self.approvals.create(ApprovalRequest(
            action_type="override",
            summary=f"Approve override: {text[:120]}",
            payload={"override": text, "briefing": briefing},
            directive_id=directive.id,
            requested_by="KompanyEngine",
            severity="high",
        ))
        self.audit.record(
            "override.risk_briefing_created",
            "Created override risk briefing",
            detail={"approval_id": request.id},
            directive_id=directive.id,
        )
        return {
            "status": "awaiting_approval",
            "approval_id": request.id,
            "briefing": briefing,
        }

    def process_directive(
        self,
        raw_input: str,
        session_id: str | None = None,
        context: DirectiveContext | None = None,
        actor=None,
    ) -> DirectiveResult:
        """Main entry point. Takes natural language, returns result.

        Opens a fresh ``run_scope`` so every state write made during this
        directive (audit_log, decisions, ledger, memories, approvals,
        channel turns) carries the same ``run_id``. A nested call (e.g. CEO
        derives a child directive) records the outer ``run_id`` as
        ``parent_run_id`` automatically — see
        :func:`kompany.core.run_context.run_scope`.

        ``session_id`` is the channel session this message belongs to. It is
        **optional**: internal callers
        (run_context replay, onboarding kickoff) pass only ``raw_input`` and a
        fresh session is opened for them. When provided, the message continues
        that session (a clarify reply); a closed session yields an error
        result. ``context`` carries transport-neutral company, project, channel,
        sender, and active-agent identity. ``actor`` is the entrance that sent
        the message; it only matters for a GO reply to a waiting session,
        which :meth:`channel_go` refuses without an allowed actor.
        """
        from kompany.core.task_timing import timing_sync
        from kompany.core.text import clean_text

        raw_input = clean_text(raw_input, where="directive.process")
        timing_sync(self)
        with run_scope() as run_id:
            result = self._process_directive_inner(raw_input, session_id, context, actor)
            # Stamp the run id onto the result so callers can scope per-run
            # SSE events (llm.spend / agent.activity both carry run_id) and
            # reconcile per-run cost. Done here — inside the scope — so even
            # the early "suspended" return path gets tagged.
            result.run_id = run_id
            # Persist memories when the directive explicitly asks for it.
            # Runs after the main handler so it covers every execution path
            # (agentic chat, legacy answer, legacy execute).  Skips when the
            # agentic chat path already wrote memories for this directive.
            try:
                self._persist_directive_memories(raw_input, result.directive)
            except Exception:  # noqa: BLE001 — memory persistence must not block the directive
                pass
            return result

    def _persist_directive_memories(
        self,
        raw_input: str,
        directive: Directive,
    ) -> list[int]:
        """Write memories when the directive explicitly asks for it.

        Detects patterns like ``记入 CEO 记忆：…`` / ``save to memory`` and
        writes the content to ``agent_memories``.  Returns the list of
        inserted memory ids (empty when nothing matched or the agentic chat
        path already wrote memories for this directive).
        """
        if not _MEMORY_SAVE_RE.search(raw_input):
            return []

        memory = getattr(self, "memory", None)
        if memory is None:
            return []

        # Skip if the agentic chat path already persisted memories for
        # this directive (avoid duplicates).
        existing = self.db.execute(
            "SELECT COUNT(*) AS c FROM agent_memories WHERE directive_id = ?",
            (directive.id,),
        ).fetchone()
        if existing and existing["c"] > 0:
            return []

        items = _extract_memory_items(raw_input)
        ids: list[int] = []
        for role, content in items:
            mid = memory.remember(
                agent_role=role,
                content=content,
                category="directive",
                directive_id=directive.id,
            )
            ids.append(mid)

        if ids:
            self.audit.record(
                "directive.memories_persisted",
                f"Persisted {len(ids)} memory item(s) from directive",
                detail={"memory_ids": ids, "roles": [r for r, _ in items]},
                directive_id=directive.id,
            )
        return ids

    def _compose_session_context(self, session_id: str) -> str:
        """Render prior turns of THIS session for the classify prompt.

        Session-scoped per Decision 2 — no cross-session memory. Empty string
        when the session has no turns yet.
        """
        lines: list[str] = []
        for turn in self.channel.session_turns(session_id):
            who = self._conversation_speaker(turn)
            lines.append(f"{who}: {turn.content}")
        return "\n".join(lines)

    @staticmethod
    def _conversation_speaker(turn) -> str:
        if turn.role == "founder":
            return "Founder"
        return (turn.agent_id or "ceo").upper()

    def _compose_recent_context(
        self,
        limit: int = 6,
        *,
        scope: ConversationSession | None = None,
    ) -> str:
        """Render recent turns within one project/agent context.

        Decision 3 (Option B): inject into classify + answer so short
        follow-ups ("批准" / "继续" / "第二个") are understood in new sessions.
        Only ``message`` / ``final`` turns (noise kinds excluded by
        :meth:`ConversationStore.recent_turns`). Empty string when no history.
        """
        lines: list[str] = []
        for turn in self.channel.recent_turns(
            limit,
            scope=scope,
        ):
            who = self._conversation_speaker(turn)
            lines.append(f"{who}: {turn.content}")
        return "\n".join(lines)

    def _process_directive_inner(
        self,
        raw_input: str,
        session_id: str | None = None,
        context: DirectiveContext | None = None,
        actor=None,
    ) -> DirectiveResult:
        directive = Directive(raw_input=raw_input)

        # ----- Resolve / open the CEO-channel session -----
        # No session_id → open a fresh session. session_id given → continue an
        # existing one (must be open/clarifying); a closed session is an error.
        if (
            session_id is None
            and context is not None
            and context.active_agent_id
        ):
            try:
                descriptor = self.registry.descriptor(
                    context.active_agent_id
                )
                if not descriptor.can_own_conversation:
                    return DirectiveResult(
                        directive=directive,
                        status="failed",
                        message=(
                            f"Agent {context.active_agent_id!r} cannot own "
                            "a conversation."
                        ),
                        agents_used=[],
                    )
                self.registry.get(
                    context.active_agent_id,
                    company_state=self.get_company_state(),
                )
            except (ValueError, KeyError):
                return DirectiveResult(
                    directive=directive,
                    status="failed",
                    message=(
                        "Unknown or unavailable conversation agent: "
                        f"{context.active_agent_id}"
                    ),
                    agents_used=[],
                )

        if session_id is None:
            session = self.channel.create_session(
                ConversationSession(
                    company_id=context.company_id if context else "default",
                    project_id=context.project_id if context else None,
                    channel=context.channel if context else None,
                    account_id=context.account_id if context else None,
                    chat_id=context.chat_id if context else None,
                    thread_id=context.thread_id if context else None,
                    sender_id=context.sender_id if context else None,
                    active_agent_id=(
                        context.active_agent_id
                        if context and context.active_agent_id
                        else "ceo"
                    ),
                    session_epoch=(
                        context.session_epoch
                        if context and context.session_epoch is not None
                        else 0
                    ),
                )
            )
        else:
            session = self.channel.get_session(session_id)
            if session is None:
                return DirectiveResult(
                    directive=directive,
                    status="failed",
                    message=f"Unknown channel session {session_id!r}.",
                    session_id=session_id,
                    agents_used=[],
                    total_ai_cost=0.0,
                )
            if context is not None:
                session = self.channel.bind_legacy_context(
                    session.id,
                    company_id=context.company_id,
                    project_id=context.project_id,
                    channel=context.channel,
                    account_id=context.account_id,
                    chat_id=context.chat_id,
                    thread_id=context.thread_id,
                    sender_id=context.sender_id,
                ) or session
                identity_fields = (
                    "company_id",
                    "project_id",
                    "channel",
                    "account_id",
                    "chat_id",
                    "thread_id",
                    "sender_id",
                    "active_agent_id",
                    "session_epoch",
                )
                mismatched = []
                for field in identity_fields:
                    incoming = getattr(context, field)
                    if (
                        field in {
                            "project_id",
                            "active_agent_id",
                            "session_epoch",
                        }
                        and incoming is None
                    ):
                        continue
                    if getattr(session, field) != incoming:
                        mismatched.append(field)
                if mismatched:
                    return DirectiveResult(
                        directive=directive,
                        status="failed",
                        message=(
                            "Directive context does not match the existing "
                            f"session ({', '.join(mismatched)})."
                        ),
                        session_id=session.id,
                        agents_used=[],
                        total_ai_cost=0.0,
                    )
            if session.state in SESSION_TERMINAL_STATUSES:
                return DirectiveResult(
                    directive=directive,
                    status="failed",
                    message=(
                        f"Channel session is closed ({session.state.value}); "
                        "start a new message to open a fresh session."
                    ),
                    session_id=session.id,
                    agents_used=[],
                    total_ai_cost=0.0,
                )
        session_id = session.id

        command_result = self._handle_channel_command(
            raw_input,
            directive,
            session,
        )
        if command_result is not None:
            return command_result

        # One-shot GO/abandon replies on a paused session. The gate's CLI
        # hint tells the founder to continue with
        # ``kompany directive "GO" --session <id>``; without this branch the
        # literal text "GO" would be re-classified as a fresh directive and
        # the session would gate again forever. Mirrors the token sets the
        # interactive prompt accepts.
        if session_id is not None and session.state in (
            SessionStatus.GATED,
            SessionStatus.PROPOSED,
        ):
            reply = raw_input.strip().lower()
            if reply in {"go", "g", "yes", "y"}:
                # ``actor`` says which entrance sent the reply; channel_go
                # refuses when it is missing or may not continue the session.
                return self.channel_go(session_id, actor=actor)
            if reply in {"abandon", "a", "no", "n"}:
                return self.channel_abandon(session_id)

        rt = self.get_runtime_state()
        if rt["state"] == "suspended":
            from kompany.state.export_bundle import HANDOFF_GUIDANCE

            self.audit.record(
                "directive.suspended_skip",
                "Skipped directive: runtime suspended",
                detail={"reason": rt["reason"], "input_length": len(raw_input)},
                directive_id=directive.id,
            )
            return DirectiveResult(
                directive=directive,
                status="suspended",
                message=(
                    HANDOFF_GUIDANCE
                    if rt.get("handoff") or (rt["reason"] or "").startswith("exported (handoff) to ")
                    else "Company work is suspended. Open Runtimes to review the reason. "
                    "Once it is resolved, select Resume engine and send your message again."
                ),
                session_id=session_id,
                agents_used=[],
                total_ai_cost=0.0,
            )

        state = self.get_company_state()
        self.audit.record(
            "directive.received",
            "Received user directive",
            detail={"input_length": len(raw_input)},
            directive_id=directive.id,
        )
        route_projects = self.projects.list_active()
        if session.project_id and not any(
            project.id == session.project_id for project in route_projects
        ):
            explicit_project = self.projects.get(session.project_id)
            if explicit_project is not None:
                route_projects.append(explicit_project)
        project_route = resolve_project(
            raw_input,
            route_projects,
            explicit_project_id=session.project_id,
        )
        self.audit.record(
            "routing.project.shadow",
            "Planned project route without changing execution",
            detail=asdict(project_route),
            directive_id=directive.id,
            project_id=project_route.project_id,
        )

        # Record the founder's turn before classification so the conversation
        # thread reflects what was sent even if classify fails.
        self.channel.add_turn(
            session_id,
            role="founder",
            content=raw_input,
            kind="message",
            directive_id=directive.id,
        )

        start_time = time.time()
        try:
            self.agent_status.set("ceo", "thinking", "classifying directive")
            ceo = self.registry.get("ceo", company_state=state)
            # Inject the agreed-target summary so CEO classify weighs the
            # ask against the company's explicit revenue/customer/deadline
            # commitments (mission-targets task 05-19). Falls back to an
            # innocuous default when no targets are set. Session context is
            # the prior turns of THIS session only (Decision 2).
            clarify_capped = self.channel.at_clarify_cap(session_id)
            session_context = self._compose_session_context(session_id) or None
            recent_context = self._compose_recent_context(
                scope=session,
            ) or None
            classification = ceo.classify(
                raw_input,
                directive_id=directive.id,
                targets_summary=self._compose_targets_summary(),
                glossary_summary=self._compose_glossary_summary(),
                session_context=session_context,
                recent_context=recent_context,
                clarify_capped=clarify_capped,
            )
            self.audit.record(
                "directive.classified",
                "CEO classified directive",
                detail=classification.model_dump(),
                agent_role="ceo",
                directive_id=directive.id,
            )
            agent_route = plan_agent_route(
                classification,
                self.registry,
                active_agent_id=session.active_agent_id,
            )
            self.audit.record(
                "routing.agent.shadow",
                "Planned agent route without changing execution",
                detail=asdict(agent_route),
                agent_role=session.active_agent_id,
                directive_id=directive.id,
                project_id=session.project_id,
            )

            directive.directive_type = DirectiveType(classification.directive_type)
            directive.assigned_squad = classification.primary_squad
            directive.assigned_agents = classification.agents_needed
            directive.requires_approval = classification.approval_tier
            directive.budget_required = classification.estimated_cost_eur
            directive.budget_available = self.ledger.get_balance()

            # ----- Route detection: execute | clarify | answer -----
            # ``informational`` maps to answer regardless of the emitted route
            # (keeps directive_type compat). At the clarify cap a ``clarify``
            # route is rejected engine-side and forced to a deterministic
            # resolution: answer for questions (informational), else execute.
            route = self._resolve_channel_route(
                classification, clarify_capped
            )
            if route == "clarify":
                return self._handle_clarify(
                    directive, classification, session_id, start_time
                )

            if (
                agent_route.action == "delegate"
                and agent_route.destination_agent_ids
                and not agent_route.requires_confirmation
                and session.project_id
                and not (
                    route == "execute"
                    and self._should_gate(classification)
                )
            ):
                return self._handle_delegation(
                    directive,
                    classification,
                    agent_route.destination_agent_ids,
                    session,
                    start_time,
                )

            transition_from: str | None = None
            handoff_origin: ConversationSession | None = None
            if (
                agent_route.action in {"handoff", "return_to_ceo"}
                and agent_route.destination_agent_ids
                and agent_route.confidence >= 0.85
                and not agent_route.requires_confirmation
                and not (
                    route == "execute"
                    and self._should_gate(classification)
                )
            ):
                destination = agent_route.destination_agent_ids[0]
                try:
                    self.registry.get(destination, company_state=state)
                except Exception as exc:  # noqa: BLE001 — safe CEO fallback
                    self.audit.record(
                        "routing.handoff_failed",
                        "Recipient startup failed; kept current owner",
                        detail={
                            "destination": destination,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                        agent_role=session.active_agent_id,
                        directive_id=directive.id,
                        project_id=session.project_id,
                    )
                else:
                    transition_from = session.active_agent_id
                    handoff_origin = session
                    session = self.channel.handoff(
                        session_id,
                        to_agent_id=destination,
                        reason=agent_route.reason,
                        confidence=agent_route.confidence,
                        directive_id=directive.id,
                    )
                    self.audit.record(
                        "routing.handoff",
                        "Transferred active conversation owner",
                        detail={
                            "handoff_id": session.handoff_id,
                            "from_agent_id": transition_from,
                            "to_agent_id": session.active_agent_id,
                            "confidence": agent_route.confidence,
                            "reason": agent_route.reason,
                        },
                        agent_role=session.active_agent_id,
                        directive_id=directive.id,
                        project_id=session.project_id,
                    )

            if (
                route in {"answer", "execute"}
                and session.active_agent_id != "ceo"
            ):
                specialist = self.registry.get(
                    session.active_agent_id,
                    company_state=state,
                )
                try:
                    return self._handle_specialist_chat(
                        directive,
                        classification,
                        specialist,
                        session,
                        start_time,
                        transition_from=transition_from,
                        session_context=session_context,
                    )
                except Exception as exc:
                    if handoff_origin is not None and session.handoff_id:
                        failed_destination = session.active_agent_id
                        session = self.channel.rollback_handoff(
                            session.id,
                            handoff_id=session.handoff_id,
                            restore=handoff_origin,
                        )
                        self.audit.record(
                            "routing.handoff_failed",
                            "Recipient reply failed; restored previous owner",
                            detail={
                                "destination": failed_destination,
                                "error": f"{type(exc).__name__}: {exc}",
                            },
                            agent_role=session.active_agent_id,
                            directive_id=directive.id,
                            project_id=session.project_id,
                        )
                    raise

            # ----- Agentic CEO chat (06-16 P2) -----
            # A real ``answer``/``execute`` request runs the upgraded
            # NativeRunner loop AS the CEO (persona + in-loop tools +
            # streaming + inline approval gate) in-conversation. The fast
            # classify above still decided route/gate/clarify; here we hand
            # the real work to the loop instead of a single ``ceo.answer()``
            # /handler call. Gated only when the model can't do native
            # tool_use (falls back to the legacy single-call path below).
            if route in ("answer", "execute") and self._agentic_chat_available():
                directive.directive_type = DirectiveType(
                    classification.directive_type
                )
                seed = self._compose_session_context(session_id) or None
                return self._handle_agentic_chat(
                    directive,
                    classification,
                    ceo,
                    session_id,
                    start_time,
                    seed_context=seed,
                )

            if route == "answer":
                return self._handle_answer(
                    directive,
                    classification,
                    ceo,
                    session_id,
                    start_time,
                    session_context=session_context,
                    recent_context=recent_context,
                )

            # ----- Threshold spend gate (PR2, Decision 7) -----
            # ``auto``/``ceo`` tier under the founder threshold runs
            # immediately (cost streams live). ``master`` tier OR an
            # estimated cost over the founder-set threshold posts a preview
            # turn and pauses — NOTHING executes before a founder GO. The
            # estimate is the CEO's guess; the preview labels it as such and
            # the post-GO final turn records the ACTUAL run cost.
            if self._should_gate(classification):
                return self._handle_gate(
                    directive, classification, session_id, start_time
                )

            handler = {
                DirectiveType.ACQUISITION: self._handle_acquisition,
                DirectiveType.STRATEGIC: self._handle_strategic,
                DirectiveType.OPERATIONAL: self._handle_operational,
                DirectiveType.INFORMATIONAL: self._handle_informational,
            }.get(directive.directive_type, self._handle_operational)
            self.audit.record(
                "directive.routed",
                "Routed directive to handler",
                detail={"directive_type": directive.directive_type.value},
                directive_id=directive.id,
            )

            result = handler(directive, classification, ceo)
            result.session_id = session_id
            # Record the CEO's final (dispatch) turn and close the session.
            self.channel.add_turn(
                session_id,
                role="ceo",
                content=result.message,
                kind="final",
                cost=result.total_ai_cost,
                directive_id=directive.id,
            )
            self.channel.update_session_state(
                session_id,
                SessionStatus.DISPATCHED,
                route="execute",
                directive_id=directive.id,
                project_id=result.project_id,
                approval_id=result.approval_id,
            )

            decision_result_payload: dict[str, Any] = {
                "status": result.status,
                "message": result.message[:500],
            }
            if result.project_id:
                decision_result_payload["project_id"] = result.project_id
            if result.debate_id:
                decision_result_payload["debate_id"] = result.debate_id
            if result.approval_id:
                decision_result_payload["approval_id"] = result.approval_id
            self.journal.log(Decision(
                directive_id=directive.id,
                directive_type=directive.directive_type.value if directive.directive_type else "unknown",
                raw_input=directive.raw_input,
                classification=classification.model_dump() if classification else {},
                result=decision_result_payload,
                agents_involved=result.agents_used,
                total_ai_cost=result.total_ai_cost,
                duration_seconds=time.time() - start_time,
            ))
            self.audit.record(
                "journal.recorded",
                "Recorded directive decision journal entry",
                detail={"status": result.status},
                directive_id=directive.id,
            )
            self.audit.record(
                "directive.completed",
                "Completed directive processing",
                detail={"status": result.status},
                directive_id=directive.id,
            )
            return result
        except Exception as exc:
            self.audit.record(
                "directive.failed",
                "Directive processing failed",
                detail={"error": str(exc)},
                directive_id=directive.id,
            )
            raise
        finally:
            self.agent_status.set("ceo", "idle")
