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


def test_a_scheduled_workflow_that_does_not_finish_refuses_the_restore(dashboard, monkeypatch):
    import threading

    from kompany.core import maintenance, restore_cli
    from kompany.core.drain import get_drain_registry

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 0.5)
    held, release = threading.Event(), threading.Event()

    def run():
        with get_drain_registry().track("workflow_run"):
            held.set()
            release.wait(30)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert held.wait(10)
    engine.db.execute("INSERT OR REPLACE INTO company_config (key, value, updated_at) "
                      "VALUES ('refusal_marker', 'live', datetime('now'))")
    engine.db.commit()
    try:
        r = client.post(f"/backups/{backup['id']}/restore")
    finally:
        release.set()
        worker.join(10)
    assert r.status_code == 409 and "did not finish in time" in r.json()["detail"], r.text
    assert "workflow_run" in r.json()["detail"] and "Nothing was changed" in r.json()["detail"]
    assert not maintenance.active()
    assert _company_value(engine, "refusal_marker") == "live"
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is None


def test_a_telegram_message_that_does_not_finish_refuses_the_restore(dashboard, monkeypatch):
    import threading

    from kompany.channels.telegram import TelegramWorker
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 0.5)
    held, release = threading.Event(), threading.Event()
    worker = TelegramWorker(engine, transport=lambda *a, **k: {"result": []}, idle_sleep_seconds=0.05)

    def inner(update):
        held.set()
        release.wait(30)
        return {"status": "ok"}

    worker._handle_update_inner = inner
    polls = {"n": 0}

    def poll_once():
        polls["n"] += 1
        return [worker.handle_update({"update_id": 1})] if polls["n"] == 1 else []

    worker.poll_once = poll_once
    engine.telegram_worker = worker
    engine.db.execute("INSERT OR REPLACE INTO company_config (key, value, updated_at) "
                      "VALUES ('refusal_marker', 'live', datetime('now'))")
    engine.db.commit()

    async def scenario():
        worker.start()
        await _until(held.is_set)
        async with _async_client(client) as c:
            r = await c.post(f"/backups/{backup['id']}/restore")
        release.set()
        await asyncio.sleep(0.1)
        if worker.running:
            await worker.stop()
        return r

    try:
        r = asyncio.run(scenario())
    finally:
        release.set()
    assert r.status_code == 409 and "did not stop in time" in r.json()["detail"], r.text
    assert "telegram worker" in r.json()["detail"] and "Nothing was changed" in r.json()["detail"]
    assert not maintenance.active()
    assert _company_value(engine, "refusal_marker") == "live"
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is None


def _company_value(engine, key: str):
    conn = sqlite3.connect(str(engine.db.db_path), timeout=30)
    try:
        row = conn.execute("SELECT value FROM company_config WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _write_row(db_path: str, key: str, value: str) -> None:
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("INSERT OR REPLACE INTO company_config (key, value, updated_at) "
                     "VALUES (?, ?, datetime('now'))", (key, value))
        conn.commit()
    finally:
        conn.close()


def test_a_scheduled_workflow_write_does_not_land_in_the_restored_database(dashboard, monkeypatch):
    """F8: a running scheduled workflow is waited for before the copy; its late write is not restored."""
    import threading

    from kompany.core import maintenance, restore_cli
    from kompany.core.drain import get_drain_registry

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 30.0)
    started, release = threading.Event(), threading.Event()
    db_path = engine.db.db_path

    def run():
        with get_drain_registry().track("workflow_run"):
            started.set()
            release.wait(30)
            _write_row(db_path, "late_workflow", "old-run")

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert started.wait(10)

    async def scenario():
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            await asyncio.sleep(0.3)
            early = restore.done()
            release.set()
            r = await restore
            return early, r

    try:
        early, r = asyncio.run(scenario())
    finally:
        release.set()
        worker.join(10)
    assert not early, "the restore ran while a scheduled workflow was still running"
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    assert _company_value(engine, "late_workflow") is None


def test_a_telegram_write_does_not_land_in_the_restored_database(dashboard, monkeypatch):
    """F8: a Telegram message still handled is waited for before the copy; its late write is not restored."""
    import threading

    from kompany.channels.telegram import TelegramWorker
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 30.0)
    started, release = threading.Event(), threading.Event()
    db_path = engine.db.db_path
    worker = TelegramWorker(engine, transport=lambda *a, **k: {"result": []}, idle_sleep_seconds=0.05)

    def inner(update):
        started.set()
        release.wait(30)
        _write_row(db_path, "late_telegram", "old-message")
        return {"status": "ok"}

    worker._handle_update_inner = inner
    polls = {"n": 0}

    def poll_once():
        polls["n"] += 1
        return [worker.handle_update({"update_id": 1})] if polls["n"] == 1 else []

    worker.poll_once = poll_once
    engine.telegram_worker = worker

    async def scenario():
        worker.start()
        await _until(started.is_set)
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            await asyncio.sleep(0.3)
            early = restore.done()
            release.set()
            r = await restore
            return early, r

    try:
        early, r = asyncio.run(scenario())
    finally:
        release.set()
    assert not early, "the restore ran while a Telegram message was still handled"
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    assert _company_value(engine, "late_telegram") is None


def test_a_scheduled_job_write_does_not_land_in_the_restored_database(dashboard, monkeypatch):
    """A tick that is running when the restore starts finishes before the copy; its write is not restored."""
    from kompany.core import maintenance, restore_cli

    import threading

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 60.0)
    started, release = threading.Event(), threading.Event()
    db_path = engine.db.db_path
    state = {"ticks": 0}

    def tick_once():
        state["ticks"] += 1
        started.set()
        release.wait(60)
        _write_row(db_path, "late_job", "old-tick")
        return {}

    async def sleeper(_seconds):
        await asyncio.sleep(0.02)

    engine.ticker.tick_once = tick_once
    engine.ticker._sleeper = sleeper

    async def scenario():
        engine.ticker.start()
        await _until(started.is_set)
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            await asyncio.sleep(0.3)
            early = restore.done()
            release.set()
            r = await restore
            return early, r

    try:
        early, r = asyncio.run(scenario())
    finally:
        release.set()
    assert not early
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    assert _company_value(engine, "late_job") is None


def test_a_running_request_with_an_open_write_waits_before_the_copy(dashboard, monkeypatch):
    """An unfinished request holding an open write across the restore finishes before the copy."""
    import threading

    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 30.0)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    db_path = engine.db.db_path

    def request():
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO company_config (key, value, updated_at) "
                         "VALUES ('late_request', ?, datetime('now'))", ("old-request",))
            started.set()
            release.wait(30)
            conn.commit()
        finally:
            conn.close()
            maintenance.request_finished()
            finished.set()

    maintenance.request_started()
    request_thread = threading.Thread(target=request, daemon=True)
    request_thread.start()
    assert started.wait(10)

    async def scenario():
        async with _async_client(client) as c:
            restore = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(maintenance.active)
            await asyncio.sleep(0.3)
            early = restore.done()
            release.set()
            r = await restore
            return early, r

    try:
        early, r = asyncio.run(scenario())
    finally:
        release.set()
        request_thread.join(10)
        if not finished.is_set():
            maintenance.request_finished()
    assert not early
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    assert _company_value(engine, "late_request") is None


def test_a_late_stopping_worker_is_not_started_after_a_second_stop_or_a_restore():
    """F11: a worker whose stop ended after the limit starts again only when no stop came later and nothing was restored."""
    from kompany.core import maintenance
    from kompany.core.engine import EngineStopIncomplete, KompanyEngine

    class SlowWorker:
        def __init__(self):
            self.stops = 0
            self.started = 0
            self.release = None

        async def stop(self):
            self.stops += 1
            if self.stops == 1:
                await self.release.wait()

        def start(self):
            self.started += 1

    async def first_stop_times_out(engine, worker):
        with pytest.raises(EngineStopIncomplete):
            await engine.stop(limit=0.2)
        assert worker.stops == 1

    def new_engine():
        engine = KompanyEngine.__new__(KompanyEngine)
        engine.watchdog = engine.ticker = None
        worker = SlowWorker()
        worker.release = asyncio.Event()
        engine.telegram_worker = worker
        return engine, worker

    async def stopped_for_a_second_stop():
        engine, worker = new_engine()
        maintenance.enter("example one")
        await first_stop_times_out(engine, worker)
        maintenance.leave()
        maintenance.enter("example two")
        token = maintenance.current()
        assert maintenance.begin_copy(token)
        await engine.stop(limit=5)
        worker.release.set()
        await asyncio.sleep(0.1)
        return worker.started

    async def stopped_for_a_restore_without_a_second_stop():
        engine, worker = new_engine()
        maintenance.enter("example")
        await first_stop_times_out(engine, worker)
        token = maintenance.current()
        assert maintenance.begin_copy(token)
        worker.release.set()
        await asyncio.sleep(0.1)
        return worker.started

    async def restarted_after_a_refusal():
        engine, worker = new_engine()
        maintenance.enter("example")
        await first_stop_times_out(engine, worker)
        maintenance.leave()
        worker.release.set()
        await asyncio.sleep(0.1)
        return worker.started

    try:
        assert asyncio.run(stopped_for_a_second_stop()) == 0
        maintenance._reset_for_tests()
        assert asyncio.run(stopped_for_a_restore_without_a_second_stop()) == 0
        maintenance._reset_for_tests()
        assert asyncio.run(restarted_after_a_refusal()) == 1
    finally:
        maintenance._reset_for_tests()


def test_an_attempt_that_was_given_up_does_not_copy(dashboard):
    from kompany.core import maintenance
    from kompany.core.approval_identity import DASHBOARD, Actor
    from kompany.core.restore_cli import RestoreRefused
    from kompany.interfaces.api_parts.runtime import _restore_in_engine

    engine, backup, _client = dashboard
    backups_dir = Path(engine.settings.data_dir) / "backups"
    before = sorted(p.name for p in backups_dir.iterdir())
    token = maintenance.enter("example")
    assert maintenance.give_up(token)
    with pytest.raises(RestoreRefused, match="given up"):
        _restore_in_engine(engine, backup["id"], Actor(DASHBOARD), 1.0, token)
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is None
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.auto_created'").fetchone() is None
    assert sorted(p.name for p in backups_dir.iterdir()) == before  # no pre-restore backup was written
    assert not (Path(engine.settings.data_dir) / ".kompany-restore-pending.json").exists()


def test_a_swap_error_after_the_copy_committed_answers_restored_and_sets_the_restart_mark(dashboard, monkeypatch):
    from kompany.core import maintenance, restart_needed, restore_cli

    engine, backup, client = dashboard
    real_swap = restore_cli._swap

    def swap_then_raise(copy_conn, live):
        real_swap(copy_conn, live)
        raise OSError("example after swap")

    monkeypatch.setattr(restore_cli, "_swap", swap_then_raise)
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["restored"] is True and "example after swap" in body["after_restore_error"]
    assert engine.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'backup.restored'").fetchone() is not None
    assert restart_needed.pending_here() is not None and maintenance.active()


def test_status_is_readable_under_maintenance_after_a_restore(dashboard):
    from kompany.core import maintenance, restart_needed

    engine, backup, client = dashboard
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 200 and r.json()["restored"] is True, r.text
    assert maintenance.active() and restart_needed.pending_here() is not None
    s = client.get("/status")
    assert s.status_code == 200, s.text
    assert s.json()["restart_required"] is True


def test_a_cancelled_restore_starts_a_worker_that_was_stopping(dashboard, monkeypatch):
    engine, backup, client = dashboard
    started, release = asyncio.Event(), asyncio.Event()
    starts = []

    async def slow_stop():
        started.set()
        await release.wait()

    monkeypatch.setattr(engine.watchdog, "stop", slow_stop)
    monkeypatch.setattr(engine.watchdog, "start", lambda: starts.append("watchdog"))
    monkeypatch.setattr(engine.ticker, "start", lambda: starts.append("ticker"))

    async def scenario():
        async with _async_client(client) as c:
            request = asyncio.ensure_future(c.post(f"/backups/{backup['id']}/restore"))
            await _until(started.is_set)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            await asyncio.sleep(0.05)
            release.set()
            await asyncio.sleep(0.15)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert "watchdog" in starts


def test_a_tick_that_ends_just_after_the_limit_is_refused():
    from kompany.core.ticker import Ticker

    ticker = Ticker(engine=None, ticks=object())

    async def scenario():
        ticker._in_tick = True

        async def end_tick():
            await asyncio.sleep(0.13)
            ticker._in_tick = False

        task = asyncio.create_task(end_tick())
        ok = await ticker.drain(0.12)
        await task
        return ok, ticker._paused

    ok, paused = asyncio.run(scenario())
    assert ok is False and paused is False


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
