"""Money and the stamp that says it moved are stored together.

A process killed between the money and its stamp leaves neither: the retry
pays exactly once, and nothing is lost.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.state.models import ApprovalRequest, Project, ProjectType, Task
from tests import process_race, race_workers

FOUNDER = Actor("dashboard")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def _project_and_task(e):
    project = e.projects.create(Project(name="Example", type=ProjectType.REVENUE, plan={}))
    task = e.projects.create_task(Task(project_id=project.id, title="Example task", assigned_agent="builder",
                                       budget_cap_usd=1.0))
    return project, task


def test_envelope_top_up_after_a_kill_pays_once(engine):
    project, task = _project_and_task(engine)
    card = engine.approvals.create(ApprovalRequest(
        action_type="project_envelope_topup", summary="Example top-up",
        payload={"project_id": project.id, "task_id": task.id, "suggested_top_up_usd": 2.0},
        project_id=project.id, requested_by="builder",
    ))
    assert process_race.run_alone(race_workers.approve_and_die_at_stamp, card.id) == -9
    assert engine.projects.get(project.id).funded_amount == pytest.approx(0.0)
    assert not engine.approvals.get(card.id).payload.get("effect_applied")
    engine.approve_request(card.id, actor=FOUNDER)  # the retry
    assert engine.projects.get(project.id).funded_amount == pytest.approx(2.0)
    engine.approve_request(card.id, actor=FOUNDER)  # and again: nothing more
    assert engine.projects.get(project.id).funded_amount == pytest.approx(2.0)


def test_budget_increase_after_a_kill_raises_the_cap_once(engine):
    project, task = _project_and_task(engine)
    card = engine.approvals.create(ApprovalRequest(
        action_type="harness_budget_increase", summary="Example increase",
        payload={"project_id": project.id, "task_id": task.id, "cap_usd": 1.0, "proposed_increase_usd": 0.5},
        project_id=project.id, requested_by="builder",
    ))
    assert process_race.run_alone(race_workers.approve_and_die_at_stamp, card.id) == -9
    assert engine.projects.get_task(task.id).budget_cap_usd == pytest.approx(1.0)
    engine.approve_request(card.id, actor=FOUNDER)
    assert engine.projects.get_task(task.id).budget_cap_usd == pytest.approx(1.5)
    engine.approve_request(card.id, actor=FOUNDER)
    assert engine.projects.get_task(task.id).budget_cap_usd == pytest.approx(1.5)


def test_paid_expense_after_a_kill_is_booked_once(engine):
    project, _ = _project_and_task(engine)
    engine.fund_project(project.id, 10.0)
    aid = engine.request_paid_expense(project.id, 20.0, "example tools", "receipt-example")["approval_id"]
    rows_before = engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    assert process_race.run_alone(race_workers.approve_and_die_at_stamp, aid) == -9
    assert engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == rows_before
    engine.approve_request(aid, actor=FOUNDER)
    booked = engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    assert booked > rows_before
    engine.approve_request(aid, actor=FOUNDER)
    assert engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == booked
