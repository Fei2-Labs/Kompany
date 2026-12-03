"""budget_gate: only a still-relevant budget approval parks its project."""

from __future__ import annotations

from kompany.core.budget_gate import (
    ACTION_BUDGET_INCREASE,
    ACTION_ENVELOPE_TOPUP,
    projects_awaiting_budget_approval,
)
from kompany.state.approvals import ApprovalRequests
from kompany.state.database import Database
from kompany.state.models import (
    ApprovalRequest,
    ApprovalStatus,
    Project,
    ProjectType,
    Task,
    TaskStatus,
)
from kompany.state.projects import Projects


class _Engine:
    def __init__(self, tmp_path):
        self.db = Database(tmp_path)
        self.projects = Projects(self.db)
        self.approvals = ApprovalRequests(self.db)


def _setup(tmp_path, task_status: TaskStatus):
    engine = _Engine(tmp_path)
    project = engine.projects.create(
        Project(name="LinkedIn", type=ProjectType.STRATEGIC, plan={})
    )
    task = engine.projects.create_task(
        Task(project_id=project.id, title="Soul cycle", assigned_agent="linkedin_growth")
    )
    engine.projects.update_task_status(task.id, task_status, result={})
    return engine, project, task


def _request(engine, project, action, task_id):
    return engine.approvals.create(ApprovalRequest(
        action_type=action,
        summary="budget",
        payload={"project_id": project.id, "task_id": task_id},
        project_id=project.id,
        requested_by="linkedin_growth",
        severity="high",
    ))


def test_increase_for_pending_task_blocks_project(tmp_path):
    engine, project, task = _setup(tmp_path, TaskStatus.PENDING)
    req = _request(engine, project, ACTION_BUDGET_INCREASE, task.id)
    assert projects_awaiting_budget_approval(engine) == {project.id}
    assert engine.approvals.get(req.id).status == ApprovalStatus.PENDING


def test_increase_for_finished_task_is_cancelled_and_does_not_block(tmp_path):
    engine, project, task = _setup(tmp_path, TaskStatus.DELIVERED)
    req = _request(engine, project, ACTION_BUDGET_INCREASE, task.id)
    assert projects_awaiting_budget_approval(engine) == set()
    row = engine.approvals.get(req.id)
    assert row.status == ApprovalStatus.CANCELLED
    assert "delivered" in (row.resolution_reason or "")


def test_increase_for_missing_task_is_cancelled(tmp_path):
    engine, project, _task = _setup(tmp_path, TaskStatus.PENDING)
    req = _request(engine, project, ACTION_BUDGET_INCREASE, "nope")
    assert projects_awaiting_budget_approval(engine) == set()
    assert engine.approvals.get(req.id).status == ApprovalStatus.CANCELLED


def test_envelope_topup_still_blocks_regardless_of_task(tmp_path):
    engine, project, task = _setup(tmp_path, TaskStatus.DELIVERED)
    _request(engine, project, ACTION_ENVELOPE_TOPUP, task.id)
    assert projects_awaiting_budget_approval(engine) == {project.id}
