"""Blocked cycle slots close once a later slot of the same cycle completed."""

from __future__ import annotations

import json

import pytest

from kompany.core.harness_execution.superseded import close_superseded_slots
from kompany.state.models import Project, ProjectType, Task, TaskStatus
from tests.test_ticker import _make

OUTAGE = (
    "retry_exhausted: run failed 3 times (error: InternalServerError: "
    "Error code: 503 - Service temporarily unavailable)"
)


def _project(engine, name="Growth"):
    return engine.projects.create(Project(name=name, type=ProjectType.STRATEGIC, plan={}))


def _slot(engine, project, slot, status, reason=None, role="growth", title=None):
    task = engine.projects.create_task(Task(
        project_id=project.id,
        title=title or f"Soul cycle: {role} daily growth cycle [slot:{slot}]",
        assigned_agent=role,
    ))
    engine.projects.update_task_status_raw(
        task.id, status, result={"cycle_prompt": "p"}, reason=reason
    )
    return task.id


def _status(engine, task_id):
    return engine.projects.get_task(task_id).status


def test_tick_closes_replaced_slots_and_audits_each(tmp_path):
    engine, _, _, ticker = _make(tmp_path)
    project = _project(engine)
    old = [
        _slot(engine, project, "2026-12-03T18", "blocked", OUTAGE),
        _slot(engine, project, "2026-12-04T13:43", "blocked", OUTAGE),
    ]
    _slot(engine, project, "2026-12-05T09", "completed")
    newest = _slot(engine, project, "2026-12-09T14:49", "completed")

    actions = ticker.tick_once()["actions"]

    assert [a for a in actions if a.startswith("slot_superseded:")] == [
        f"slot_superseded:{t}" for t in old
    ]
    for task_id in old:
        row = engine.projects.get_task(task_id)
        assert row.status == TaskStatus.CANCELLED
        assert row.block_reason == f"superseded by {newest}"
        assert row.result["outcome"] == "superseded"
        assert row.result["cycle_prompt"] == "p"
    audit = [
        json.loads(e["detail"]) for e in engine.audit.recent(limit=50)
        if e["event_type"] == "task.superseded"
    ]
    assert sorted(d["task_id"] for d in audit) == sorted(old)
    assert all("503" in d["previous_reason"] for d in audit)

    # A second pass finds nothing.
    assert close_superseded_slots(engine) == []


@pytest.mark.parametrize("reason", [
    "retry_exhausted: run failed 3 times (error: Error code: 401 - invalid api key)",
    "retry_exhausted: run failed 3 times (error: unknown tool x.post)",
    "retry_exhausted: run failed 3 times (error: 503 but policy denied)",
    "turn_cap: turn cap 40 reached; the last call timed out",
    None,
])
def test_failures_a_person_must_see_stay_blocked(tmp_path, reason):
    engine, *_ = _make(tmp_path)
    project = _project(engine)
    old = _slot(engine, project, "2026-12-03T18", "blocked", reason)
    _slot(engine, project, "2026-12-04T18", "completed")
    assert close_superseded_slots(engine) == []
    assert _status(engine, old) == TaskStatus.BLOCKED


def test_slot_without_a_later_completed_run_stays_blocked(tmp_path):
    engine, *_ = _make(tmp_path)
    project = _project(engine)
    _slot(engine, project, "2026-12-02T18", "completed")  # earlier
    old = _slot(engine, project, "2026-12-03T18", "blocked", OUTAGE)
    _slot(engine, project, "2026-12-04T18", "failed")
    _slot(engine, project, "2026-12-04T18", "completed", role="other_role")
    _slot(engine, _project(engine, "Second"), "2026-12-04T18", "completed")
    assert close_superseded_slots(engine) == []
    assert _status(engine, old) == TaskStatus.BLOCKED


def test_one_off_task_and_slot_without_a_time_stay_blocked(tmp_path):
    engine, *_ = _make(tmp_path)
    project = _project(engine)
    kept = [
        _slot(engine, project, "", "blocked", OUTAGE, title="Write the launch post"),
        _slot(engine, project, "", "blocked", OUTAGE, title="Soul cycle: growth daily growth cycle"),
    ]
    _slot(engine, project, "2026-12-04T18", "completed")
    assert close_superseded_slots(engine) == []
    assert [_status(engine, t) for t in kept] == [TaskStatus.BLOCKED] * 2
