"""Payload updates merge in the database: no writer drops a claim marker.

A second process updates the same card's payload from an old copy while the
packet's execution is claimed in between; the claim must survive.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from tests import process_race, race_workers
from tests.approval_cards import file_card


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def _approved_packet(engine):
    aid = file_card(engine, "decision_chain_execution")
    engine.approve_request(aid, actor=Actor("dashboard"))
    return aid


def test_payload_update_from_an_old_copy_keeps_the_claim(engine):
    aid = _approved_packet(engine)
    read_done = process_race.CTX.Event()
    claim_done = process_race.CTX.Event()
    results = process_race.run(
        (race_workers.slow_payload_update, (aid, read_done, claim_done)),
        (race_workers.claim_after, (aid, read_done, claim_done)),
    )
    assert ("claimed", True) in results, results
    payload = engine.approvals.get(aid).payload
    assert payload.get("execution_claimed_at"), payload
    assert payload.get("example_note") == "from the other process"


def test_payload_updates_cannot_set_claim_markers(engine):
    aid = _approved_packet(engine)
    for key in ("execution_claimed_at", "execution_claimed_by", "release_claimed_at", "release_claimed_by"):
        with pytest.raises(ValueError):
            engine.approvals.update_payload(aid, {key: "example"})
    assert "execution_claimed_at" not in engine.approvals.get(aid).payload


def test_payload_update_merges_top_level_keys(engine):
    aid = _approved_packet(engine)
    engine.approvals.update_payload(aid, {"a": {"x": 1}, "b": 2})
    engine.approvals.update_payload(aid, {"a": {"y": 3}})
    payload = engine.approvals.get(aid).payload
    assert payload["a"] == {"y": 3} and payload["b"] == 2 and payload["example"] is True
