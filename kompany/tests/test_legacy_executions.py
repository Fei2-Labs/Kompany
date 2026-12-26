"""Packets approved and executed before the run-once claim do not run again.

At start the engine marks every approved packet that has evidence of an
earlier execution (audit row or project plan). A packet whose history does
not reach back far enough to tell needs a new approval; nothing is guessed.
"""

from __future__ import annotations

import json

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.state.models import ApprovalRequest
from tests.approval_cards import audit_rows
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401


def _legacy_card(e, summary, resolved_at=None):
    card = e.approvals.create(ApprovalRequest(
        action_type="decision_chain_execution", summary=summary,
        payload={"example": True}, requested_by="ceo",
    ))
    e.db.execute(
        "UPDATE approval_requests SET status='approved', resolved_by='master', "
        "resolved_at=COALESCE(?, datetime('now')) WHERE id=?",
        (resolved_at, card.id),
    )
    e.db.commit()
    return card.id


def _materialized(e, aid, project_id="p-example"):
    e.audit.record("governed_execution.materialized", "Materialized project from approved decision packet",
                   detail={"approval_id": aid, "project_id": project_id, "packet_id": "pk", "task_count": 1})


def test_a_packet_executed_before_the_update_is_refused(engine):  # noqa: F811
    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    aid, _ = _approve_packet(engine)
    _materialized(engine, aid)
    before = len(engine.projects.list_all())
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_decision_packet(aid, actor=Actor("dashboard"))
    assert len(engine.projects.list_all()) == before


@pytest.fixture
def plain(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def test_start_marks_executed_packets_and_leaves_unrun_ones(plain):
    ran = _legacy_card(plain, "ran before the update")
    _materialized(plain, ran)
    by_project = _legacy_card(plain, "ran, only the project tells")
    plain.db.execute(
        "INSERT INTO projects (id, name, type, status, plan, created_at) VALUES (?, ?, 'revenue', 'active', ?, datetime('now'))",
        ("p-example-2", "Example project", json.dumps({"packet": {"approval_id": by_project}})),
    )
    plain.db.commit()
    unrun = _legacy_card(plain, "approved, never ran")

    again = KompanyEngine()
    for aid in (ran, by_project):
        payload = again.approvals.get(aid).payload
        assert payload["execution_claimed_by"] == "before-update", aid
        assert payload["execution_outcome"]["status"] == "started or executed before the upgrade"
    assert "execution_claimed_at" not in again.approvals.get(unrun).payload
    marked = audit_rows(again, "governed_execution.legacy_marked")
    assert len(marked) == 1 and set(marked[0]["executed"]) == {ran, by_project}

    KompanyEngine()  # a second start changes nothing
    assert len(audit_rows(again, "governed_execution.legacy_marked")) == 1


def test_a_packet_older_than_the_history_needs_a_new_approval(plain):
    old = _legacy_card(plain, "approved before any recorded history", resolved_at="2001-01-01 00:00:00")
    again = KompanyEngine()
    payload = again.approvals.get(old).payload
    assert payload["execution_outcome"]["status"] == "unknown"
    assert "new approval" in again.get_approval(old)["execution_state"]
    with pytest.raises(ValueError):
        again.execute_decision_packet(old, actor=Actor("dashboard"))


def _packet_card(e, packet_id, summary):
    card = e.approvals.create(ApprovalRequest(
        action_type="decision_chain_execution", summary=summary,
        payload={"packet": {"id": packet_id}}, requested_by="ceo",
    ))
    e.db.execute(
        "UPDATE approval_requests SET status='approved', resolved_by='master', resolved_at=datetime('now') WHERE id=?",
        (card.id,),
    )
    e.db.commit()
    return card.id


def _old_project(e, packet_id, project_id="p-old"):
    # Projects from before the card id was written name only the packet.
    e.db.execute(
        "INSERT INTO projects (id, name, type, status, plan) VALUES (?, 'Old example', 'revenue', 'active', ?)",
        (project_id, json.dumps({"packet": {"id": packet_id}})),
    )
    e.db.commit()


def test_an_old_project_without_card_id_and_audit_row_is_unclear(plain):
    from kompany.core.executed_approvals import list_executed

    aid = _packet_card(plain, "pk-example-1", "old packet, project names only the packet")
    _old_project(plain, "pk-example-1")
    again = KompanyEngine()
    payload = again.approvals.get(aid).payload
    assert payload["execution_outcome"]["status"] == "unknown"
    assert "look at the project first" in again.get_approval(aid)["execution_state"]
    with pytest.raises(ValueError):
        again.execute_decision_packet(aid, actor=Actor("dashboard"))
    listed = {r["id"]: r for r in list_executed(again.settings.data_dir / "kompany.db")["packets"]}
    assert listed[aid]["outcome"].startswith("unclear")


def test_a_revised_copy_with_the_same_packet_is_never_marked_executed(plain):
    old = _packet_card(plain, "pk-example-2", "first version")
    new = _packet_card(plain, "pk-example-2", "[Revised] first version")
    _old_project(plain, "pk-example-2", "p-old-2")
    again = KompanyEngine()
    for aid in (old, new):
        status = again.approvals.get(aid).payload["execution_outcome"]["status"]
        assert status == "unknown", (aid, status)


def test_a_card_that_could_not_be_checked_does_not_run(engine, monkeypatch):  # noqa: F811
    from kompany.core import executed_approvals

    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    aid, _ = _approve_packet(engine)

    def broken(*a, **k):
        raise RuntimeError("example check failure")

    monkeypatch.setattr(executed_approvals, "mark_legacy_executions", broken)
    before = len(engine.projects.list_all())
    with pytest.raises(RuntimeError):
        engine.execute_decision_packet(aid, actor=Actor("dashboard"))
    assert len(engine.projects.list_all()) == before
    assert "execution_claimed_at" not in engine.approvals.get(aid).payload
