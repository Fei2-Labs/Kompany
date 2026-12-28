"""Read-only list of packets already executed and deliveries already released.

Used before going back to an older version, which does not know the
run-once claim. Evidence comes from the card, the audit log and the project
plan; the database is opened read-only.
"""

from __future__ import annotations

import hashlib
import json

from typer.testing import CliRunner

from kompany.core.approval_identity import Actor
from kompany.core.executed_approvals import list_executed
from kompany.interfaces.cli import app
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401

FOUNDER = Actor("dashboard")


def _db(engine):
    return engine.settings.data_dir / "kompany.db"


def _digest(path) -> str:
    engine_files = [path, path.with_name(path.name + "-wal")]
    h = hashlib.sha256()
    for f in engine_files:
        if f.exists():
            h.update(f.read_bytes())
    return h.hexdigest()


def _setup(engine):
    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    executed, _ = _approve_packet(engine, raw_input="Example packet one")
    report = engine.execute_decision_packet(executed, actor=FOUNDER)
    delivery = report["delivery_approval_id"]
    engine.approve_request(delivery, actor=FOUNDER)
    engine.release_delivery(delivery, actor=FOUNDER)
    waiting, _ = _approve_packet(engine, raw_input="Example packet two")
    # A packet executed before the update: no claim on the card, only the
    # audit row that execution has always written.
    old, _ = _approve_packet(engine, raw_input="Example packet three")
    engine.audit.record("governed_execution.materialized", "Materialized project from approved decision packet",
                        detail={"approval_id": old, "project_id": "p-example-old", "packet_id": "pk", "task_count": 1})
    return executed, delivery, waiting, old


def test_lists_executed_packets_and_released_deliveries(engine):
    executed, delivery, waiting, old = _setup(engine)
    data = list_executed(_db(engine))
    packets = {r["id"]: r for r in data["packets"]}
    assert set(packets) == {executed, old}
    assert packets[executed]["outcome"] == "completed"
    assert "claim" in packets[executed]["evidence"] and "audit" in packets[executed]["evidence"]
    assert packets[executed]["title"] and packets[executed]["executed_at"]
    assert packets[old]["evidence"] == ["audit"]
    assert packets[old]["outcome"].startswith("unknown")
    assert waiting not in packets
    assert [r["id"] for r in data["deliveries"]] == [delivery]
    assert data["deliveries"][0]["outcome"] == "released"


def test_listing_changes_nothing(engine):
    _setup(engine)
    engine.db.execute("PRAGMA wal_checkpoint(FULL)")
    before = _digest(_db(engine))
    list_executed(_db(engine))
    assert _digest(_db(engine)) == before


def test_command_prints_the_list_as_json(engine):
    executed, delivery, _, old = _setup(engine)
    result = CliRunner().invoke(app, ["approval", "executed", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert {r["id"] for r in data["packets"]} == {executed, old}
    assert [r["id"] for r in data["deliveries"]] == [delivery]
