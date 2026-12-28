"""Cancel, snooze and revision change a card only from the state they read.

Two real processes: one cancels, snoozes or asks for a revision while the
other approves the same card in between. The card's final state always
matches its audit rows, and a card that was approved is never declined.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from tests import process_race, race_workers
from tests.approval_cards import audit_rows, file_card


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


EVENTS = {"cancel": "approval.cancelled", "snooze": "approval.snoozed", "revision": "approval.revision_requested"}


@pytest.mark.parametrize("op", ["cancel", "snooze", "revision"])
def test_a_status_change_racing_an_approval_stays_consistent(engine, op):
    aid = file_card(engine, "directive_execution")
    read_done = process_race.CTX.Event()
    go_on = process_race.CTX.Event()
    results = process_race.run(
        (race_workers.slow_status_change, (op, aid, read_done, go_on)),
        (race_workers.approve_after, (aid, read_done, go_on)),
    )
    assert len(results) == 2, results
    card = engine.approvals.get(aid)
    approved = [d for d in audit_rows(engine, "approval.approved") if d.get("approval_id") == aid]
    if approved:
        assert card.status.value == "approved", (card.status, results)
    else:
        assert card.status.value != "approved", results


@pytest.mark.parametrize("op", ["cancel", "snooze", "revision"])
def test_an_approved_card_cannot_be_cancelled_snoozed_or_revised(engine, op, monkeypatch):
    from kompany.core import approval_effects

    declined: list[str] = []
    monkeypatch.setattr(approval_effects, "apply_post_reject_effect",
                        lambda eng, req: declined.append(req.id) or {"status": "declined"})
    aid = file_card(engine, "project_envelope_topup")
    engine.db.execute("UPDATE approval_requests SET payload = '{}' WHERE id = ?", (aid,))
    engine.db.commit()
    engine.approve_request(aid, actor=Actor("dashboard"))
    with pytest.raises(ValueError):
        if op == "cancel":
            engine.cancel_approval(aid, reason="example")
        elif op == "snooze":
            engine.snooze_approval(aid, minutes=30)
        else:
            engine.request_approval_revision(aid, counter="Example counter-proposal (made-up)")
    assert engine.approvals.get(aid).status.value == "approved"
    assert declined == []


@pytest.mark.parametrize("op", ["cancel", "snooze", "revision"])
def test_a_failed_audit_write_leaves_the_card_unchanged(engine, op, monkeypatch):
    aid = file_card(engine, "directive_execution")
    original = engine.audit.record

    def failing(event_type, *a, **k):
        if event_type == EVENTS[op]:
            raise RuntimeError("example write failure")
        return original(event_type, *a, **k)

    monkeypatch.setattr(engine.audit, "record", failing)
    with pytest.raises(RuntimeError):
        if op == "cancel":
            engine.cancel_approval(aid, reason="example")
        elif op == "snooze":
            engine.snooze_approval(aid, minutes=30)
        else:
            engine.request_approval_revision(aid, counter="Example counter-proposal (made-up)")
    assert engine.approvals.get(aid).status.value == "pending"
