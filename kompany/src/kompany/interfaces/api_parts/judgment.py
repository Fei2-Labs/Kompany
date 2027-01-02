"""External judgment endpoints (issue #95).

``POST /judgment`` runs one metered judgment call (or parks it over the
project cap); ``GET/POST /judgment/cap/{project_id}`` reads and sets the
per-project budget cap. Same engine calls as CLI and SDK.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from kompany.core.external_judgment import JudgmentQuestion
from kompany.interfaces.api_parts.deps import get_engine

router = APIRouter()


class JudgmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(..., min_length=1)
    questions: dict[str, JudgmentQuestion]
    state: Any
    task_id: str | None = None
    provider: str = "typesafe"
    model: str = "jev-latest"
    cap_usd: float | None = Field(default=None, ge=0)


class JudgmentCapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cap_usd: float = Field(..., ge=0)


@router.post("/judgment")
def run_judgment_endpoint(req: JudgmentRequest) -> JSONResponse:
    """Run a metered external judgment call.

    Under the project cap: returns typed answers and books one ``tool_cost``
    ledger entry. Over the cap: returns ``status: pending_approval`` with an
    approval card id. Missing credential / provider error returns ``ok:
    false`` with HTTP 400 / 502 and no fabricated answer.
    """
    from kompany.core.external_judgment import run_judgment

    engine = get_engine()
    try:
        result = run_judgment(
            engine,
            req.project_id,
            req.questions,
            req.state,
            task_id=req.task_id,
            provider=req.provider,
            model=req.model,
            requested_by="api",
            cap_usd=req.cap_usd,
        )
    except ValueError as exc:
        status = 404 if "Unknown project" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if not result.get("ok"):
        detail = str(result.get("detail") or "")
        status = 400 if "missing credential" in detail else 502
        return JSONResponse(status_code=status, content=result)
    return JSONResponse(content=result)


@router.get("/judgment/cap/{project_id}")
def get_judgment_cap(project_id: str) -> dict[str, Any]:
    """Read the project's effective judgment budget cap (USD)."""
    from kompany.core.external_judgment import project_judgment_cap_usd

    engine = get_engine()
    if engine.projects.get(project_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown project {project_id!r}")
    return {
        "project_id": project_id,
        "cap_usd": project_judgment_cap_usd(engine, project_id),
    }


@router.post("/judgment/cap/{project_id}")
def set_judgment_cap(project_id: str, req: JudgmentCapRequest) -> dict[str, Any]:
    """Persist a per-project judgment budget cap (USD)."""
    from kompany.core.external_judgment import set_project_judgment_cap

    engine = get_engine()
    try:
        return set_project_judgment_cap(engine, project_id, req.cap_usd)
    except ValueError as exc:
        status = 404 if "Unknown project" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
