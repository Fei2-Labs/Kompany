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


def test_a_dashboard_restore_does_not_start_when_a_worker_did_not_stop(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from kompany.core import maintenance
    from kompany.core.engine import EngineStopIncomplete, KompanyEngine
    from kompany.interfaces import api
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    token = "example-dashboard-token-0123456789abcdef"
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    engine = KompanyEngine()
    try:
        engine.initialize_company("Example Co", 1.0)
        engine.settings.web_dashboard_token = token
        engine.remember_dashboard_token()
        backup = engine.create_backup(label="example")
        before = (Path(engine.db.db_path)).read_bytes()

        async def stop():
            raise EngineStopIncomplete("these background workers did not stop: watchdog (RuntimeError: example)")

        started = []

        async def start():
            started.append(True)

        monkeypatch.setattr(engine, "stop", stop)
        monkeypatch.setattr(engine, "start", start)
        monkeypatch.setattr(api, "_engine", engine)
        client = TestClient(api.app, base_url="http://127.0.0.1:8000")
        client.cookies.set("kompany_dashboard_session", _dashboard_session_value(token))
        r = client.post(f"/backups/{backup['id']}/restore")
        assert r.status_code == 409 and "watchdog" in r.json()["detail"] and "did not start" in r.json()["detail"]
        assert not maintenance.active()
        assert started == [True]
        assert Path(engine.db.db_path).read_bytes() == before
    finally:
        engine.db.close()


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
