"""A refused, cancelled or snoozed budget request must not start the task again.

Real engine on an empty data directory; only the harness runner is a fake.
"""

from __future__ import annotations

import pytest

import kompany.core.runner as runner_module
from kompany.core.engine import KompanyEngine
from kompany.core.harness import HarnessResult
from kompany.state.models import Project, ProjectType, Task, TaskStatus
from kompany.core.approval_identity import Actor


class OverCapRunner:
    """Every session spends more than the task's cap."""

    vehicle_name = "native"

    def __init__(self):
        self.runs = 0

    def start(self, *args, **kwargs):
        self.runs += 1
        return HarnessResult(
            final_text="part", session_id="s1", cost_usd=0.6, exit_status="budget_exceeded"
        )

    resume = start


@pytest.fixture
def setup(monkeypatch):
    runner = OverCapRunner()
    monkeypatch.setattr(runner_module, "select_runner", lambda *a, **k: runner)
    engine = KompanyEngine()
    # Only the step under test: the other tick steps would call a model.
    engine.ticker.actions = [("advance", engine.ticker._action_advance)]
    return engine, runner


def _project(engine, funded=50.0, titles=("Write page",)):
    project = engine.projects.create(
        Project(name="P", type=ProjectType.REVENUE, plan={}, funded_amount=funded)
    )
    tasks = [
        engine.projects.create_task(Task(
            project_id=project.id, title=title, assigned_agent="builder", budget_cap_usd=0.5,
        ))
        for title in titles
    ]
    return project, tasks


def _only_pending(engine):
    (request,) = engine.approvals.list_pending()
    return request


def _ticks(engine, count=3):
    for _ in range(count):
        engine.ticker.tick_once()


@pytest.mark.parametrize("answer", ["reject_request", "cancel_approval"])
def test_refused_increase_does_not_run_or_ask_again(setup, answer):
    engine, runner = setup
    project, (task,) = _project(engine)
    _ticks(engine, 1)
    assert runner.runs == 1
    extra = {"actor": Actor("dashboard")} if answer == "reject_request" else {}
    getattr(engine, answer)(_only_pending(engine).id, reason="no", **extra)

    _ticks(engine)

    assert runner.runs == 1
    assert engine.approvals.list_pending() == []
    assert engine.project_budget(project.id)["spent"] == pytest.approx(0.6)
    row = engine.projects.get_task(task.id)
    assert row.status == TaskStatus.BLOCKED
    assert row.block_reason.startswith("budget_declined: ")


def test_retry_after_a_refusal_runs_the_task_again(setup):
    engine, runner = setup
    _, (task,) = _project(engine)
    _ticks(engine, 1)
    engine.reject_request(_only_pending(engine).id, actor=Actor("dashboard"))
    engine.task_retry(task.id)
    _ticks(engine, 1)
    assert runner.runs == 2


def test_other_tasks_of_the_project_go_on(setup):
    engine, runner = setup
    _, (first, second) = _project(engine, titles=("First", "Second"))
    _ticks(engine, 1)
    engine.reject_request(_only_pending(engine).id, actor=Actor("dashboard"))
    _ticks(engine, 1)
    assert runner.runs == 2
    assert _only_pending(engine).payload["task_id"] == second.id
    assert engine.projects.get_task(first.id).status == TaskStatus.BLOCKED


def test_snoozed_increase_keeps_the_task_waiting(setup):
    engine, runner = setup
    _, (task,) = _project(engine)
    _ticks(engine, 1)
    engine.snooze_approval(_only_pending(engine).id, 60)
    _ticks(engine)
    assert runner.runs == 1
    assert engine.approvals.list_pending() == []
    assert engine.projects.get_task(task.id).status == TaskStatus.PENDING


@pytest.mark.parametrize("answer", ["reject_request", "cancel_approval"])
def test_refused_topup_waits_for_funding(setup, answer):
    engine, runner = setup
    project, _ = _project(engine, funded=0.0)
    _ticks(engine, 1)
    extra = {"actor": Actor("dashboard")} if answer == "reject_request" else {}
    getattr(engine, answer)(_only_pending(engine).id, **extra)

    _ticks(engine)
    assert engine.approvals.list_pending() == []
    assert runner.runs == 0

    engine.projects.add_funding(project.id, 5.0)
    _ticks(engine, 1)
    assert runner.runs == 1


def test_a_finished_task_is_not_blocked_by_a_late_refusal(setup):
    engine, _ = setup
    _, (task,) = _project(engine)
    _ticks(engine, 1)
    engine.projects.update_task_status(task.id, TaskStatus.COMPLETED, result={"output": "x"})
    engine.reject_request(_only_pending(engine).id, actor=Actor("dashboard"))
    assert engine.projects.get_task(task.id).status == TaskStatus.COMPLETED
