"""One approved decision packet runs once; one delivery is released once.

The execution is claimed in one database statement before any work. A second
attempt, in a row or at the same moment, is refused. A run that fails or
stops after the claim stays claimed and says that a new card is needed.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.state.database import Database
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401

FOUNDER = Actor("dashboard")


def _projects(engine) -> int:
    return len(engine.projects.list_all())


def _ready(engine):
    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    approval_id, _ = _approve_packet(engine)
    return approval_id


def test_second_execution_in_a_row_is_refused(engine):
    approval_id = _ready(engine)
    report = engine.execute_decision_packet(approval_id, actor=FOUNDER)
    count = _projects(engine)
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_decision_packet(approval_id, actor=FOUNDER)
    assert _projects(engine) == count
    shown = engine.get_approval(approval_id)
    assert shown["payload"]["execution_outcome"]["status"] == "completed"
    assert shown["payload"]["execution_outcome"]["delivery_approval_id"] == report["delivery_approval_id"]
    assert shown["execution_state"].startswith("executed once")


def test_two_executions_at_the_same_time_run_once(engine, monkeypatch):
    approval_id = _ready(engine)
    runs: list[str] = []

    def slow_run(self, aid, request, packet):
        runs.append(aid)
        time.sleep(0.3)
        return {"project_id": "p-example", "delivery_approval_id": None}

    monkeypatch.setattr(KompanyEngine, "_run_claimed_packet", slow_run)
    outcomes: list[str] = []

    def attempt():
        try:
            engine.execute_decision_packet(approval_id, actor=FOUNDER)
            outcomes.append("ran")
        except ValueError:
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(outcomes) == ["ran", "refused"]
    assert runs == [approval_id]


def test_claim_holds_across_two_database_connections(engine, tmp_path):
    approval_id = _ready(engine)
    wins: list[bool] = []
    barrier = threading.Barrier(2)

    def claim():
        other = SimpleNamespace(db=Database(engine.settings.data_dir))
        barrier.wait()
        wins.append(KompanyEngine._claim_once(other, approval_id, "execution_claimed_at", "example"))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(wins) == [False, True]


def test_failure_in_the_middle_keeps_the_claim(engine, monkeypatch):
    approval_id = _ready(engine)
    from kompany.core import runner

    def broken(self, project_id):
        raise RuntimeError("example failure in the middle")

    monkeypatch.setattr(runner.ProjectRunner, "run", broken)
    with pytest.raises(RuntimeError):
        engine.execute_decision_packet(approval_id, actor=FOUNDER)
    monkeypatch.undo()
    _wire_packet_execution(engine)
    count = _projects(engine)
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_decision_packet(approval_id, actor=FOUNDER)
    assert _projects(engine) == count
    shown = engine.get_approval(approval_id)
    assert shown["payload"]["execution_outcome"]["status"] == "failed"
    assert "new card" in shown["execution_state"]


def test_a_run_that_stopped_after_the_claim_does_not_run_again(engine):
    approval_id = _ready(engine)
    # The process died right after claiming: no outcome was written.
    assert engine._claim_once(approval_id, "execution_claimed_at", "dashboard")
    count = _projects(engine)
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_decision_packet(approval_id, actor=FOUNDER)
    assert _projects(engine) == count
    assert "no result" in engine.get_approval(approval_id)["execution_state"]


def _delivery(engine):
    approval_id = _ready(engine)
    report = engine.execute_decision_packet(approval_id, actor=FOUNDER)
    delivery_id = report["delivery_approval_id"]
    engine.approve_request(delivery_id, actor=FOUNDER)
    return delivery_id


def test_release_twice_in_a_row_releases_once(engine):
    delivery_id = _delivery(engine)
    first = engine.release_delivery(delivery_id, actor=FOUNDER)
    second = engine.release_delivery(delivery_id, actor=FOUNDER)
    assert first["status"] == "delivered"
    assert second["status"] == "already_delivered"
    rows = engine.db.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE event_type = 'governed_execution.released'"
    ).fetchone()
    assert rows["n"] == 1


def test_two_releases_at_the_same_time_release_once(engine, monkeypatch):
    delivery_id = _delivery(engine)
    original = engine.projects.update_status

    def slow_update(*a, **k):
        time.sleep(0.3)
        return original(*a, **k)

    monkeypatch.setattr(engine.projects, "update_status", slow_update)
    outcomes: list[str] = []

    def attempt():
        try:
            outcomes.append(engine.release_delivery(delivery_id, actor=FOUNDER)["status"])
        except ValueError:
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert outcomes.count("delivered") == 1
    rows = engine.db.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE event_type = 'governed_execution.released'"
    ).fetchone()
    assert rows["n"] == 1
