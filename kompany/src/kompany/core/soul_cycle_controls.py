"""Runtime safety controls for recurring soul cycles."""

from __future__ import annotations

from typing import Any

VALID_MODES = frozenset({"disabled", "dry_run", "native"})
CYCLE_TASK_TITLE_PREFIX = "Soul cycle:"
DEFAULT_MAX_COMMENTS_PER_CYCLE = 5


def resolve_cycle_controls(
    settings: Any,
    role: str,
    cadence: dict[str, Any],
) -> dict[str, Any]:
    resolved = dict(cadence)
    overrides = getattr(settings, "soul_cycle_overrides", {}) or {}
    override = overrides.get(role, {}) if isinstance(overrides, dict) else {}
    if isinstance(override, dict):
        resolved.update(override)
    mode = str(resolved.get("scheduler_mode", "native")).strip().lower()
    resolved["scheduler_mode"] = mode if mode in VALID_MODES else "disabled"
    for key in (
        "max_comments_per_cycle",
        "max_original_posts_per_day",
        "max_external_proposals_per_cycle",
    ):
        if key in resolved:
            try:
                resolved[key] = max(0, int(resolved[key]))
            except (TypeError, ValueError):
                resolved[key] = 0
    return resolved


def is_cycle_role(settings: Any, role: str) -> bool:
    """Whether the founder set cycle limits for ``role``."""
    overrides = getattr(settings, "soul_cycle_overrides", {}) or {}
    return isinstance(overrides, dict) and role in overrides


def enforce_cycle_proposal_gate(
    engine: Any,
    *,
    tool_name: str,
    inputs: dict[str, Any],
    role: str,
    project_id: str | None,
    task_id: str | None,
    controls: dict[str, Any] | None,
) -> None:
    """Refuse a proposal that breaks the limits of its soul cycle.

    Work outside a cycle passes. A cycle whose task id or controls got lost
    is refused: without them no limit can be checked (issue #141).
    """
    if not task_id:
        if controls is None:
            return
        _audit_refusal(engine, "cycle_task_missing", role, project_id, task_id)
        raise ValueError("cycle_task_missing")
    if controls is None:
        task = engine.projects.get_task(task_id)
        if task is None or not (task.title or "").startswith(CYCLE_TASK_TITLE_PREFIX):
            return
        _audit_refusal(engine, "cycle_controls_missing", role, project_id, task_id)
        raise ValueError("cycle_controls_missing")
    controls = resolve_cycle_controls(engine.settings, role, controls)
    mode = controls.get("scheduler_mode", "disabled")
    if mode != "native":
        reason = "scheduler_disabled" if mode == "disabled" else "scheduler_not_native"
        _audit_refusal(engine, reason, role, project_id, task_id)
        raise ValueError(reason)
    allowed_tools = controls.get("auto_execute_tools", [])
    if not isinstance(allowed_tools, list) or tool_name not in allowed_tools:
        _audit_refusal(
            engine,
            "tool_not_auto_authorized",
            role,
            project_id,
            task_id,
        )
        raise ValueError("tool_not_auto_authorized")
    try:
        limit = max(
            0,
            int(controls.get("max_external_proposals_per_cycle", 1)),
        )
    except (TypeError, ValueError):
        limit = 0
    count = engine.db.execute(
        """SELECT COUNT(*) AS n FROM approval_requests
           WHERE action_type = 'tool_action'
             AND json_extract(payload, '$.task_id') = ?""",
        (task_id,),
    ).fetchone()["n"]
    if int(count) >= limit:
        _audit_refusal(
            engine,
            "proposal_budget_exhausted",
            role,
            project_id,
            task_id,
        )
        raise ValueError("proposal_budget_exhausted")
    if tool_name.endswith(".engage") and inputs.get("action") != "like":
        comments = engine.db.execute(
            """SELECT COUNT(*) AS n FROM approval_requests
               WHERE action_type = 'tool_action'
                 AND json_extract(payload, '$.task_id') = ?
                 AND json_extract(payload, '$.tool_name') = ?
                 AND json_extract(payload, '$.inputs.action') IS NOT 'like'""",
            (task_id, tool_name),
        ).fetchone()["n"]
        if int(comments) >= controls.get(
            "max_comments_per_cycle", DEFAULT_MAX_COMMENTS_PER_CYCLE
        ):
            _audit_refusal(
                engine, "comment_budget_exhausted", role, project_id, task_id
            )
            raise ValueError("comment_budget_exhausted")
    if tool_name.endswith(".post"):
        daily_limit = max(0, int(controls.get("max_original_posts_per_day", 0)))
        posts_today = engine.db.execute(
            """SELECT COUNT(*) AS n FROM approval_requests
               WHERE action_type = 'tool_action'
                 AND json_extract(payload, '$.tool_name') = ?
                 AND date(created_at, 'localtime') = date('now', 'localtime')""",
            (tool_name,),
        ).fetchone()["n"]
        if int(posts_today) >= daily_limit:
            _audit_refusal(
                engine,
                "daily_post_budget_exhausted",
                role,
                project_id,
                task_id,
            )
            raise ValueError("daily_post_budget_exhausted")


def _audit_refusal(
    engine: Any,
    reason: str,
    role: str,
    project_id: str | None,
    task_id: str | None,
) -> None:
    engine.audit.record(
        "soul_cycle.proposal_refused",
        f"Soul cycle proposal refused: {reason}",
        detail={"reason": reason, "role": role, "task_id": task_id},
        agent_role=role,
        project_id=project_id,
    )
