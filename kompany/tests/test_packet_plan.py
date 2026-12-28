"""Decision-packet plans come from the directive (issue #123)."""

from __future__ import annotations

from types import SimpleNamespace

from kompany.core.engine_parts.packet_plan import (
    _DirectivePlan,
    packet_task_brief,
    plan_from_directive,
    review_findings,
)
from kompany.state.models import PlannedTask, ProjectType, Task, TaskStatus

from tests.test_engine import _wire_packet_execution, engine  # noqa: F401
from kompany.core.approval_identity import Actor

DIRECTIVE = (
    'Project name: "money-paths research". Strategic, non-revenue. '
    "Write reports/money-paths.md with a ranked table of five paths."
)


class _PlanningRegistry:
    """Registry whose COO returns a fixed plan; other roles just answer."""

    def __init__(self, plan=None, error=None):
        self.plan, self.error, self.prompts = plan, error, []

    def get(self, role, company_state=None):
        registry = self

        class _Agent:
            def call_structured(self, prompt, output_schema, **_kwargs):
                registry.prompts.append(prompt)
                if registry.error:
                    raise registry.error
                return SimpleNamespace(parsed=registry.plan, cost_usd=0.0)

            def call(self, prompt, **_kwargs):
                registry.prompts.append(prompt)
                return SimpleNamespace(text="output", cost_usd=0.0)

        return _Agent()


def _plan():
    return _DirectivePlan(
        project_name="money-paths research",
        project_type="strategic",
        tasks=[
            PlannedTask(title="Confirm user approval", assigned_agent="coo"),
            PlannedTask(
                title="Research five money paths",
                assigned_agent="researcher",
            ),
            PlannedTask(
                title="Write the ranked money-paths report",
                assigned_agent="writer",
                deliverable="reports/money-paths.md",
                acceptance="File exists and has a ranked table of five paths.",
            ),
            PlannedTask(
                title="Escape attempt",
                assigned_agent="nobody",
                deliverable="../../etc/passwd",
            ),
        ],
    )


def _prepare(engine, registry):  # noqa: F811
    engine.initialize_company(name="TestCo", goal="AI tools", capital=50.0)
    _wire_packet_execution(engine)
    engine.registry = registry
    packet = engine.prepare_decision_packet(DIRECTIVE)
    engine.approve_request(packet["approval_id"], actor=Actor("dashboard"))
    return packet


def test_plan_is_built_from_the_directive(engine):  # noqa: F811
    registry = _PlanningRegistry(plan=_plan())
    packet = _prepare(engine, registry)

    plan = packet["execution_plan"]
    assert DIRECTIVE in registry.prompts[0]
    assert plan["steps"] == [
        "Research five money paths",
        "Write the ranked money-paths report",
        "Escape attempt",
    ]
    assert plan["tasks"][1]["deliverable"] == "reports/money-paths.md"
    # Unknown agents fall back to the COO; escaping paths are dropped.
    assert plan["tasks"][2]["assigned_agent"] == "coo"
    assert plan["tasks"][2]["deliverable"] == ""
    assert plan["project_type"] == "strategic"


def test_project_and_tasks_follow_the_plan(engine):  # noqa: F811
    registry = _PlanningRegistry(plan=_plan())
    packet = _prepare(engine, registry)

    report = engine.execute_decision_packet(packet["approval_id"], actor=Actor("dashboard"))

    project = engine.projects.get(report["project_id"])
    assert project.name == "money-paths research"
    assert project.type == ProjectType.STRATEGIC
    tasks = engine.projects.list_tasks(project.id)
    assert [(t.title, t.assigned_agent) for t in tasks] == [
        ("Research five money paths", "researcher"),
        ("Write the ranked money-paths report", "writer"),
        ("Escape attempt", "coo"),
    ]
    writer_prompt = next(p for p in registry.prompts if "ranked money-paths report" in p and "Task:" in p)
    assert DIRECTIVE in writer_prompt
    assert "reports/money-paths.md" in writer_prompt
    assert f"approval {packet['approval_id']}" in writer_prompt
    assert "Do not write approval records" in writer_prompt


def test_planner_failure_falls_back_to_one_directive_task(engine):  # noqa: F811
    registry = _PlanningRegistry(error=RuntimeError("llm down"))
    packet = _prepare(engine, registry)

    plan = packet["execution_plan"]
    assert len(plan["tasks"]) == 1
    assert plan["steps"][0].startswith('Project name: "money-paths research"')
    events = [e["event_type"] for e in engine.audit.recent(limit=20)]
    assert "decision_chain.plan_fallback" in events


def test_no_target_amount_is_not_a_revenue_project(engine):  # noqa: F811
    plan = _plan()
    plan.project_type = ""
    engine.initialize_company(name="TestCo", goal="AI tools", capital=0.0)
    _wire_packet_execution(engine)
    engine.registry = _PlanningRegistry(plan=plan)
    packet = engine.prepare_decision_packet(DIRECTIVE)
    engine.approve_request(packet["approval_id"], actor=Actor("dashboard"))

    assert packet["revenue_proposal"]["shortfall"] == 0.0
    report = engine.execute_decision_packet(packet["approval_id"], actor=Actor("dashboard"))
    assert engine.projects.get(report["project_id"]).type == ProjectType.OPERATIONAL


def test_review_flags_missing_deliverable_and_turn_cap(engine, tmp_path):  # noqa: F811
    registry = _PlanningRegistry(plan=_plan())
    packet = _prepare(engine, registry)
    report = engine.execute_decision_packet(packet["approval_id"], actor=Actor("dashboard"))
    project = engine.projects.get(report["project_id"])
    # No workspace (single-call path): the file check does not apply.
    assert review_findings(engine, project) == []

    workspace = tmp_path / "workspaces" / project.id
    workspace.mkdir(parents=True)
    task = engine.projects.list_tasks(project.id)[0]
    engine.projects.update_task_status(
        task.id, TaskStatus.DELIVERED, result={"exit_status": "error_max_turns"}
    )
    findings = review_findings(engine, project)
    assert "deliverable 'reports/money-paths.md' is missing or empty" in findings
    assert "task 'Research five money paths' stopped at the turn cap" in findings

    run = SimpleNamespace(tasks_failed=0, tasks_completed=3)
    reviews = engine._c_level_review(project, run)
    assert all(r.verdict == "needs_revision" for r in reviews)
    assert "reports/money-paths.md" in reviews[0].notes

    (workspace / "reports").mkdir()
    (workspace / "reports" / "money-paths.md").write_text("| rank | path |\n")
    engine.projects.update_task_status(task.id, TaskStatus.COMPLETED, result={"exit_status": "success"})
    assert review_findings(engine, project) == []
    assert all(r.verdict == "approved" for r in engine._c_level_review(project, run))


def test_brief_is_empty_for_non_packet_projects():
    project = SimpleNamespace(plan={"paths": []})
    task = Task(project_id="p", title="x", assigned_agent="coo")
    assert packet_task_brief(project, task) == ""


def test_plan_from_directive_caps_task_count(engine):  # noqa: F811
    engine.initialize_company(name="TestCo", goal="AI tools", capital=50.0)
    many = _DirectivePlan(tasks=[PlannedTask(title=f"Task {i}") for i in range(20)])
    engine.registry = _PlanningRegistry(plan=many)
    assert len(plan_from_directive(engine, DIRECTIVE).tasks) == 8
