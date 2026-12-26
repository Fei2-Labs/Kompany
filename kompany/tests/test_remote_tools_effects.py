"""Every tool of the read-only remote service changes nothing, checked by effect.

Each of the listed tools is called the way the remote service forwards it,
against a temporary engine with made-up data. The database rows, the files in
the data folder and the published events are compared before and after the
call. A tool counts as read-only only when nothing changed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from kompany.core.engine import KompanyEngine
from kompany.interfaces import mcp_http
from kompany.interfaces.mcp_dispatch import dispatch_tool
from kompany.state.models import ApprovalRequest, Project, ProjectType


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.projects.create(Project(id="p-example", name="Example project", type=ProjectType.REVENUE))
    card = e.approvals.create(ApprovalRequest(action_type="system_alert", summary="Example alert",
                                              payload={"source": "example"}, requested_by="system"))
    event = e.health_events.record(kind="glossary_drift_alert", detail={"note": "made-up"})
    session = e.channel.create_session()
    # Made-up rows so that every "show" tool finds what it is asked for.
    e.rebuild_episode("p-example")
    template_id = e.list_templates()[0]["id"]
    e.add_glossary_term("example-term", "A made-up term for this test.")
    update_id = e.self_update_proposals.create("Example instruction (made-up)")
    e.extensions.upsert({"id": "example-extension", "name": "Example", "version": "0.1.0",
                         "description": "made-up", "core_api": ">=0.1"},
                        artifact_hash="0" * 64, pkg_path=str(tmp_path / "example-extension"))
    evolution_id = e.artifact_proposals.create("soul", "cmo", "Example instruction (made-up)")
    # One doctor run first, so its own first-run bookkeeping is not counted
    # against the remote call.
    e.doctor()
    ids = {
        "project_id": "p-example",
        "approval_id": card.id,
        "event_id": event["id"] if isinstance(event, dict) else getattr(event, "id", "he-example"),
        "session_id": session.id,
        "agent_role": "cmo",
        "role": "cmo",
        "template_id": template_id,
        "term": "example-term",
        "proposal_id": None,
        "extension_id": "example-extension",
        "self_update_id": update_id,
        "evolution_id": evolution_id,
    }
    return e, ids


def _db_state(engine) -> dict:
    tables = [r["name"] for r in engine.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()]
    state = {}
    for t in tables:
        rows = engine.db.execute(f'SELECT * FROM "{t}"').fetchall()
        state[t] = sorted(json.dumps([row[k] for k in row.keys()], default=str) for row in rows)
    return state


def _files(data_dir: Path) -> dict:
    out = {}
    for p in sorted(data_dir.rglob("*")):
        if p.is_file() and not p.name.startswith("kompany.db"):
            out[str(p.relative_to(data_dir))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _args(tool, ids) -> dict:
    schema = tool.inputSchema or {}
    args = {name: ids[name] for name in schema.get("required", [])}
    if "proposal_id" in args:
        args["proposal_id"] = ids["self_update_id"] if "self_update" in tool.name else ids["evolution_id"]
    return args


def test_every_listed_tool_changes_nothing(seeded, monkeypatch):
    from kompany.core.event_hub import EventHub
    from kompany.interfaces.mcp_server import TOOLS

    engine, ids = seeded
    events: list[str] = []
    original_publish = EventHub.publish

    def recording_publish(self, event_type, payload=None):
        events.append(event_type)
        return original_publish(self, event_type, payload)

    monkeypatch.setattr(EventHub, "publish", recording_publish)
    data_dir = Path(engine.settings.data_dir)
    writers: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    listed = [t for t in TOOLS if t.name in mcp_http.READ_ONLY_TOOLS]
    assert len(listed) == 46
    for tool in listed:
        args = mcp_http.forward_arguments(tool.name, _args(tool, ids))
        db_before, files_before = _db_state(engine), _files(data_dir)
        events.clear()
        try:
            result = dispatch_tool(engine, tool.name, args)
            if isinstance(result, dict) and result.get("error"):
                errors[tool.name] = str(result["error"])[:120]
        except Exception as exc:  # noqa: BLE001 — recorded: an error proves nothing about writes
            errors[tool.name] = f"{type(exc).__name__}: {exc}"[:120]
        changes = []
        db_after = _db_state(engine)
        for table in sorted(set(db_before) | set(db_after)):
            if db_before.get(table) != db_after.get(table):
                changes.append(f"table {table}")
        files_after = _files(data_dir)
        for name in sorted(set(files_before) | set(files_after)):
            if files_before.get(name) != files_after.get(name):
                changes.append(f"file {name}")
        if events:
            changes.append("events " + ",".join(sorted(set(events))))
        if changes:
            writers[tool.name] = changes
    print("TOOLS THAT RETURNED AN ERROR (not proven):", json.dumps(errors, indent=1))
    assert writers == {}, json.dumps(writers, indent=1)
    # Every tool must answer normally; an error would leave its write path untested.
    assert errors == {}, json.dumps(errors, indent=1)


def test_doctor_from_the_remote_service_does_not_persist(seeded):
    engine, _ = seeded
    assert mcp_http.forward_arguments("kompany_doctor", {"persist": True}) == {"persist": False}


def test_local_doctor_still_persists(seeded):
    engine, _ = seeded
    report = Path(engine.settings.data_dir) / "doctor" / "last.json"
    report.unlink(missing_ok=True)
    engine.doctor()
    assert report.exists()


def test_remote_observability_never_books_the_subscription_fee(seeded, monkeypatch):
    engine, _ = seeded
    calls: list[str] = []
    monkeypatch.setattr(type(engine), "_book_subscription_fee_if_due", lambda self: calls.append("fee"))
    dispatch_tool(engine, "kompany_observability", mcp_http.forward_arguments("kompany_observability", {}))
    assert calls == []
    engine.observability_snapshot()  # the local call still books it when due
    assert calls == ["fee"]
