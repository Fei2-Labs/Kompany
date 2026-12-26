"""A tool policy change is judged against the policy it actually replaces.

Two real processes: one tightens a permissive policy from the dashboard while
an MCP caller sets the permissive values from an old read. The MCP change is
either refused as a loosening or comes first and is then tightened; the end
state is never the permissive one, and the audit row says what happened.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from tests import process_race, race_workers
from tests.approval_cards import audit_rows


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def test_a_stale_read_cannot_undo_a_tightening(engine):
    engine.set_tool_policy("cmo", "email.send", True, requires_approval=False, actor=Actor("dashboard"))
    read_done = process_race.CTX.Event()
    go_on = process_race.CTX.Event()
    results = process_race.run(
        (race_workers.slow_policy_change, ("mcp", True, False, read_done, go_on)),
        (race_workers.policy_change, ("dashboard", True, True, read_done, go_on)),
    )
    assert len(results) == 2, results
    policy = engine.tool_authorization.get("cmo", "email.send")
    assert policy.requires_approval is True, results
    updates = audit_rows(engine, "tool_authorization.policy_updated")
    mcp_rows = [d for d in updates if d["actor"]["entrance"] == "mcp"]
    for row in mcp_rows:
        # An MCP write that went through must have seen the permissive state.
        assert row["before"] == {"allowed": True, "requires_approval": False}


def test_before_and_after_are_stored_with_the_change(engine, monkeypatch):
    original = engine.audit.record

    def failing(event_type, *a, **k):
        if event_type == "tool_authorization.policy_updated":
            raise RuntimeError("example write failure")
        return original(event_type, *a, **k)

    monkeypatch.setattr(engine.audit, "record", failing)
    with pytest.raises(RuntimeError):
        engine.set_tool_policy("cmo", "email.send", True, requires_approval=True, actor=Actor("dashboard"))
    assert engine.tool_authorization.get("cmo", "email.send") is None
