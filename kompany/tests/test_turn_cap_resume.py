"""Turn-capped packet tasks stay resumable and can get more turns (issue #128)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kompany.core.engine import KompanyEngine
from kompany.core.engine_parts.packet_plan import _clean_plan, _DirectivePlan
from kompany.core.harness import HarnessResult
from kompany.core.harness_execution import execute_harness_task
from kompany.core.runner_parts._models import ProjectRunResult
from kompany.interfaces import api
from kompany.state.models import PlannedTask, Project, ProjectType, Task, TaskStatus

from tests.test_harness_execution import FakeEngine, FakeRunner

PLAN = [
    {"title": "Research candidates", "assigned_agent": "analyst", "deliverable": ""},
    {"title": "Write the report", "assigned_agent": "writer", "deliverable": "REPORT.md"},
]


def _packet_project(engine) -> Project:
    packet = {"raw_input": "Write REPORT.md", "execution_plan": {"tasks": PLAN}}
    return engine.projects.create(
        Project(name="Packet", type=ProjectType.STRATEGIC, plan={"packet": packet})
    )


def _capped(**kwargs) -> HarnessResult:
    return HarnessResult(
        final_text="", session_id="s-cap", exit_status="error_max_turns",
        error="turn cap 30 reached without done=true", **kwargs,
    )


def _run(engine, project, task, runner) -> ProjectRunResult:
    result = ProjectRunResult(project_id=project.id)
    execute_harness_task(engine, runner, task, project, result)
    return result


def _status(task) -> str:
    return getattr(task.status, "value", task.status)


def test_capped_task_with_only_scratch_files_is_blocked_not_delivered(tmp_path):
    engine = FakeEngine(tmp_path)
    project = _packet_project(engine)
    task = engine.projects.create_task(
        Task(project_id=project.id, title="Research candidates", assigned_agent="analyst")
    )
    runner = FakeRunner(result=_capped(files_changed=["inspect.py", "tail.py"]))

    result = _run(engine, project, task, runner)

    row = engine.projects.get_task(task.id)
    assert _status(row) == "blocked"
    assert row.block_reason.startswith("turn_cap: turn cap 30 reached")
    assert f"task-retry {task.id} --max-turns" in row.block_reason
    assert row.result["exit_status"] == "error_max_turns"
    assert row.result["files_changed"] == ["inspect.py", "tail.py"]
    assert row.harness_session_id == "s-cap"
    assert result.tasks_completed == 0 and result.tasks_failed == 0
    events = [e["event_type"] for e in engine.audit.recent(limit=20)]
    assert "task.turn_capped" in events and "task.completed" not in events


def test_capped_task_that_wrote_its_deliverable_still_counts(tmp_path):
    engine = FakeEngine(tmp_path)
    project = _packet_project(engine)
    task = engine.projects.create_task(
        Task(project_id=project.id, title="Write the report", assigned_agent="writer")
    )

    class _WritingRunner(FakeRunner):
        """Writes the deliverable during the run, as a real session does."""

        def start(self, prompt, workspace, caps, on_event=None):
            (workspace / "REPORT.md").write_text("# Report\n")
            return super().start(prompt, workspace, caps, on_event)

    _run(engine, project, task, _WritingRunner(result=_capped(files_changed=["REPORT.md"])))

    assert engine.projects.get_task(task.id).status == TaskStatus.DELIVERED


def test_capped_writer_without_the_deliverable_is_blocked(tmp_path):
    engine = FakeEngine(tmp_path)
    project = _packet_project(engine)
    task = engine.projects.create_task(
        Task(project_id=project.id, title="Write the report", assigned_agent="writer")
    )

    _run(engine, project, task, FakeRunner(result=_capped(files_changed=["notes.txt"])))

    assert _status(engine.projects.get_task(task.id)) == "blocked"


def test_retry_resumes_the_saved_session_with_the_new_turn_cap(tmp_path):
    engine = FakeEngine(tmp_path)
    project = _packet_project(engine)
    task = engine.projects.create_task(
        Task(project_id=project.id, title="Research candidates", assigned_agent="analyst")
    )
    runner = FakeRunner(result=_capped(files_changed=["inspect.py"]))
    _run(engine, project, task, runner)
    assert runner.start_calls[0]["caps"].max_turns == 30

    engine.projects.set_task_max_turns(task.id, 80)
    engine.projects.requeue_task(task.id, reason="retry requested", reset_retries=True)
    runner.result = HarnessResult(
        final_text="done", session_id="s-cap", exit_status="success",
        files_changed=["candidates.md"],
    )
    _run(engine, project, engine.projects.get_task(task.id), runner)

    assert len(runner.start_calls) == 1
    assert runner.resume_calls[0]["session_id"] == "s-cap"
    assert runner.resume_calls[0]["caps"].max_turns == 80
    assert engine.projects.get_task(task.id).status == TaskStatus.COMPLETED


def test_plan_turns_are_kept_within_bounds():
    plan = _clean_plan(_DirectivePlan(tasks=[
        PlannedTask(title="Deep research", assigned_agent="researcher", max_turns=500),
        PlannedTask(title="Tiny", assigned_agent="writer", max_turns=2),
        PlannedTask(title="Default", assigned_agent="writer"),
    ]))
    assert [t.max_turns for t in plan.tasks] == [60, 10, None]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    engine = KompanyEngine()
    monkeypatch.setattr(api, "_engine", engine)
    engine.projects.create(
        Project(id="p1", name="P", type=ProjectType.OPERATIONAL, assigned_agents=["coo"])
    )

    def add(task_id: str, status: TaskStatus, result: dict | None = None) -> None:
        engine.projects.create_task(
            Task(id=task_id, project_id="p1", title=task_id, assigned_agent="coo")
        )
        engine.projects.update_task_status(task_id, status, result=result)

    add("capped", TaskStatus.DELIVERED, {"exit_status": "error_max_turns"})
    add("shipped", TaskStatus.DELIVERED, {"exit_status": "success"})
    engine.projects.set_task_harness_session("capped", "s-1", "native")
    return TestClient(api.app), engine


def test_task_retry_accepts_a_capped_delivered_task_and_raises_turns(world):
    client, engine = world

    response = client.post("/tasks/capped/retry", json={"max_turns": 90})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending" and body["previous_status"] == "delivered"
    assert body["max_turns"] == 90 and body["resumes_session"] is True
    row = engine.projects.get_task("capped")
    assert row.status == TaskStatus.PENDING and row.max_turns == 90
    assert row.harness_session_id == "s-1"


def test_task_retry_still_refuses_a_real_delivery_and_bad_turns(world):
    client, engine = world

    refused = client.post("/tasks/shipped/retry")
    assert refused.status_code == 409 and "stopped at the turn cap" in refused.json()["detail"]
    assert client.post("/tasks/capped/retry", json={"max_turns": 0}).status_code == 422
    assert client.post("/tasks/capped/retry", json={"max_turns": 5000}).status_code == 422
    # A rejected request must not change the task.
    row = engine.projects.get_task("capped")
    assert row.status == TaskStatus.DELIVERED and row.max_turns is None


def test_resume_project_reports_when_nothing_was_eligible(world):
    _, engine = world

    result = engine.resume_project("p1")

    assert result["status"] == "nothing_to_run"
    assert result["eligible_tasks"] == 0 and result["tasks_completed"] == 0
    assert result["needs_retry"] == [
        {"task_id": "capped", "title": "capped", "status": "delivered"}
    ]
    assert "task-retry" in result["hint"]
