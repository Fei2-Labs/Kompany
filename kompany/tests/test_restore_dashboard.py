"""Restore from the logged-in dashboard (design v10, "从面板恢复")."""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = TOKEN
    e.remember_dashboard_token()
    e.db.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', 'in-backup', datetime('now'))")
    e.db.commit()
    backup = e.create_backup(label="example")
    e.db.execute("UPDATE company_config SET value = 'live' WHERE key = 'example_marker'")
    e.db.commit()
    monkeypatch.setattr(api, "_engine", e)
    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(TOKEN))
    yield e, backup, client
    e.db.close()


def _marker(engine) -> str:
    return engine.db.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()["value"]


def test_the_dashboard_restores_and_stays_in_maintenance_until_the_restart(setup):
    from kompany.core import maintenance

    engine, backup, client = setup
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 200, r.text
    assert r.json()["restored"] is True and len(r.json()["sqlite_copies"]) == 1
    assert _marker(engine) == "in-backup"
    assert maintenance.active()
    later = client.get("/status")
    assert later.status_code == 200 and later.json()["restart_required"] is True  # the banner still reads it
    blocked = client.get("/backups")
    assert blocked.status_code == 503 and "restart Kompany" in blocked.json()["detail"]


def test_a_refusal_before_anything_changed_ends_the_maintenance_state(setup):
    from kompany.core import maintenance

    engine, backup, client = setup
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sqlite3, sys
        c = sqlite3.connect(sys.argv[1]); c.execute("SELECT 1").fetchone()
        print("open", flush=True); sys.stdin.readline()
    '''), str(engine.db.db_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        r = client.post(f"/backups/{backup['id']}/restore")
    finally:
        holder.communicate("done\n", timeout=60)
    assert r.status_code == 409, r.text
    assert not maintenance.active()
    assert _marker(engine) == "live"
    assert client.get("/status").status_code == 200


@pytest.mark.parametrize("copies", [[], ["/a/libsqlite3.so", "/b/python"]], ids=["none", "two"])
def test_not_exactly_one_sqlite_refuses_and_names_the_command(setup, monkeypatch, copies):
    from kompany.state import sqlite_count

    engine, backup, client = setup
    monkeypatch.setattr(sqlite_count, "sqlite_copies", lambda skip=None: copies)
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 409 and "kompany restore" in r.json()["detail"], r.text
    assert _marker(engine) == "live"


def test_a_system_where_the_dashboard_restore_is_not_tested_names_the_command(setup, monkeypatch):
    from kompany.core import restore_cli

    engine, backup, client = setup
    monkeypatch.setattr(restore_cli, "DASHBOARD_TESTED_PLATFORMS", ())
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 409 and "kompany restore" in r.json()["detail"]


def test_the_sdk_refuses_and_touches_nothing(setup):
    from kompany.core.restore_cli import SDK_REFUSAL, RestoreRefused
    from kompany.interfaces.sdk import Kompany

    engine, backup, _client = setup
    sdk = Kompany()
    with pytest.raises(RestoreRefused) as refused:
        sdk.restore_backup(backup["id"])
    assert str(refused.value) == SDK_REFUSAL and "stop all Kompany programs" in SDK_REFUSAL
    assert not (engine.settings.data_dir / ".kompany-restore-pending.json").exists()
    assert not list((engine.settings.data_dir / "backups").glob("raw-*"))
