"""Metered external judgment call paths + per-project budget cap (issue #95).

The generic tool ``judgment.judge`` lives in
:mod:`kompany.core.judgment_models` and is registered by the
``typesafe_judgment`` integration. This module owns:

* the per-project USD budget cap (default from
  ``KompanySettings.judgment_budget_cap_usd``; per-project override in
  ``company_config`` under ``judgment_budget_cap_usd:<project_id>``), and
* :func:`run_judgment`: under the cap it runs the tool now, books the
  provider's actual cost as one ``tool_cost`` ledger row attributed to the
  project (and task in the description + audit), and returns typed answers;
  over the cap it parks a normal ``tool_action`` approval card. A missing
  credential or provider error returns ``ok: False`` with ``detail`` —
  never a deterministic fallback, because this is a direct request for a
  judgment (the fail-open seam in ``core/judgment.py`` is separate).
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from kompany.core.judgment_models import (
    DEFAULT_MODEL,
    JUDGMENT_TOOL_NAME,
    PROVIDER_TYPESAFE,
    ExternalJudgmentError,
    JudgmentAnswer,
    JudgmentInput,
    JudgmentOutput,
    JudgmentQuestion,
    JudgmentTool,
    JudgmentUsage,
    MissingCredentialError,
    ProviderError,
    ProviderResult,
    build_provider_payload,
    estimate_cost_usd,
    estimate_input_tokens,
    provider_prices,
)

DEFAULT_BUDGET_CAP_USD = 0.05
CAP_CONFIG_PREFIX = "judgment_budget_cap_usd:"


# ---------------------------------------------------------------------------
# Per-project budget cap
# ---------------------------------------------------------------------------


def _config_key(project_id: str) -> str:
    return f"{CAP_CONFIG_PREFIX}{project_id}"


def project_judgment_cap_usd(engine: Any, project_id: str) -> float:
    """The project's current cap: per-project override, else the setting."""
    row = engine.db.execute(
        "SELECT value FROM company_config WHERE key = ?",
        (_config_key(project_id),),
    ).fetchone()
    if row is not None:
        try:
            cap = float(row["value"])
        except (TypeError, ValueError):
            cap = math.nan
        if math.isfinite(cap) and cap >= 0:
            return cap
    default = getattr(engine.settings, "judgment_budget_cap_usd", DEFAULT_BUDGET_CAP_USD)
    try:
        default = float(default)
    except (TypeError, ValueError):
        default = DEFAULT_BUDGET_CAP_USD
    return default if math.isfinite(default) and default >= 0 else DEFAULT_BUDGET_CAP_USD


def set_project_judgment_cap(
    engine: Any, project_id: str, cap_usd: float
) -> dict[str, Any]:
    """Persist a per-project judgment budget cap (USD)."""
    try:
        cap = float(cap_usd)
    except (TypeError, ValueError) as exc:
        raise ValueError("cap_usd must be a number") from exc
    if not math.isfinite(cap) or cap < 0:
        raise ValueError("cap_usd must be a finite number >= 0")
    if engine.projects.get(project_id) is None:
        raise ValueError(f"Unknown project {project_id!r}")
    with engine.db.write_transaction():
        engine.db.execute(
            """INSERT INTO company_config (key, value, updated_at)
               VALUES (?, ?, datetime('now'))
               ON CONFLICT(key) DO UPDATE SET
                 value = excluded.value, updated_at = excluded.updated_at""",
            (_config_key(project_id), str(cap)),
        )
    engine.audit.record(
        "judgment.cap_set",
        f"Judgment budget cap set for project {project_id}",
        detail={"project_id": project_id, "cap_usd": cap},
        project_id=project_id,
    )
    return {"project_id": project_id, "cap_usd": cap}


# ---------------------------------------------------------------------------
# Direct call path (under cap) and parking path (over cap)
# ---------------------------------------------------------------------------


def _question_keys(inputs: JudgmentInput) -> list[str]:
    return sorted(inputs.questions)


def _book_cost(
    engine: Any,
    *,
    project_id: str,
    task_id: str | None,
    inputs: JudgmentInput,
    model: str,
    cost: float,
) -> None:
    from kompany.state.models import LedgerCategory

    where = f"project {project_id}"
    if task_id:
        where += f", task {task_id}"
    engine.ledger.record(
        amount=-abs(cost),
        description=f"Judgment: {inputs.provider} {model} ({where})",
        category=LedgerCategory.TOOL_COST,
        project_id=project_id,
        approved_by="master",
    )


def run_judgment(
    engine: Any,
    project_id: str,
    questions: Mapping[str, Any],
    state: Any,
    *,
    task_id: str | None = None,
    provider: str = PROVIDER_TYPESAFE,
    model: str = DEFAULT_MODEL,
    requested_by: str = "cli",
    cap_usd: float | None = None,
) -> dict[str, Any]:
    """Run one metered judgment call for ``project_id``.

    Under the project's cap: execute now, book one ``tool_cost`` ledger row
    with the provider's actual cost, and return typed answers. Over the
    cap: park a normal ``tool_action`` approval card and return
    ``status: "pending_approval"``. A missing credential or provider error
    returns ``ok: False, status: "failed"`` with ``detail``.
    """
    from pydantic import ValidationError

    from kompany.core import tool_actions

    if engine.projects.get(project_id) is None:
        raise ValueError(f"Unknown project {project_id!r}")
    try:
        inputs = JudgmentInput(
            provider=provider,
            model=model,
            state=state,
            questions=questions,
            task_id=task_id,
        )
    except ValidationError as exc:
        raise ValueError(f"invalid judgment input: {exc}") from None

    entry = tool_actions.tool_registry(engine).get(JUDGMENT_TOOL_NAME)
    if entry is None:
        raise RuntimeError(f"tool {JUDGMENT_TOOL_NAME!r} is not registered")
    tool = entry["tool"]
    estimate = float(tool.estimate_cost(inputs).total_usd)

    if cap_usd is not None:
        try:
            cap = float(cap_usd)
        except (TypeError, ValueError) as exc:
            raise ValueError("cap_usd must be a number") from exc
        if not math.isfinite(cap) or cap < 0:
            raise ValueError("cap_usd must be a finite number >= 0")
    else:
        cap = project_judgment_cap_usd(engine, project_id)

    if estimate > cap:
        summary = (
            f"Run external judgment on project {project_id}: "
            f"{len(inputs.questions)} question(s), provider {inputs.provider}, "
            f"est ${estimate:.6f} > cap ${cap:.6f}"
        )
        reason = (
            f"judgment estimate ${estimate:.6f} exceeds project cap ${cap:.6f}"
        )
        card = engine.propose_action(
            JUDGMENT_TOOL_NAME,
            inputs.model_dump(mode="json"),
            summary=summary,
            severity="medium",
            requested_by=requested_by,
            project_id=project_id,
            task_id=task_id,
            reason=reason,
        )
        engine.audit.record(
            "judgment.parked",
            f"Judgment over cap parked for approval: {JUDGMENT_TOOL_NAME}",
            detail={
                "approval_id": card.get("id"),
                "project_id": project_id,
                "task_id": task_id,
                "provider": inputs.provider,
                "model": inputs.model,
                "questions": _question_keys(inputs),
                "estimated_cost_usd": estimate,
                "cap_usd": cap,
            },
            project_id=project_id,
        )
        return {
            "ok": True,
            "status": "pending_approval",
            "approval_id": card.get("id"),
            "project_id": project_id,
            "task_id": task_id,
            "provider": inputs.provider,
            "model": inputs.model,
            "estimated_cost_usd": estimate,
            "cap_usd": cap,
        }

    ctx = tool_actions.build_tool_context(engine, project_id=project_id)
    raw = tool.execute(inputs, ctx)
    out = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
    if not out.get("ok"):
        detail = str(out.get("detail") or "judgment failed")
        engine.audit.record(
            "judgment.failed",
            f"Judgment failed: {JUDGMENT_TOOL_NAME}",
            detail={
                "project_id": project_id,
                "task_id": task_id,
                "provider": inputs.provider,
                "model": out.get("model") or inputs.model,
                "questions": _question_keys(inputs),
                "cap_usd": cap,
                "detail": detail,
            },
            project_id=project_id,
        )
        return {
            "ok": False,
            "status": "failed",
            "detail": detail,
            "project_id": project_id,
            "task_id": task_id,
            "provider": inputs.provider,
            "model": out.get("model") or inputs.model,
            "estimated_cost_usd": estimate,
            "cap_usd": cap,
        }

    cost = float(out.get("cost_usd") or 0.0)
    resolved_model = str(out.get("model") or inputs.model)
    _book_cost(
        engine,
        project_id=project_id,
        task_id=task_id,
        inputs=inputs,
        model=resolved_model,
        cost=cost,
    )
    engine.audit.record(
        "judgment.completed",
        f"Judgment completed: {JUDGMENT_TOOL_NAME}",
        detail={
            "project_id": project_id,
            "task_id": task_id,
            "provider": inputs.provider,
            "model": resolved_model,
            "questions": _question_keys(inputs),
            "usage": out.get("usage") or {},
            "cost_usd": cost,
            "cap_usd": cap,
        },
        project_id=project_id,
    )
    return {
        **out,
        "status": "completed",
        "project_id": project_id,
        "task_id": task_id,
        "cap_usd": cap,
        "estimated_cost_usd": estimate,
    }


__all__ = [
    "CAP_CONFIG_PREFIX",
    "DEFAULT_BUDGET_CAP_USD",
    "DEFAULT_MODEL",
    "ExternalJudgmentError",
    "JUDGMENT_TOOL_NAME",
    "JudgmentAnswer",
    "JudgmentInput",
    "JudgmentOutput",
    "JudgmentQuestion",
    "JudgmentTool",
    "JudgmentUsage",
    "MissingCredentialError",
    "PROVIDER_TYPESAFE",
    "ProviderError",
    "ProviderResult",
    "build_provider_payload",
    "estimate_cost_usd",
    "estimate_input_tokens",
    "project_judgment_cap_usd",
    "provider_prices",
    "run_judgment",
    "set_project_judgment_cap",
]
