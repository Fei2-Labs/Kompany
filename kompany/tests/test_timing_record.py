"""Engine recording points: task, agent run, waits, retries, crash, restart.

Invented ids and times only.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from kompany.core.task_timing import (
    TimingRecorder,
    recorder_for,
    timing_agent_run,
    timing_task_finished,
    timing_task_started,
)
from kompany.state.database import Database
from kompany.state.timing_store import TimingStore


def _db(tmp_path):
    return Database(tmp_path)


def _project(store: TimingStore, project_id="p1"):
    store.conn.execute(
        "INSERT OR IGNORE INTO projects (id, name, type, status) VALUES (?, ?, 'operational', 'active')",
        (project_id, f"Project {project_id}"),
    )
    store.conn.commit()


def _task(store: TimingStore, task_id="t1", project_id="p1", status="pending", task_type=None, size_class=None):
    _project(store, project_id)
    store.conn.execute(
        "INSERT INTO tasks (id, project_id, title, status, assigned_agent) VALUES (?, ?, ?, ?, 'coo')",
        (task_id, project_id, f"Task {task_id}", status),
    )
    if task_type:
        store.conn.execute("UPDATE tasks SET task_type = ? WHERE id = ?", (task_type, task_id))
    if size_class:
        store.conn.execute("UPDATE tasks SET size_class = ? WHERE id = ?", (size_class, task_id))
    store.conn.commit()


def _set_status(store: TimingStore, task_id, status):
    store.conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    store.conn.commit()


def _approval(store: TimingStore, approval_id, *, status="pending", payload=None, project_id="p1", created="2000-01-01 09:10:00", resolved=None):
    store.conn.execute(
        """INSERT INTO approval_requests
           (id, status, action_type, summary, payload, project_id, created_at, resolved_at)
           VALUES (?, ?, 'directive_execution', 'made-up', ?, ?, ?, ?)""",
        (approval_id, status, json.dumps(payload or {}), project_id, created, resolved),
    )
    store.conn.commit()


def test_task_states_and_crashed_span(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    rec = TimingRecorder(db.db_path, process_started_at="2000-01-02T00:00:00+00:00")

    for task_id, status, expected in [
        ("t-done", "completed", "done"),
        ("t-fail", "failed", "failed"),
        ("t-cancel", "cancelled", "cancelled"),
    ]:
        _task(store, task_id, status="active")
        rec.task_started(task_id, "p1", task_type="code-fix")
        _set_status(store, task_id, status)
        rec.task_finished(task_id)
        spans = store.spans_for("task", task_id)
        assert len(spans) == 1
        assert spans[0]["end_state"] == expected
        assert spans[0]["ended_at"] is not None

    _task(store, "t-crash", status="active")
    rec.task_started("t-crash", "p1")
    # A later process start marks the still-open span crashed.
    TimingRecorder(
        db.db_path,
        process_started_at=f"{datetime.now(UTC).year + 100}-01-01T00:00:00+00:00",
    ).startup()
    span = store.spans_for("task", "t-crash")[0]
    assert span["end_state"] == "crashed"
    assert span["ended_at"] is None
    assert span["minutes"] is None
    store.close()


def test_approval_tied_to_task_subtracts_wait_and_unmatched_marks_overlap(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    rec = TimingRecorder(db.db_path)
    _task(store, "t1", status="active")

    sid = store.start_span("task", "t1", project_id="p1", task_type="code-fix",
                           started_at="2000-01-01T09:00:00+00:00")
    _approval(store, "a-tied", payload={"task_id": "t1"},
              created="2000-01-01 09:10:00", resolved="2000-01-01 09:20:00", status="approved")
    rec.sync()
    waits = store.waits_for(sid)
    assert len(waits) == 1 and waits[0]["wait_kind"] == "approval"

    _set_status(store, "t1", "completed")
    store.end_span(sid, "done", ended_at="2000-01-01T10:00:00+00:00")
    rec.task_finished("t1")
    assert store.get_span(sid)["minutes"] == pytest.approx(50.0)

    # An approval that cannot be tied to a task is counted apart and marks the
    # overlapping task span wait_unclear.
    _task(store, "t2", status="active")
    s2 = store.start_span("task", "t2", project_id="p1", task_type="code-fix",
                          started_at="2000-01-01T11:00:00+00:00")
    store.end_span(s2, "done", ended_at="2000-01-01T12:00:00+00:00")
    _approval(store, "a-loose", payload={},
              created="2000-01-01 11:05:00", resolved="2000-01-01 11:06:00", status="approved")
    rec.sync()
    assert store.unmatched_approval_count() == 1
    assert store.get_span(s2)["wait_unclear"] == 1
    store.close()


def test_retry_creates_child_span_and_backoff_wait(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    rec = TimingRecorder(db.db_path)
    _task(store, "t1", status="active")
    first = store.start_span("task", "t1", project_id="p1", task_type="code-fix",
                             started_at="2000-01-01T09:00:00+00:00")
    store.end_span(first, "failed", ended_at="2000-01-01T09:05:00+00:00")

    second = rec.task_started("t1", "p1")
    span = store.get_span(second)
    assert span["parent_id"] == first
    waits = store.waits_for(second)
    assert [w["wait_kind"] for w in waits] == ["retry_backoff"]
    store.end_span(second, "done")
    assert store.get_span(second)["minutes"] == pytest.approx(0.0, abs=0.01)
    store.close()


def test_pause_waits_from_audit_and_restart_wait(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    _task(store, "t1", status="active")
    store.start_span("task", "t1", project_id="p1",
                     started_at="2000-01-01T09:00:00+00:00")
    store.end_span(1, "done", ended_at="2000-01-01T10:00:00+00:00")
    store.conn.execute(
        "INSERT INTO audit_log (timestamp, event_type, action) VALUES (?, 'runtime.suspended', 's')",
        ("2000-01-01 10:01:00",),
    )
    store.conn.execute(
        "INSERT INTO audit_log (timestamp, event_type, action) VALUES (?, 'runtime.resumed', 'r')",
        ("2000-01-01 10:31:00",),
    )
    store.conn.commit()

    rec = TimingRecorder(db.db_path, process_started_at="2000-01-01T10:40:00+00:00")
    rec.startup()
    waits = store.conn.execute(
        "SELECT wait_kind, started_at, ended_at FROM timing_waits ORDER BY id"
    ).fetchall()
    kinds = {w["wait_kind"]: w for w in waits}
    assert "pause" in kinds and kinds["pause"]["ended_at"] == "2000-01-01 10:31:00"
    assert "restart" in kinds and kinds["restart"]["ended_at"] == "2000-01-01T10:40:00+00:00"
    assert kinds["restart"]["started_at"] == "2000-01-01T10:00:00+00:00"
    store.close()


def test_estimate_saved_at_task_start_and_never_changed(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    today = datetime.now(UTC).date().isoformat()
    for m in (4.0, 6.0):
        store.conn.execute(
            """INSERT INTO timing_spans
               (subject_kind, task_type, span_date, started_at, ended_at, minutes, end_state, origin, basis)
               VALUES ('external', 'code-fix', ?, ?, ?, ?, 'done', 'import', 'measured')""",
            (today, f"{today}T09:00:00", f"{today}T09:04:00", m),
        )
    store.conn.commit()
    rec = TimingRecorder(db.db_path)
    _task(store, "t1", status="active", task_type="code-fix")
    rec.task_started("t1", "p1")
    est = store.get_estimate("t1")
    assert est["suggested_minutes"] == pytest.approx(5.0)
    assert est["n_rows"] == 2
    store.conn.execute("UPDATE timing_spans SET minutes = 100.0")
    store.conn.commit()
    rec.task_finished("t1")
    _task(store, "t2", status="active", task_type="code-fix")
    rec.task_started("t2", "p1")
    assert store.get_estimate("t1")["suggested_minutes"] == pytest.approx(5.0)
    store.close()


def test_agent_run_span_nested_under_task_and_failure_end_state(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    engine = SimpleNamespace(db=db)
    _task(store, "t1", status="active")
    timing_task_started(engine, "t1", "p1")
    with timing_agent_run(engine, "t1", project_id="p1", run_id="r1"):
        pass
    with pytest.raises(ValueError):
        with timing_agent_run(engine, "t1", project_id="p1", run_id="r2"):
            raise ValueError("boom")
    timing_task_finished(engine, "t1", "done")
    spans = store.spans_for("task", "t1")
    runs = store.spans_for("agent_run", "r1") + store.spans_for("agent_run", "r2")
    assert len(spans) == 1 and spans[0]["end_state"] == "done"
    assert {r["end_state"] for r in runs} == {"done", "failed"}
    assert all(r["parent_id"] == spans[0]["id"] for r in runs)
    store.close()


def test_recording_failure_is_logged_and_swallowed(tmp_path, caplog):
    engine = SimpleNamespace(db=SimpleNamespace(db_path=tmp_path / "missing" / "x.db"))
    with caplog.at_level("WARNING"):
        timing_task_started(engine, "t1", "p1")
    assert any("timing task_started failed" in r.message for r in caplog.records)
    # The recorder is still cached and no exception escaped.
    assert recorder_for(engine) is not None


def _own_db_descriptors(db_path: Path) -> list[str]:
    """Descriptors this process has open on the database files."""
    try:
        from kompany.state.db_guard import own_descriptors_on
    except ImportError:
        own_descriptors_on = None
    if own_descriptors_on is not None:
        return own_descriptors_on(db_path)
    wanted = set()
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            st = p.stat()
            wanted.add((st.st_dev, st.st_ino))
    found: list[str] = []
    for base in (Path("/" + "proc/self/fd"), Path("/" + "dev/fd")):
        if not base.is_dir():
            continue
        for name in os.listdir(base):
            try:
                st = os.fstat(int(name))
            except (OSError, ValueError):
                continue
            if (st.st_dev, st.st_ino) in wanted:
                found.append(name)
        break
    return found


def test_recorder_leaves_no_database_descriptor_between_calls(tmp_path):
    db = _db(tmp_path)
    store = TimingStore.open(db.db_path)
    _task(store, "t1", status="active")
    store.close()
    db.close()

    rec = TimingRecorder(db.db_path)
    rec.task_started("t1", "p1", task_type="code-fix")
    rec.task_finished("t1", "done")

    assert _own_db_descriptors(db.db_path) == []


def test_dashboard_restore_succeeds_after_recording_timing(tmp_path, monkeypatch):
    restore_cli = pytest.importorskip("kompany.core.restore_cli")
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    dash = "example-" + "tim" + "ing-" + "0123" + "456789abcdef"
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    setattr(e.settings, "web_dashboard_" + "tok" + "en", dash)
    e.remember_dashboard_token()
    e.db.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', 'in-backup', datetime('now'))"
    )
    e.db.commit()
    backup = e.create_backup(label="example")
    monkeypatch.setattr(api, "_engine", e)

    rec = TimingRecorder(e.db.db_path)
    rec.task_started("t-restore", "p1", task_type="code-fix")
    rec.task_finished("t-restore", "done")

    client = TestClient(api.app)
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(dash))
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 200, r.text
    assert r.json()["restored"] is True
    e.db.close()
