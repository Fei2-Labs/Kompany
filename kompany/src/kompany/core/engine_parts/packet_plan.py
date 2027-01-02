"""Directive-derived execution plans for decision packets (issue #123).

The COO plan used to be four fixed steps, so a directive's named
deliverables never became tasks. This module asks the COO to plan from the
directive text, turns that plan into project tasks, gives every task the
directive as context, and checks the named deliverables at review time.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from kompany.state.models import (
    COOExecutionPlan,
    DecisionChainPacket,
    PlannedTask,
    Project,
    ProjectType,
    Task,
)

PLAN_AGENTS = (
    "researcher", "analyst", "writer", "builder", "designer", "procurement", "coo",
)
MAX_PLAN_TASKS = 8
# Turn caps the COO may assign per task. Research that reads many sources
# does not fit the 30-turn default (issue #128).
MIN_PLAN_TURNS = 10
MAX_PLAN_TURNS = 60
_APPROVAL_TASK = re.compile(r"\b(confirm|record|obtain|document)\b.*\bapproval\b", re.I)


class _DirectivePlan(BaseModel):
    """What the COO returns for one directive."""

    project_name: str = ""
    project_type: str = ""
    tasks: list[PlannedTask] = Field(default_factory=list)


def _plan_prompt(raw_input: str) -> str:
    return (
        "Plan the execution of this founder directive.\n\n"
        f"Directive:\n{raw_input}\n\n"
        "Return one task per concrete deliverable the directive names, plus "
        "only the preparation tasks those deliverables need. Rules:\n"
        "- `title`: what to produce, specific to this directive.\n"
        f"- `assigned_agent`: one of {', '.join(PLAN_AGENTS)}.\n"
        "- `deliverable`: the output file path relative to the project "
        "workspace, exactly as the directive names it; empty when the task "
        "produces no file.\n"
        "- `acceptance`: a check a reviewer can verify, such as the file "
        "exists and contains the sections the directive requires.\n"
        f"- `max_turns`: agentic turns the task may use. 30 for a routine "
        f"task; up to {MAX_PLAN_TURNS} for research or analysis that must "
        "read many sources.\n"
        "- Do not add tasks for confirming approval, creating the project or "
        "reviewing outputs; the engine does those itself.\n"
        f"- At most {MAX_PLAN_TASKS} tasks.\n"
        "`project_name`: the name the directive gives the project, else empty. "
        "`project_type`: revenue, operational or strategic when the directive "
        "states it, else empty.\n"
    )


def _safe_deliverable(value: str) -> str:
    """Keep a workspace-relative path; drop anything that could escape it."""
    path = (value or "").strip().strip("`'\"")
    if not path or path.startswith(("/", "~")) or "\\" in path:
        return ""
    if any(part in {"..", ""} for part in path.split("/")):
        return ""
    return path


def _plan_turns(value: int | None) -> int | None:
    if value is None or value <= 0:
        return None
    return max(MIN_PLAN_TURNS, min(int(value), MAX_PLAN_TURNS))


def _clean_plan(plan: _DirectivePlan) -> COOExecutionPlan:
    tasks: list[PlannedTask] = []
    for item in plan.tasks:
        title = (item.title or "").strip()
        if not title or _APPROVAL_TASK.search(title):
            continue
        agent = (item.assigned_agent or "").strip().lower()
        tasks.append(
            PlannedTask(
                title=title[:140],
                assigned_agent=agent if agent in PLAN_AGENTS else "coo",
                deliverable=_safe_deliverable(item.deliverable),
                acceptance=(item.acceptance or "").strip()[:500],
                max_turns=_plan_turns(item.max_turns),
            )
        )
        if len(tasks) == MAX_PLAN_TASKS:
            break
    project_type = (plan.project_type or "").strip().lower()
    valid_types = {member.value for member in ProjectType}
    return COOExecutionPlan(
        steps=[task.title for task in tasks],
        assigned_agents=list(dict.fromkeys(task.assigned_agent for task in tasks)),
        tasks=tasks,
        project_name=(plan.project_name or "").strip()[:120],
        project_type=project_type if project_type in valid_types else "",
    )


def _fallback_plan(raw_input: str) -> COOExecutionPlan:
    """One task carrying the directive itself, when the COO cannot plan."""
    title = " ".join(raw_input.split())[:140] or "Execute approved packet"
    task = PlannedTask(title=title, assigned_agent="coo")
    return COOExecutionPlan(steps=[title], assigned_agents=["coo"], tasks=[task])


def plan_from_directive(
    engine: Any, raw_input: str, directive_id: str | None = None
) -> COOExecutionPlan:
    """Ask the COO for a plan built from the directive text.

    A planning failure never blocks the packet: the fallback is a single
    task that carries the directive, and the reason is audited.
    """
    try:
        coo = engine.registry.get("coo", company_state=engine.get_company_state())
        resp = coo.call_structured(
            prompt=_plan_prompt(raw_input),
            output_schema=_DirectivePlan,
            directive_id=directive_id,
            action_type="decision_chain_plan",
        )
        plan = _clean_plan(resp.parsed)
        if plan.tasks:
            return plan
        reason = "COO returned no usable tasks"
    except Exception as exc:  # noqa: BLE001 — planning is best-effort
        reason = f"{type(exc).__name__}: {exc}"
    engine.audit.record(
        "decision_chain.plan_fallback",
        "COO could not plan from the directive; using a single-task plan",
        detail={"reason": reason[:300]},
        agent_role="coo",
        directive_id=directive_id,
    )
    return _fallback_plan(raw_input)


def packet_project_fields(
    packet: DecisionChainPacket,
) -> tuple[str, ProjectType, list[PlannedTask]]:
    """Project name, type and tasks for an approved packet.

    Packets approved before plans carried ``tasks`` fall back to ``steps``.
    """
    plan = packet.execution_plan
    name = plan.project_name or f"Execute: {packet.raw_input[:50]}"
    if plan.project_type:
        project_type = ProjectType(plan.project_type)
    elif packet.revenue_proposal.shortfall > 0:
        project_type = ProjectType.REVENUE
    else:
        project_type = ProjectType.OPERATIONAL
    tasks = list(plan.tasks)
    if not tasks:
        agents = plan.assigned_agents or ["coo"]
        steps = plan.steps or ["Execute approved packet"]
        tasks = [
            PlannedTask(title=step, assigned_agent=agents[i % len(agents)])
            for i, step in enumerate(steps)
        ]
    return name, project_type, tasks


def _packet_of(project: Project) -> dict[str, Any] | None:
    packet = (project.plan or {}).get("packet")
    return packet if isinstance(packet, dict) else None


def packet_task_brief(project: Project, task: Task) -> str:
    """Prompt section giving a packet task its directive and acceptance check.

    Empty for projects that did not come from a decision packet.
    """
    packet = _packet_of(project)
    if not packet or not packet.get("raw_input"):
        return ""
    lines = [
        "\nFounder directive this project executes (the source of truth for "
        "scope and required contents):",
        str(packet["raw_input"]),
        "",
        "The founder already approved this directive"
        + (f" (approval {packet['approval_id']})" if packet.get("approval_id") else "")
        + ". Do not write approval records or confirmations.",
    ]
    for item in (packet.get("execution_plan") or {}).get("tasks") or []:
        if item.get("title") != task.title:
            continue
        if item.get("deliverable"):
            lines.append(
                f"Deliverable for this task: write `{item['deliverable']}` "
                "in the project workspace."
            )
        if item.get("acceptance"):
            lines.append(f"Acceptance check: {item['acceptance']}")
        break
    return "\n".join(lines) + "\n"


def capped_task_unfinished(project: Project, task: Task, workspace: Path) -> bool:
    """True when a packet task that hit the turn cap has not produced its output.

    A capped session often leaves helper scripts behind. Those are not the
    deliverable, so they must not make the task count as delivered. The
    task is finished only when the plan names a deliverable for it and that
    file exists and is not empty. Projects that did not come from a
    decision packet keep their existing turn-cap handling.
    """
    packet = _packet_of(project)
    if not packet:
        return False
    for item in (packet.get("execution_plan") or {}).get("tasks") or []:
        if item.get("title") != task.title:
            continue
        deliverable = _safe_deliverable(str(item.get("deliverable") or ""))
        if not deliverable:
            return True
        target = Path(workspace) / deliverable
        return not (target.is_file() and target.stat().st_size > 0)
    return True


def review_findings(engine: Any, project: Project) -> list[str]:
    """Problems a delivery review must not pass over.

    Reports named deliverables that are missing or empty in the workspace,
    and tasks that stopped at the turn cap. The file check runs only when
    the project has a workspace (harness execution).
    """
    findings: list[str] = []
    for task in engine.projects.list_tasks(project.id):
        result = task.result if isinstance(task.result, dict) else {}
        if result.get("exit_status") == "error_max_turns":
            findings.append(f"task '{task.title}' stopped at the turn cap")
    packet = _packet_of(project) or {}
    workspace = Path(engine.settings.data_dir) / "workspaces" / project.id
    if not workspace.is_dir():
        return findings
    for item in (packet.get("execution_plan") or {}).get("tasks") or []:
        deliverable = _safe_deliverable(str(item.get("deliverable") or ""))
        if not deliverable:
            continue
        target = workspace / deliverable
        if not target.is_file() or target.stat().st_size == 0:
            findings.append(f"deliverable '{deliverable}' is missing or empty")
    return findings


__all__ = [
    "capped_task_unfinished",
    "packet_project_fields",
    "packet_task_brief",
    "plan_from_directive",
    "review_findings",
]
