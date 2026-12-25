"""The tick runs beside the server, not on its event loop (#191).

What the blocked loop used to guarantee by accident is checked here too:
no overlapping ticks, no task executed twice, no live run seen as dead.
"""

from __future__ import annotations

import asyncio
import threading
import time
import urllib.request

import pytest
import uvicorn
from fastapi import FastAPI

from kompany.core.runner import ProjectRunner
from kompany.core.running_work import claim, is_running
from kompany.core.watchdog import Watchdog
from kompany.state.models import TaskStatus

from tests.test_ticker import _make, _seed_project


async def _no_wait(_interval):
    await asyncio.sleep(0)


def test_health_answers_during_a_long_tick(tmp_path):
    _, _, _, ticker = _make(tmp_path)
    in_tick, release = threading.Event(), threading.Event()

    def long_tick():
        in_tick.set()
        release.wait(10)

    ticker.tick_once = long_tick
    ticker._sleeper = _no_wait
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.on_event("startup")
    async def _start():
        ticker.start()

    @app.on_event("shutdown")
    async def _stop():
        await ticker.stop()

    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert in_tick.wait(5)
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
            assert resp.status == 200
        assert not release.is_set()
    finally:
        server.should_exit = True
        release.set()
        thread.join(10)
    assert not thread.is_alive()


async def test_stop_waits_for_the_tick_and_ticks_never_overlap(tmp_path):
    _, _, _, ticker = _make(tmp_path)
    started = threading.Event()
    running, most, finished = [0], [0], [0]

    def slow_tick():
        running[0] += 1
        most[0] = max(most[0], running[0])
        started.set()
        time.sleep(0.15)
        running[0] -= 1
        finished[0] += 1

    ticker.tick_once = slow_tick
    ticker._sleeper = _no_wait
    ticker.start()
    await asyncio.to_thread(started.wait, 5)
    stopping = asyncio.create_task(ticker.stop())
    await asyncio.sleep(0)
    ticker.start()  # a second loop while the first tick still runs
    await stopping
    assert finished[0] >= 1
    await asyncio.sleep(0.2)
    await ticker.stop()
    assert running[0] == 0
    assert most[0] == 1


def _blocking_agent(engine, calls):
    entered, release = threading.Event(), threading.Event()

    class Agent:
        def call(self, prompt, **kwargs):
            from types import SimpleNamespace

            calls.append(threading.get_ident())
            entered.set()
            release.wait(10)
            return SimpleNamespace(text="done", cost_usd=0.01)

    engine.registry.get = lambda role, company_state=None: Agent()
    return entered, release


@pytest.mark.parametrize("entry", ["run", "resume", "run_one_pending"])
def test_a_task_the_tick_is_running_is_not_started_again(tmp_path, entry):
    engine, _, _, ticker = _make(tmp_path)
    project, tasks = _seed_project(engine, task_titles=("Only",))
    calls: list[int] = []
    entered, release = _blocking_agent(engine, calls)
    tick = threading.Thread(target=ticker.tick_once)
    tick.start()
    try:
        assert entered.wait(5)
        getattr(ProjectRunner(engine), entry)(project.id)
        assert len(calls) == 1
        assert engine.projects.get_task(tasks[0].id).status == TaskStatus.ACTIVE
    finally:
        release.set()
        tick.join(10)
    assert len(calls) == 1
    assert not is_running(tasks[0].id)


def test_a_stale_task_list_does_not_run_a_finished_task(tmp_path):
    from kompany.core.runner import ProjectRunResult

    engine, _, _, _ = _make(tmp_path)
    project, tasks = _seed_project(engine, task_titles=("Only",))
    engine.projects.update_task_status(tasks[0].id, TaskStatus.COMPLETED, result={})
    ran = ProjectRunner(engine)._execute_task(
        tasks[0], project, ProjectRunResult(project_id=project.id)
    )
    assert ran is False


def test_scanner_leaves_a_live_run_alone(tmp_path):
    engine, _, _, _ = _make(tmp_path)
    _, tasks = _seed_project(engine, task_titles=("Long",))
    task_id = tasks[0].id
    watchdog = Watchdog(
        health_events=engine.health_events,
        projects=engine.projects,
        audit=engine.audit,
        stale_threshold_seconds=60,
    )

    def age(status):
        engine.db.execute(
            "UPDATE tasks SET status = ?, updated_at = datetime('now', '-1 hour') WHERE id = ?",
            (status, task_id),
        )
        engine.db.commit()

    for status in ("active", "stranded_in_progress"):
        age(status)
        with claim(task_id):
            assert watchdog.scan_once() == []
    age("active")
    assert len(watchdog.scan_once()) == 1  # nobody holds it: a dead run


def test_claim_is_exclusive_and_released_on_error():
    with pytest.raises(RuntimeError):
        with claim("k") as won:
            assert won
            with claim("k") as second:
                assert not second
            assert is_running("k")
            raise RuntimeError
    assert not is_running("k")
