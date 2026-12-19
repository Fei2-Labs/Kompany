"""#148: the CLI reported a running ticker as stopped and projects as empty.

- ``kompany daemon status`` probed the live server's ``/status``, which is
  behind the dashboard token, so the ticker block came back ``null``.
- ``kompany status`` read the ticker of its own short-lived engine, which
  never starts one.
- ``kompany projects --json`` carried no task data, which read as 0 tasks.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.interfaces import api
from kompany.interfaces.cli import app as cli_app

runner = CliRunner()

LIVE = {"running": True, "last_tick_at": "2026-12-18T23:45:42+00:00", "tick_count": 2613, "interval_seconds": 300}


def test_health_reports_ticker_once_engine_exists(monkeypatch):
    fake = SimpleNamespace(
        ticker=SimpleNamespace(running=True, last_tick_at="2026-12-18T23:45:42+00:00", tick_count=3, tick_interval_seconds=300)
    )
    monkeypatch.setattr(api, "_engine", fake)
    body = TestClient(api.app).get("/health").json()
    assert body == {
        "status": "ok",
        "ticker": {"running": True, "last_tick_at": "2026-12-18T23:45:42+00:00", "tick_count": 3, "interval_seconds": 300},
    }


def test_health_without_engine_stays_minimal(monkeypatch):
    monkeypatch.setattr(api, "_engine", None)
    assert TestClient(api.app).get("/health").json() == {"status": "ok"}


def _status_engine():
    from tests.test_interfaces import FakeEngine

    return FakeEngine()


def test_cli_status_takes_ticker_from_running_server(monkeypatch):
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: _status_engine())
    monkeypatch.setattr("kompany.core.daemon_ops.live_ticker", lambda data_dir=None: dict(LIVE))
    body = json.loads(runner.invoke(cli_app, ["status", "--json"]).stdout)
    assert body["ticker"] == {**LIVE, "source": "server"}


def test_cli_status_without_server_keeps_local_ticker(monkeypatch):
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: _status_engine())
    monkeypatch.setattr("kompany.core.daemon_ops.live_ticker", lambda data_dir=None: None)
    body = json.loads(runner.invoke(cli_app, ["status", "--json"]).stdout)
    assert body["ticker"]["running"] is False and "source" not in body["ticker"]


def test_cli_projects_json_carries_task_counts(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE tasks (id TEXT, project_id TEXT, status TEXT)")
    db.executemany(
        "INSERT INTO tasks VALUES (?, ?, ?)",
        [("t1", "p1", "completed"), ("t2", "p1", "completed"), ("t3", "p1", "blocked")],
    )
    kind = SimpleNamespace(value="revenue")
    active = [
        SimpleNamespace(id=pid, name=name, type=kind, status=SimpleNamespace(value="active"), target_amount=0, funded_amount=0)
        for pid, name in (("p1", "Busy"), ("p2", "Empty"))
    ]
    engine = SimpleNamespace(db=db, projects=SimpleNamespace(list_active=lambda: active))
    monkeypatch.setattr("kompany.interfaces.cli_parts.projects._get_engine", lambda config=None: engine)

    rows = json.loads(runner.invoke(cli_app, ["projects", "--json"]).stdout)
    assert {r["id"]: r["task_counts"] for r in rows} == {"p1": {"completed": 2, "blocked": 1}, "p2": {}}
    table = runner.invoke(cli_app, ["projects"]).stdout
    assert "Tasks" in table
