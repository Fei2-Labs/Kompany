"""An approval, its identity and its audit row are stored together or not at all.

A card never becomes approved without the record of who approved it, and a
second caller on an already approved card does not get recorded as a second
approver. Two real processes race for the same card.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from tests import process_race, race_workers
from tests.approval_cards import audit_rows, file_card, status


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def _approved_rows(engine, aid):
    return [d for d in audit_rows(engine, "approval.approved") if d.get("approval_id") == aid]


def test_a_failed_audit_write_leaves_the_card_pending(engine, monkeypatch):
    aid = file_card(engine, "directive_execution")
    original = engine.audit.record

    def failing(event_type, *a, **k):
        if event_type == "approval.approved":
            raise RuntimeError("example write failure")
        return original(event_type, *a, **k)

    monkeypatch.setattr(engine.audit, "record", failing)
    with pytest.raises(RuntimeError):
        engine.approve_request(aid, actor=Actor("cli", delegate="cfo", owner_words="Yes. (made-up)"))
    card = engine.approvals.get(aid)
    assert card.status.value == "pending"
    assert "approval_identity" not in (card.payload or {})


def test_second_approval_of_an_approved_card_adds_no_approver(engine):
    aid = file_card(engine, "directive_execution")
    engine.approve_request(aid, actor=Actor("dashboard"))
    engine.approve_request(aid, actor=Actor("cli", delegate="cfo", owner_words="Yes. (made-up)"))
    card = engine.approvals.get(aid)
    assert card.resolved_by == "dashboard"
    assert "approval_identity" not in (card.payload or {})
    rows = _approved_rows(engine, aid)
    assert len(rows) == 1 and rows[0]["entrance"] == "dashboard"
    retries = [d for d in audit_rows(engine, "approval.effect_retried") if d.get("approval_id") == aid]
    assert retries and retries[0]["by"] == "cfo"


def test_two_processes_approving_at_once_leave_one_consistent_record(engine):
    aid = file_card(engine, "directive_execution")
    start = process_race.CTX.Event()
    start.set()  # both processes go as soon as their engine is open
    results = process_race.run(
        (race_workers.approve, (aid, "dashboard", None, start)),
        (race_workers.approve, (aid, "cli", "cfo", start)),
        timeout=60,
    )
    assert len(results) == 2, results
    card = engine.approvals.get(aid)
    rows = _approved_rows(engine, aid)
    assert len(rows) == 1, rows
    winner = rows[0].get("by") or rows[0]["entrance"]
    assert card.resolved_by == winner
    identity = (card.payload or {}).get("approval_identity")
    assert (identity is not None) == (winner == "cfo")


def test_reject_and_its_audit_row_are_stored_together(engine, monkeypatch):
    aid = file_card(engine, "directive_execution")
    original = engine.audit.record

    def failing(event_type, *a, **k):
        if event_type == "approval.rejected":
            raise RuntimeError("example write failure")
        return original(event_type, *a, **k)

    monkeypatch.setattr(engine.audit, "record", failing)
    with pytest.raises(RuntimeError):
        engine.reject_request(aid, actor=Actor("dashboard"), reason="no")
    assert status(engine, aid) == "pending"
