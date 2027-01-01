"""Per-project revenue target REST endpoints.

Mirrors the CLI ``kompany target-project ...`` commands and the additive
``project_targets`` array on ``GET /status``. Writes go through the engine
(``set_project_target`` / ``delete_project_target``) so they are audited.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from kompany.interfaces.api_parts.deps import get_engine
from kompany.state.project_targets import ProjectRevenueScope, ProjectTarget

router = APIRouter()


class ProjectTargetRequest(BaseModel):
    """Body for ``PUT /project-targets/{project_id}`` (no silent defaults)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    owner: str
    amount: float
    currency: str
    starts_at: str
    deadline: str
    revenue_scope: ProjectRevenueScope


@router.get("/project-targets")
def list_project_targets() -> dict[str, Any]:
    """Every configured per-project target with its own progress + state."""
    from kompany.core.status_ops import project_targets_block

    return project_targets_block(get_engine())


@router.get("/project-targets/{project_id}")
def get_project_target(project_id: str) -> dict[str, Any]:
    """One project's target and progress; 404 with explicit state when none."""
    view = get_engine().get_project_target(project_id)
    if view is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No per-project target for project '{project_id}' "
                "(no_project_target)"
            ),
        )
    return view


@router.put("/project-targets/{project_id}")
def put_project_target(
    project_id: str, req: ProjectTargetRequest
) -> dict[str, Any]:
    """Create or replace one project's revenue target (audited)."""
    try:
        target = ProjectTarget(project_id=project_id, **req.model_dump())
        return get_engine().set_project_target(target)
    except ValueError as exc:
        raise HTTPException(
            status_code=404 if "Unknown project" in str(exc) else 422,
            detail=str(exc),
        ) from exc


@router.delete("/project-targets/{project_id}")
def delete_project_target(project_id: str) -> dict[str, Any]:
    """Delete one project's revenue target (idempotent, audited when removed)."""
    deleted = get_engine().delete_project_target(project_id)
    return {
        "project_id": project_id,
        "deleted": deleted,
        "state": "no_project_target",
    }
