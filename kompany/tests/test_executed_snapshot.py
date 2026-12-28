"""The rollback list reads one consistent snapshot.

A write that lands while the list is being read must not show up half: either
the whole change is in the list or none of it.
"""

from __future__ import annotations

import json
import sqlite3

from kompany.core import executed_approvals
from kompany.core.executed_approvals import list_executed
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401


def test_a_write_during_the_read_is_not_mixed_in(engine, monkeypatch):  # noqa: F811
    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    db = engine.settings.data_dir / "kompany.db"
    original = executed_approvals._audit_by_approval
    state = {"done": False}

    def write_in_between(conn, event_type):
        rows = original(conn, event_type)
        if not state["done"]:
            state["done"] = True
            other = sqlite3.connect(db)
            other.execute(
                "INSERT INTO approval_requests (id, action_type, summary, payload, status, resolved_by, created_at, severity) "
                "VALUES ('late-1', 'decision_chain_execution', 'written meanwhile', '{}', 'approved', 'dashboard', datetime('now'), 'medium')"
            )
            other.execute(
                "INSERT INTO audit_log (event_type, action, detail) VALUES ('governed_execution.materialized', 'x', ?)",
                (json.dumps({"approval_id": "late-1", "project_id": "p-late"}),),
            )
            other.execute(
                "INSERT INTO projects (id, name, type, plan) VALUES ('p-late', 'Late', 'revenue', ?)",
                (json.dumps({"packet": {"approval_id": "late-1"}}),),
            )
            other.commit()
            other.close()
        return rows

    monkeypatch.setattr(executed_approvals, "_audit_by_approval", write_in_between)
    data = list_executed(db)
    late = [r for r in data["packets"] if r["id"] == "late-1"]
    assert late == [] or set(late[0]["evidence"]) == {"audit", "project"}


def test_the_command_says_to_stop_the_engine_first(engine):  # noqa: F811
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app

    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    result = CliRunner().invoke(app, ["approval", "executed"])
    assert "stop the engine" in result.output.lower(), result.output
