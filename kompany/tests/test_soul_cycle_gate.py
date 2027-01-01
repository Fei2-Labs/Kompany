"""Soul cycle limits hold in code, on every run of the cycle task (issue #141)."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from kompany.core.agent_tools.base import ToolContext
from kompany.core.agent_tools.chat_registry import IntegrationToolAdapter
from kompany.core.agent_tools.registry import ToolRegistry
from kompany.core.engine import KompanyEngine
from kompany.core.harness import HarnessResult
from kompany.core.harness_execution import execute_harness_task
from kompany.core.runner import ProjectRunResult
from kompany.core.ticker import _file_cycle_task
from kompany.plugins.contract import (
    AutonomyTier,
    CostEstimate,
    Integration,
    SideEffect,
    Tool,
)
from kompany.state.models import Project, ProjectType, Task, TaskStatus
from kompany.core.approval_identity import Actor

ROLE = "social_growth"
TOOL = "social.engage"


class _EngageIn(BaseModel):
    action: str = "comment"
    text: str = ""


class _EngageOut(BaseModel):
    status: str = "confirmed"


class _EngageTool(Tool):
    name = TOOL
    description = "comment on or like a post"
    input_schema = _EngageIn
    output_schema = _EngageOut
    side_effect = SideEffect.EXTERNAL_ACTION
    autonomy_tier = AutonomyTier.APPROVAL
    sent: list[str] = []

    def estimate_cost(self, inputs):
        return CostEstimate()

    def execute(self, inputs, ctx):
        _EngageTool.sent.append(f"{inputs.action}:{inputs.text}")
        return _EngageOut()


class _Social(Integration):
    integration_id = "social"
    display_name = "Social"
    required_credentials = ()

    def tools(self):
        return [_EngageTool()]


class _ProposingRunner:
    """Native-like vehicle: proposes one comment per run, then ends as told."""

    vehicle_name = "native"

    def __init__(self, engine, results):
        self._engine = engine
        self._results = list(results)
        self.context: dict = {}
        self.observations: list[str] = []
        self.prompts: list[str] = []

    def bind_execution_context(self, **context):
        self.context = context

    def _run(self, prompt):
        self.prompts.append(prompt)
        registry = ToolRegistry([IntegrationToolAdapter(_EngageTool())])
        ctx = ToolContext(engine=self._engine, extra=dict(self.context))
        self.observations.append(
            registry.dispatch(
                "social_engage",
                {"action": "comment", "text": f"run {len(self.prompts)}"},
                ctx,
            )
        )
        outcome = self._results.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def start(self, prompt, workspace, caps, on_event=None):
        return self._run(prompt)

    def resume(self, session_id, prompt, workspace, caps, on_event=None):
        return self._run(prompt)


@pytest.fixture()
def engine(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "kompany.plugins.loader.discover",
        lambda: {"integration": [_Social()], "soul": [], "playbook": [], "workflow": []},
    )
    _EngageTool.sent = []
    eng = KompanyEngine()
    eng.settings.data_dir = tmp_path
    eng.settings.allow_envelope_overdraw = True
    eng.set_tool_policy(ROLE, TOOL, allowed=True, requires_approval=False, actor=Actor("dashboard"))
    return eng


def _controls(**overrides):
    return {
        "scheduler_mode": "native",
        "max_external_proposals_per_cycle": 1,
        "max_comments_per_cycle": 1,
        "auto_execute_tools": [TOOL],
        **overrides,
    }


def _project(engine):
    project = Project(name="Social Growth", type=ProjectType.STRATEGIC)
    engine.projects.create(project)
    return project


def _cycle_task(engine, project, **overrides):
    task_id = _file_cycle_task(engine, project, ROLE, _controls(**overrides))
    assert task_id
    return engine.projects.get_task(task_id)


def _propose(engine, *, action="comment", task_id=None, controls=None, **extra):
    return engine.propose_action(
        TOOL,
        {"action": action, "text": "hello", **extra},
        summary="Engage",
        requested_by=ROLE,
        task_id=task_id,
        cycle_controls=controls,
    )


FAILED_RUN = HarnessResult(final_text="", exit_status="error", error="provider down")
FINISHED_RUN = HarnessResult(final_text="done", cost_usd=0.0)


# --- controls survive a failed run -----------------------------------------


@pytest.mark.parametrize("first_run", [FAILED_RUN, RuntimeError("crashed")])
def test_retry_after_failure_keeps_the_cycle_cap(engine, first_run):
    project = _project(engine)
    task = _cycle_task(engine, project)
    runner = _ProposingRunner(engine, [first_run, FINISHED_RUN])

    execute_harness_task(engine, runner, task, project, ProjectRunResult(project_id=project.id))
    engine.projects.requeue_task(task.id, "auto-retry 1/2")
    execute_harness_task(
        engine, runner, engine.projects.get_task(task.id), project,
        ProjectRunResult(project_id=project.id),
    )

    assert _EngageTool.sent == ["comment:run 1"]
    assert "proposal_budget_exhausted" in runner.observations[1]
    assert "growth cycle now" in runner.prompts[1]


def test_dry_run_holds_on_retry(engine):
    engine.settings.soul_cycle_overrides = {ROLE: {"scheduler_mode": "dry_run"}}
    project = _project(engine)
    task = _cycle_task(engine, project, scheduler_mode="dry_run")
    runner = _ProposingRunner(engine, [FAILED_RUN, FINISHED_RUN])

    execute_harness_task(engine, runner, task, project, ProjectRunResult(project_id=project.id))
    engine.projects.requeue_task(task.id, "auto-retry 1/2")
    execute_harness_task(
        engine, runner, engine.projects.get_task(task.id), project,
        ProjectRunResult(project_id=project.id),
    )

    assert _EngageTool.sent == []
    assert "scheduler_not_native" in runner.observations[1]
    assert "DRY-RUN ONLY" in runner.prompts[1]


def test_status_change_without_result_keeps_cycle_inputs(engine):
    task = _cycle_task(engine, _project(engine))

    engine.projects.update_task_status(task.id, TaskStatus.ACTIVE)
    engine.projects.update_task_status_raw(task.id, "blocked", result={"error": "x"})

    stored = engine.projects.get_task(task.id).result
    assert stored["cycle_controls"]["max_comments_per_cycle"] == 1
    assert stored["error"] == "x"


def test_ordinary_task_result_is_still_replaced(engine):
    project = _project(engine)
    task = Task(project_id=project.id, title="Write a memo", assigned_agent=ROLE)
    engine.projects.create_task(task)
    engine.projects.update_task_status(task.id, TaskStatus.PENDING, result={"cycle_controls": {}})

    engine.projects.update_task_status(task.id, TaskStatus.ACTIVE)

    assert not engine.projects.get_task(task.id).result


# --- missing cycle identity fails closed -----------------------------------


def test_cycle_task_without_controls_is_refused(engine):
    task = _cycle_task(engine, _project(engine))

    with pytest.raises(ValueError, match="cycle_controls_missing"):
        _propose(engine, task_id=task.id, controls=None)

    assert _EngageTool.sent == []


@pytest.mark.parametrize("task_id", [None, ""])
def test_controls_without_task_are_refused(engine, task_id):
    with pytest.raises(ValueError, match="cycle_task_missing"):
        _propose(engine, task_id=task_id, controls=_controls())

    assert _EngageTool.sent == []


def test_cycle_role_outside_a_cycle_waits_for_a_human(engine):
    engine.settings.soul_cycle_overrides = {ROLE: {"scheduler_mode": "dry_run"}}

    card = _propose(engine)

    assert card["status"] == "pending"
    assert _EngageTool.sent == []


def test_role_without_cycle_settings_keeps_auto_approval(engine):
    card = _propose(engine)

    assert card["status"] == "approved"
    assert _EngageTool.sent == ["comment:hello"]


# --- max_comments_per_cycle ------------------------------------------------


def test_comment_cap_is_enforced_below_the_proposal_cap(engine):
    task = _cycle_task(engine, _project(engine))
    controls = _controls(max_external_proposals_per_cycle=3)
    _propose(engine, task_id=task.id, controls=controls)

    with pytest.raises(ValueError, match="comment_budget_exhausted"):
        _propose(engine, task_id=task.id, controls=controls)
    _propose(engine, action="like", task_id=task.id, controls=controls)

    assert _EngageTool.sent == ["comment:hello", "like:hello"]


def test_engage_with_fallback_candidates_counts_as_one_comment(engine):
    """Fallbacks let one engage call move past a post that cannot take a
    comment (NO_COMMENT_BTN); the call still spends one comment of the cycle
    budget, so a second comment proposal is refused (issue #141)."""
    task = _cycle_task(engine, _project(engine))
    controls = _controls(max_external_proposals_per_cycle=3)
    fallbacks = [
        {"target": "post:b", "text": "second"},
        {"target": "post:c", "text": "third"},
    ]
    card = _propose(engine, task_id=task.id, controls=controls, target="post:a", fallbacks=fallbacks)

    assert card["status"] == "approved"
    with pytest.raises(ValueError, match="comment_budget_exhausted"):
        _propose(engine, task_id=task.id, controls=controls, target="post:d")
    assert _EngageTool.sent == ["comment:hello"]


def test_zero_comment_cap_blocks_comments_but_not_likes(engine):
    task = _cycle_task(engine, _project(engine))
    controls = _controls(max_comments_per_cycle=0)

    with pytest.raises(ValueError, match="comment_budget_exhausted"):
        _propose(engine, task_id=task.id, controls=controls)
    _propose(engine, action="like", task_id=task.id, controls=controls)

    assert _EngageTool.sent == ["like:hello"]
