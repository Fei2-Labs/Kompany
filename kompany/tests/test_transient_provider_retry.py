"""Issue #32: transient provider errors wait and retry outside the work budget.

A provider 503 must not burn the task's work-retry budget in minutes and park
a recurring soul cycle in Needs You. The classification is code; the clock is
faked so ``not_before`` is checked without waiting.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

import kompany.core.harness_execution.transient as transient
from kompany.core.harness.protocol import HarnessResult
from kompany.core.harness_execution import execute_harness_task
from kompany.core.runner import ProjectRunResult
from kompany.state.models import TaskStatus
from tests.test_harness_execution import FakeEngine, FakeRunner, _make_project, _make_task

ERROR_503 = "InternalServerError: Error code: 503 - Service temporarily unavailable"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 3, 17, 4, 54, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += timedelta(minutes=minutes)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(transient, "utc_now", c)
    return c


def _fail(engine, project, task, error=ERROR_503):
    runner = FakeRunner(result=HarnessResult(final_text="", exit_status="error", error=error))
    execute_harness_task(engine, runner, task, project, ProjectRunResult(project_id=project.id))
    return engine.projects.get_task(task.id)


def _runnable(engine, project):
    tasks = engine.projects.list_tasks(project.id)
    return [t.id for t in transient.runnable_pending(engine, project.id, tasks)]


@pytest.mark.parametrize("error, expected", [
    (ERROR_503, True),
    ("RateLimitError: Error code: 429 - rate limit", True),
    ("APIConnectionError: Connection reset by peer", True),
    ("upstream 502 Bad Gateway", True),
    ("Error code: 401 - invalid x-api-key", False),
    ("unknown tool linkedin.post", False),
    ("policy denied: outward action requires approval", False),
    ("Error code: 503 but authentication failed", False),
    ("", False),
])
def test_classification_is_code(error, expected):
    assert transient.is_transient_error(error) is expected


def test_503_requeues_with_not_before_and_keeps_work_budget(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project, title="Write the launch post")

    row = _fail(engine, project, task)
    assert row.status == TaskStatus.PENDING
    assert row.retry_count == 0
    state = engine.projects.transient_state(task.id)
    assert state["transient_attempts"] == 1
    assert datetime.fromisoformat(state["not_before"]) == clock.now + timedelta(minutes=1)

    # The ticker must not start it before not_before.
    assert _runnable(engine, project) == []
    clock.advance(0.5)
    assert _runnable(engine, project) == []
    clock.advance(0.6)
    assert _runnable(engine, project) == [task.id]


def test_three_503s_do_not_block_and_audit_each_attempt(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project, title="Write the launch post")

    waits = []
    for _ in range(3):
        row = _fail(engine, project, engine.projects.get_task(task.id))
        assert row.status == TaskStatus.PENDING and row.retry_count == 0
        waits.append(transient.TRANSIENT_BACKOFF_MINUTES[len(waits)])
        clock.advance(waits[-1])
    audit = [
        json.loads(r["detail"]) for r in engine.audit.recent(limit=50)
        if r["event_type"] == "task.transient_retry"
    ]
    assert sorted(d["wait_minutes"] for d in audit) == [1, 5, 15]
    assert {d["error_class"] for d in audit} == {"http_503"}


def _exhaust(engine, project, task, clock):
    row = None
    for wait in (*transient.TRANSIENT_BACKOFF_MINUTES, 0):
        row = _fail(engine, project, engine.projects.get_task(task.id))
        clock.advance(wait)
    return row


def test_soul_cycle_slot_past_window_is_skipped_not_needs_you(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(
        engine, project, assigned_agent="linkedin_growth",
        title="Soul cycle: linkedin_growth daily growth cycle [slot:2026-12-03T18]",
    )

    row = _exhaust(engine, project, task, clock)
    assert row.status == TaskStatus.CANCELLED
    assert row.block_reason.startswith("skipped: ")
    assert "next cycle slot" in row.block_reason
    assert row.retry_count == 0
    # Needs You lists blocked tasks only; a skipped slot is not one.
    blocked = [t for t in engine.projects.list_tasks(project.id) if t.status == TaskStatus.BLOCKED]
    assert blocked == []
    # The next slot is still filed: the scheduler only checks pending tasks
    # and the same slot token, and this slot is no longer pending.
    from kompany.core.ticker import _has_pending_cycle_task

    assert not _has_pending_cycle_task(
        engine, project.id, "linkedin_growth", cycle_slot="2026-12-04T13"
    )
    events = engine.health_events.list(status="open", kind="provider_outage")
    assert len(events) == 1


def test_one_off_task_past_window_blocks_with_outage_reason(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project, title="Write the launch post")

    row = _exhaust(engine, project, task, clock)
    assert row.status == TaskStatus.BLOCKED
    assert row.block_reason.startswith("provider_outage: ")
    assert "unavailable for 81 min" in row.block_reason
    assert "http_503" in row.block_reason
    assert row.retry_count == 0


def test_one_outage_event_for_many_tasks_resolved_on_recovery(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    a = _make_task(engine, project, title="Task A")
    b = _make_task(engine, project, title="Task B")
    _exhaust(engine, project, a, clock)
    _exhaust(engine, project, b, clock)
    assert len(engine.health_events.list(status="open", kind="provider_outage")) == 1

    c = _make_task(engine, project, title="Task C")
    runner = FakeRunner(result=HarnessResult(final_text="done", files_changed=["a.md"]))
    execute_harness_task(engine, runner, c, project, ProjectRunResult(project_id=project.id))
    assert engine.health_events.list(status="open", kind="provider_outage") == []


@pytest.mark.parametrize("error", [
    "Error code: 401 - invalid x-api-key",
    "unknown tool linkedin.post",
])
def test_deterministic_errors_keep_work_retry(tmp_path, clock, error):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project)

    row = _fail(engine, project, task, error=error)
    assert row.status == TaskStatus.PENDING
    assert row.retry_count == 1
    assert engine.projects.transient_state(task.id)["transient_attempts"] == 0
    assert _runnable(engine, project) == [task.id]


def test_founder_retry_clears_the_wait(tmp_path, clock):
    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project)
    _fail(engine, project, task)
    assert _runnable(engine, project) == []

    engine.projects.requeue_task(task.id, reason="founder retry", reset_retries=True)
    assert _runnable(engine, project) == [task.id]
    assert engine.projects.transient_state(task.id)["transient_attempts"] == 0
