"""The owner sees, in plain words, what happened to an execution or release.

States: running or stopped without a result (claimed), finished, failed and
unknown. A process killed between the claim and the work leaves a claim
without a result; it does not run again, and the views say to check the
results before starting new work.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from kompany.core.approval_identity import Actor
from kompany.interfaces.cli import app
from tests import process_race, race_workers
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401

FOUNDER = Actor("dashboard")


@pytest.fixture(autouse=True)
def _vault_ready_for_child_engines(engine):  # noqa: F811
    from kompany.state import vault_keyring as kr
    from cryptography.fernet import Fernet

    data_dir = Path(engine.settings.data_dir)
    if kr.load_keyring(data_dir) is None:
        key = Fernet.generate_key().decode()
        kr.save_keyring(data_dir, kr.new_ring(key, "generated"))
        kr.set_key_file(data_dir, key)
        kr.write_db_fingerprint(engine.db, key)
        engine.db.commit()


def _ready(e):
    e.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(e)
    aid, _ = _approve_packet(e)
    return aid


def test_a_process_killed_after_the_claim_leaves_a_claim_without_result(engine):  # noqa: F811
    import pytest

    aid = _ready(engine)
    code = process_race.run_alone(race_workers.execute_and_die, aid)
    assert code == -9
    payload = engine.approvals.get(aid).payload
    assert payload.get("execution_claimed_at") and "execution_outcome" not in payload
    with pytest.raises(ValueError, match="already executed"):
        engine.execute_decision_packet(aid, actor=FOUNDER)
    state = engine.get_approval(aid)["execution_state"]
    assert "no result" in state and "check" in state


def test_execution_states_in_plain_words(engine):  # noqa: F811
    from kompany.core.approval_identity import execution_state, release_state

    assert execution_state({}) is None
    assert "started" in execution_state({"execution_claimed_at": "t"})
    assert "finished" in execution_state({"execution_claimed_at": "t", "execution_outcome": {"status": "completed"}})
    assert "failed" in execution_state({"execution_claimed_at": "t", "execution_outcome": {"status": "failed"}})
    assert "unknown" in execution_state({"execution_claimed_at": "t", "execution_outcome": {"status": "unknown"}})
    assert release_state({}) is None
    assert "started" in release_state({"release_claimed_at": "t"})
    assert "released" in release_state({"release_claimed_at": "t", "released_at": "t2"})
    assert "failed" in release_state({"release_claimed_at": "t", "release_outcome": {"status": "failed"}})


def test_a_release_killed_after_the_claim_is_shown_as_stopped(engine):  # noqa: F811
    aid = _ready(engine)
    report = engine.execute_decision_packet(aid, actor=FOUNDER)
    delivery = report["delivery_approval_id"]
    engine.approve_request(delivery, actor=FOUNDER)
    code = process_race.run_alone(race_workers.release_and_die, delivery)
    assert code == -9
    shown = engine.get_approval(delivery)
    assert "no result" in shown["release_state"] and "check" in shown["release_state"]
    try:
        engine.release_delivery(delivery, actor=FOUNDER)
    except ValueError as exc:
        assert "no result" in str(exc) and "check" in str(exc)
    else:
        raise AssertionError("a second release went through")


def test_the_command_line_shows_both_states(engine):  # noqa: F811
    aid = _ready(engine)
    report = engine.execute_decision_packet(aid, actor=FOUNDER)
    result = CliRunner().invoke(app, ["approval", "show", aid])
    assert "Execution: finished" in result.output, result.output
    delivery = report["delivery_approval_id"]
    engine.approve_request(delivery, actor=FOUNDER)
    engine.release_delivery(delivery, actor=FOUNDER)
    result = CliRunner().invoke(app, ["approval", "show", delivery])
    assert "Release: released" in result.output, result.output
