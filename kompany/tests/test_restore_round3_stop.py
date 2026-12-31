"""Restore round 3, review findings on 0a91b03: every engine worker is asked to stop before a
dashboard restore, and the lock check child does not import the kompany package.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest


# --- the engine stops every worker ------------------------------------------------------------

def test_engine_stop_tries_every_worker_and_names_the_ones_that_failed():
    from kompany.core.engine import EngineStopIncomplete, KompanyEngine

    stopped = []

    class Worker:
        def __init__(self, name, fails=False):
            self.name, self.fails = name, fails

        async def stop(self):
            stopped.append(self.name)
            if self.fails:
                raise RuntimeError(f"example failure of the {self.name}")

    engine = KompanyEngine.__new__(KompanyEngine)
    engine.watchdog, engine.ticker, engine.telegram_worker = Worker("watchdog", fails=True), Worker("ticker"), Worker("bot")
    with pytest.raises(EngineStopIncomplete) as failed:
        asyncio.run(engine.stop())
    assert stopped == ["watchdog", "ticker", "bot"]
    assert "watchdog" in str(failed.value) and "ticker" not in str(failed.value)


@pytest.fixture
def dashboard(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    token = "example-dashboard-token-0123456789abcdef"
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    engine = KompanyEngine()
    engine.initialize_company("Example Co", 1.0)
    engine.settings.web_dashboard_token = token
    engine.remember_dashboard_token()
    backup = engine.create_backup(label="example")
    monkeypatch.setattr(api, "_engine", engine)
    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(token))
    yield engine, backup, client
    engine.db.close()


def test_a_dashboard_restore_does_not_start_when_a_worker_did_not_stop(dashboard, monkeypatch):
    from kompany.core import maintenance

    engine, backup, client = dashboard
    before = Path(engine.db.db_path).read_bytes()
    calls = []

    async def watchdog_stop():
        raise RuntimeError("example: the scanner did not stop")

    monkeypatch.setattr(engine.watchdog, "stop", watchdog_stop)
    monkeypatch.setattr(engine.watchdog, "start", lambda: calls.append("watchdog started"))
    monkeypatch.setattr(engine.watchdog, "reconcile_on_startup", lambda: calls.append("reconciled") or {})
    monkeypatch.setattr(engine.ticker, "start", lambda: calls.append("ticker started"))
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 409 and "watchdog" in r.json()["detail"] and "did not start" in r.json()["detail"]
    assert not maintenance.active()
    # Only the worker that really stopped starts again; no start-up reconciliation in this process,
    # so a task that may still run is not put back in the queue, and the watchdog exists once.
    assert calls == ["ticker started"]
    assert Path(engine.db.db_path).read_bytes() == before


def test_any_refused_dashboard_restore_starts_only_the_stopped_workers_without_reconciliation(dashboard, monkeypatch):
    from kompany.core import restore_cli

    engine, backup, client = dashboard
    calls = []
    monkeypatch.setattr(engine.watchdog, "start", lambda: calls.append("watchdog started"))
    monkeypatch.setattr(engine.watchdog, "reconcile_on_startup", lambda: calls.append("reconciled") or {})
    monkeypatch.setattr(engine.ticker, "start", lambda: calls.append("ticker started"))

    def refuse(*a, **k):
        raise restore_cli.RestoreRefused("example refusal before the copy; nothing was changed")

    monkeypatch.setattr(restore_cli, "restore_in_running_engine", refuse)
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 409
    assert calls == ["watchdog started", "ticker started"]


# --- running agent work, one time limit, no second run ------------------------------------------

def _active_task(engine) -> None:
    from kompany.state.models import Project, ProjectType, Task, TaskStatus

    engine.projects.create(Project(id="p1", name="P", type=ProjectType.OPERATIONAL, assigned_agents=["coo"]))
    engine.projects.create_task(Task(id="t1", project_id="p1", title="Do stuff", assigned_agent="coo",
                                     status=TaskStatus.ACTIVE))


def _task_row(engine) -> tuple:
    return tuple(engine.db.execute("SELECT status, retry_count, block_reason FROM tasks WHERE id = 't1'").fetchone())


def _busy_ticker(engine):
    """A real ticker whose tick blocks until ``release`` is set; records how many ticks ran at once."""
    import threading

    state = {"ticks": 0, "now": 0, "most": 0}
    started, release = threading.Event(), threading.Event()

    def tick_once():
        state["ticks"] += 1
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        started.set()
        release.wait(60)
        state["now"] -= 1
        return {}

    async def sleeper(_seconds):
        await asyncio.sleep(0.02)

    engine.ticker.tick_once = tick_once
    engine.ticker._sleeper = sleeper
    return state, started, release


async def _until(condition, seconds: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "the expected state did not come"
        await asyncio.sleep(0.02)


def _async_client(client):
    import httpx

    from kompany.interfaces import api

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://127.0.0.1:8000",
                             cookies=dict(client.cookies), timeout=120)


def test_an_active_task_is_not_queued_again_after_a_restore_that_waited_for_requests(dashboard, monkeypatch):
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    _active_task(engine)
    before = _task_row(engine)
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 0.5)
    maintenance.request_started()  # a request that does not finish
    try:
        r = client.post(f"/backups/{backup['id']}/restore")
    finally:
        maintenance.request_finished()
    assert r.status_code == 409 and "did not finish in time" in r.json()["detail"]
    assert "command line" in r.json()["detail"]
    assert _task_row(engine) == before and before[0] == "active"


def test_a_tick_longer_than_the_limit_refuses_and_the_restore_never_runs_later(dashboard, monkeypatch):
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    _active_task(engine)
    before = _task_row(engine)
    backups_before = [b["id"] for b in engine.list_backups()]
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 1.0)
    state, started, release = _busy_ticker(engine)

    async def scenario():
        engine.ticker.start()
        loop_task = engine.ticker._task
        await _until(started.is_set)
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            other = await c.get("/status")
            assert other.status_code == 503 and "waiting for running work" in other.json()["detail"]
            r = await restore
        assert r.status_code == 409 and "agent task" in r.json()["detail"]
        assert "Nothing was changed" in r.json()["detail"] and "command line" in r.json()["detail"]
        assert not maintenance.active()
        assert _task_row(engine) == before
        # The work ends after the person was told no: the restore does not run, the same ticker goes on.
        release.set()
        await _until(lambda: state["ticks"] >= 3)
        assert engine.ticker._task is loop_task and engine.ticker.running
        await engine.ticker.stop()

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert state["most"] == 1  # never two ticks at once
    assert [b["id"] for b in engine.list_backups()] == backups_before  # no automatic backup: no restore ran
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is None


def test_a_tick_that_ends_before_the_limit_lets_the_restore_run(dashboard, monkeypatch):
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 60.0)
    state, started, release = _busy_ticker(engine)

    async def scenario():
        engine.ticker.start()
        await _until(started.is_set)
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            release.set()
            r = await restore
        assert r.status_code == 200 and r.json()["restored"] is True, r.text

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert state["ticks"] == 1 and not engine.ticker.running


def test_an_attempt_that_was_given_up_does_not_copy(dashboard):
    from kompany.core import maintenance
    from kompany.core.approval_identity import DASHBOARD, Actor
    from kompany.core.restore_cli import RestoreRefused
    from kompany.interfaces.api_parts.runtime import _restore_in_engine

    engine, backup, _client = dashboard
    token = maintenance.enter("example")
    assert maintenance.give_up(token)
    with pytest.raises(RestoreRefused, match="given up"):
        _restore_in_engine(engine, backup["id"], Actor(DASHBOARD), 1.0, token)
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is None
    assert not (Path(engine.settings.data_dir) / ".kompany-restore-pending.json").exists()


def test_giving_up_is_too_late_once_the_copy_begins():
    from kompany.core import maintenance

    token = maintenance.enter("example")
    assert maintenance.begin_copy(token)
    assert not maintenance.give_up(token)
    assert maintenance.active()


# --- the lock check child -----------------------------------------------------------------------

def test_the_lock_check_child_does_not_import_the_kompany_package(tmp_path):
    from kompany.state.lock_probe import probe_command

    db = tmp_path / "example.db"
    sqlite3.connect(db).close()
    broken = tmp_path / "broken"
    (broken / "kompany").mkdir(parents=True)
    (broken / "kompany" / "__init__.py").write_text("raise SystemExit('the kompany package was imported')\n")
    env = dict(os.environ, PYTHONPATH=str(broken))
    out = subprocess.run(probe_command(db), capture_output=True, text=True, timeout=60, env=env, cwd=broken)
    assert out.returncode == 0, out.stderr
    assert '"write_blocked": false' in out.stdout
