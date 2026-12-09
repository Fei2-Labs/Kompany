"""Bare, ledger-only projects created by the founder (issue #142).

A founder who sells through channels the engine does not run (a web shop,
a marketplace) needs a project to book that revenue against, without a
mission, tasks or agent work. ``request_project_create`` files a
``project_create`` approval; nothing is written to ``projects`` until the
founder approves, because the constitution gates directional changes.

The approved project carries ``plan["ledger_only"] = True``. The ticker,
the lane dispatcher and the project runner treat that flag as "never
decompose, never execute": an active project with no tasks would
otherwise be decomposed by the next tick and start agent spend.
"""

from __future__ import annotations

from typing import Any

from kompany.state.models import (
    ApprovalRequest,
    Project,
    ProjectStatus,
    ProjectType,
)

ACTION_PROJECT_CREATE = "project_create"
LEDGER_ONLY_KEY = "ledger_only"

# Statuses a duplicate name may reuse: the old project is gone for good.
_REUSABLE_STATUSES = {ProjectStatus.CANCELLED.value, ProjectStatus.FAILED.value}


def is_ledger_only(project: Project | None) -> bool:
    """True when the project only collects ledger rows and never runs."""
    return bool(project is not None and (project.plan or {}).get(LEDGER_ONLY_KEY))


def _clean_name(name: str) -> str:
    return " ".join((name or "").split())


def _duplicate_of(engine: Any, name: str) -> str | None:
    """Return why ``name`` is taken, or None when it is free."""
    key = name.casefold()
    for project in engine.projects.list_all():
        status = getattr(project.status, "value", project.status)
        if project.name.casefold() == key and status not in _REUSABLE_STATUSES:
            return f"project {project.id} ({status}) already has the name {project.name!r}"
    for request in engine.approvals.list_pending():
        if (
            request.action_type == ACTION_PROJECT_CREATE
            and str((request.payload or {}).get("name", "")).casefold() == key
        ):
            return f"approval {request.id} already asks to create {name!r}"
    return None


def request_project_create(
    engine: Any,
    name: str,
    project_type: str = ProjectType.REVENUE.value,
    budget: float = 0.0,
) -> dict[str, Any]:
    """File a founder approval to create a ledger-only project. No AI cost."""
    clean = _clean_name(name)
    if not clean:
        raise ValueError("project name must not be empty")
    try:
        ptype = ProjectType(project_type)
    except ValueError as exc:
        allowed = ", ".join(t.value for t in ProjectType)
        raise ValueError(f"project type must be one of: {allowed}") from exc
    if budget < 0:
        raise ValueError("budget must be >= 0")
    taken = _duplicate_of(engine, clean)
    if taken:
        raise ValueError(f"duplicate name: {taken}")
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=ACTION_PROJECT_CREATE,
            summary=(
                f"Create {ptype.value} project {clean!r} "
                f"(ledger only, budget EUR {budget:.2f}, no tasks, no agent work)"
            ),
            payload={"name": clean, "type": ptype.value, "budget": float(budget)},
            requested_by="founder",
            severity="low",
        )
    )
    engine.audit.record(
        "project.create_requested",
        f"Requested ledger-only project {clean!r}",
        detail={
            "approval_id": request.id,
            "name": clean,
            "type": ptype.value,
            "budget": float(budget),
        },
    )
    return {
        "status": "pending_approval",
        "approval_id": request.id,
        "name": clean,
        "type": ptype.value,
        "budget": float(budget),
    }


def approve_project_create(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    """Create the approved project. Idempotent via the ``effect_applied`` stamp."""
    payload = request.payload or {}
    name = _clean_name(str(payload.get("name", "")))
    try:
        ptype = ProjectType(str(payload.get("type", "")))
    except ValueError:
        return {"status": "invalid_payload"}
    if not name:
        return {"status": "invalid_payload"}
    # Another project may have taken the name while the card waited.
    key = name.casefold()
    for project in engine.projects.list_all():
        status = getattr(project.status, "value", project.status)
        if project.name.casefold() == key and status not in _REUSABLE_STATUSES:
            _comment(engine, request.id, f"Not created: project {project.id} already uses this name.")
            return {"status": "duplicate", "project_id": project.id}
    project = engine.projects.create(
        Project(
            name=name,
            type=ptype,
            status=ProjectStatus.ACTIVE,
            plan={
                LEDGER_ONLY_KEY: True,
                "created_via": "project-create",
                "approval_id": request.id,
            },
        )
    )
    budget = float(payload.get("budget") or 0.0)
    funding_note = ""
    if budget > 0:
        try:
            engine.fund_project(project.id, budget)
        except ValueError as exc:
            funding_note = f" Envelope not funded yet: {exc}"
    engine.approvals.update_payload(
        request.id, {"effect_applied": True, "project_id": project.id}
    )
    engine.audit.record(
        "project.created",
        f"Created ledger-only project {name!r}",
        detail={
            "approval_id": request.id,
            "project_id": project.id,
            "type": ptype.value,
            "budget": budget,
            "ledger_only": True,
        },
        project_id=project.id,
    )
    _comment(
        engine,
        request.id,
        f"Created project {project.id}. It only collects ledger rows; "
        f"no tasks are planned and no agents run.{funding_note}",
    )
    return {"status": "created", "project_id": project.id}


def reject_project_create(engine: Any, request: ApprovalRequest) -> dict[str, Any]:
    engine.audit.record(
        "project.create_rejected",
        "Founder declined a ledger-only project",
        detail={"approval_id": request.id, "name": (request.payload or {}).get("name")},
    )
    return {"status": "declined"}


def _comment(engine: Any, approval_id: str, body: str) -> None:
    try:
        engine.approvals.add_comment(approval_id, body=body, by_type="system", by_id=None)
    except Exception:  # noqa: BLE001 - a missing comment must not undo the effect
        pass


__all__ = [
    "ACTION_PROJECT_CREATE",
    "LEDGER_ONLY_KEY",
    "approve_project_create",
    "is_ledger_only",
    "reject_project_create",
    "request_project_create",
]
