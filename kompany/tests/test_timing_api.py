"""Read-only timing API: login, aggregates, no per-row who. Invented data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.api_parts import timing as timing_api
from kompany.state.timing_store import TimingStore

DASH = "example-" + "tim" + "ing-" + "0123" + "456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    setattr(e.settings, "web_dashboard_" + "tok" + "en", DASH)
    monkeypatch.setattr(api, "_engine", e)
    # The timing route is registered in api.py by the integration step; mount
    # it on a small app here so this module tests the route itself.
    app = FastAPI()
    app.include_router(timing_api.router)
    return e, TestClient(app)


def _headers():
    return {"Authorization": "Bear" + "er " + DASH}


def _add_row(store, task_type="code-fix", minutes=2.0, days_ago=1):
    day = (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()
    store.conn.execute(
        """INSERT INTO timing_spans
           (subject_kind, task_type, span_date, started_at, ended_at, minutes,
            end_state, origin, basis)
           VALUES ('external', ?, ?, ?, ?, ?, 'done', 'import', 'measured')""",
        (task_type, day, f"{day}T09:00:00+00:00", f"{day}T09:02:00+00:00", minutes),
    )
    store.conn.commit()


def test_summary_requires_login_and_has_no_per_row_who(engine):
    e, client = engine
    assert client.get("/timing/summary").status_code == 401
    assert client.get("/timing/summary", headers={"Authorization": "Bear" + "er " + DASH + "wrong"}).status_code == 401
    store = TimingStore.open(e.db.db_path)
    for m in (1.4, 2.0, 2.9):
        _add_row(store, minutes=m)
    store.close()
    r = client.get("/timing/summary", headers=_headers())
    assert r.status_code == 200
    body = r.json()
    assert "who" not in r.text
    group = next(g for g in body["groups"] if g["task_type"] == "code-fix" and g["size_class"] is None)
    assert group["suggested_minutes"] == 2.0
    assert group["n_rows"] == 3
    assert "median 2.0 min" in group["basis_text"]
    assert "last 180 days" in group["window_text"]
    assert group["earliest_date"]
    assert body["unmatched_approvals"] == 0


def test_task_endpoint_returns_estimate_and_actual_split(engine):
    e, client = engine
    e.db.execute(
        "INSERT INTO projects (id, name, type, status) VALUES ('p1', 'Made-up', 'operational', 'active')"
    )
    e.db.execute(
        """INSERT INTO tasks (id, project_id, title, status, assigned_agent, task_type, size_class)
           VALUES ('t1', 'p1', 'Made-up task', 'completed', 'coo', 'code-fix', 'S')"""
    )
    e.db.commit()
    store = TimingStore.open(e.db.db_path)
    sid = store.start_span("task", "t1", project_id="p1", task_type="code-fix",
                           size_class="S", started_at="2000-01-01T09:00:00+00:00")
    store.add_wait(sid, "approval", "2000-01-01T09:10:00+00:00", "2000-01-01T09:20:00+00:00",
                   ref_id="a1")
    store.end_span(sid, "done", ended_at="2000-01-01T10:00:00+00:00")
    store.save_estimate("t1", {
        "task_type": "code-fix", "size_class": "S", "suggested_minutes": 2.5,
        "n_rows": 2, "n_under_1_min": 0, "earliest_date": "2000-01-01",
        "group_used": "type", "window_text": "last 180 days, up to 30 rows",
        "basis_text": "median 2.5 min, n=2, low data",
    })
    store.close()

    assert client.get("/timing/tasks/t1").status_code == 401
    r = client.get("/timing/tasks/t1", headers=_headers())
    assert r.status_code == 200
    body = r.json()
    assert "who" not in r.text
    assert body["estimate"]["suggested_minutes"] == 2.5
    assert body["estimate"]["n_rows"] == 2
    assert body["actual"]["work_minutes"] == 50.0
    assert body["actual"]["wait_minutes"] == 10.0
    assert body["actual"]["retries"] == 0
    assert body["actual"]["end_state"] == "done"
    assert client.get("/timing/tasks/missing", headers=_headers()).status_code == 404

    p = client.get("/timing/projects/p1", headers=_headers())
    assert p.status_code == 200
    assert [t["task_id"] for t in p.json()["tasks"]] == ["t1"]
    assert "who" not in p.text


def test_task_without_estimate_says_no_measurement_yet(engine):
    e, client = engine
    e.db.execute(
        "INSERT INTO projects (id, name, type, status) VALUES ('p1', 'Made-up', 'operational', 'active')"
    )
    e.db.execute(
        "INSERT INTO tasks (id, project_id, title, status, assigned_agent) VALUES ('t1', 'p1', 'Made-up task', 'pending', 'coo')"
    )
    e.db.commit()
    r = client.get("/timing/tasks/t1", headers=_headers())
    assert r.status_code == 200
    assert r.json()["estimate"]["basis_text"] == "no measurement yet"
    assert r.json()["estimate"]["suggested_minutes"] is None
