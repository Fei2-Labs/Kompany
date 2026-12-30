"""Two protections: a new or switched workspace needs a login, and the bot token is protected.

1. A workspace that is created or switched to on this machine gets a note in
   its data folder: until a dashboard login is set up there, nothing can be
   approved in it from this machine without a login. A first installation
   (never created or switched to) keeps local approval without login.
2. ``telegram_bot_token`` is a protected setting for every entrance;
   ``POST /integrations/telegram/connect`` checks it when the bot changes,
   and connecting again with the same bot and chat list writes no setting.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.config import workspaces
from kompany.core.approval_identity import (
    API,
    CLI,
    DASHBOARD,
    DASHBOARD_LOCAL,
    LOGIN_STEPS,
    MCP,
    SDK,
    TELEGRAM,
    Actor,
    ApprovalRefused,
)
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app as cli_app
from tests.approval_cards import audit_rows, file_card

BASE = "http://127.0.0.1:8000"
LOCAL = {"Origin": BASE}
TOKEN = "example-dashboard-token-0123456789abcdef"
BOT_A = "123456:example-bot-token-a"
BOT_B = "654321:example-bot-token-b"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_WORKSPACES_FILE", str(tmp_path / "workspaces.json"))
    monkeypatch.setenv("KOMPANY_WORKSPACES_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the seeded "default" workspace is ~/.kompany
    return tmp_path


def _engine_for(data_dir: Path, monkeypatch) -> KompanyEngine:
    """The engine a server builds after the switch (its data folder pinned for the test)."""
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(data_dir))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = ""
    monkeypatch.setattr(api, "_engine", e)
    return e


def _local_client():
    return TestClient(api.app, base_url=BASE, client=("127.0.0.1", 51000))


def _approve_locally(engine):
    aid = file_card(engine, "system_alert")
    return _local_client().post(f"/approvals/{aid}/approve", json={}, headers=LOCAL), aid


# --- 1. new and switched workspaces ------------------------------------------------

def _create_and_switch(entrance: str, name: str, monkeypatch, tmp_path) -> Path:
    """Create workspace ``name`` and make it active through ``entrance``."""
    if entrance == "cli":
        runner = CliRunner()
        assert runner.invoke(cli_app, ["workspace", "create", name]).exit_code == 0
        assert runner.invoke(cli_app, ["workspace", "switch", name]).exit_code == 0
    else:
        current = _engine_for(tmp_path / "current", monkeypatch)
        current.settings.web_dashboard_token = TOKEN  # the switch routes themselves need a login
        current.remember_dashboard_token()
        if entrance == "api":
            client = TestClient(api.app, base_url=BASE)
            headers = {"Authorization": f"Bearer {TOKEN}"}
            assert "error" not in client.post("/workspaces", json={"name": name}, headers=headers).json()
            assert "error" not in client.post("/workspaces/switch", json={"name": name}, headers=headers).json()
        elif entrance == "mcp":
            from kompany.interfaces.mcp_dispatch.dispatcher import dispatch_tool

            current.workspace_create(name)
            assert "error" not in dispatch_tool(current, "kompany_workspace_switch", {"name": name})
        elif entrance == "sdk":
            current.workspace_create(name)  # what Kompany().workspace_create calls
            current.workspace_switch(name)
        current.db.close()
    entry = [w for w in workspaces.workspaces_list()["workspaces"] if w["name"] == name][0]
    assert workspaces.workspaces_list()["active"] == name
    return Path(entry["data_dir"])


@pytest.mark.parametrize("entrance", ["api", "mcp", "sdk", "cli"])
def test_a_new_workspace_approves_nothing_locally_until_a_login_is_set_up(registry, monkeypatch, entrance):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    data_dir = _create_and_switch(entrance, "brand-b", monkeypatch, registry)
    assert workspaces.needs_login(data_dir)
    engine = _engine_for(data_dir, monkeypatch)

    r, aid = _approve_locally(engine)

    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert "created or switched to on this machine" in detail
    assert LOGIN_STEPS in detail  # the new user hears how to set up the first login
    assert engine.approvals.get(aid).status.value == "pending"
    assert "created or switched to" in (engine.approval_blocked_reason(engine.approvals.get(aid)) or "")


def test_switching_to_an_existing_workspace_also_needs_a_login(registry, monkeypatch):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    old = registry / "older-workspace"
    old.mkdir()
    workspaces.register("older", str(old))
    assert not workspaces.needs_login(old)
    workspaces.set_active("older")
    engine = _engine_for(old, monkeypatch)
    r, _aid = _approve_locally(engine)
    assert r.status_code == 403


def test_a_first_installation_keeps_local_approval_without_login(registry, monkeypatch):
    engine = _engine_for(registry / "first-install", monkeypatch)
    r, aid = _approve_locally(engine)
    assert r.status_code == 200, r.text
    assert engine.approvals.get(aid).resolved_by == DASHBOARD_LOCAL


def test_with_a_login_set_up_in_the_new_workspace_the_dashboard_approves(registry, monkeypatch):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    data_dir = _create_and_switch("sdk", "brand-c", monkeypatch, registry)
    engine = _engine_for(data_dir, monkeypatch)
    engine.settings.web_dashboard_token = TOKEN
    engine.remember_dashboard_token()
    aid = file_card(engine, "system_alert")
    engine.approve_request(aid, actor=Actor(DASHBOARD))
    assert engine.approvals.get(aid).status.value == "approved"
    # The local browser without login still cannot (with a token set it must log in).
    r, _ = _approve_locally(engine)
    assert r.status_code in (401, 403)


def test_a_switch_that_cannot_mark_the_folder_is_refused(registry, monkeypatch):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    blocked = registry / "a-file-not-a-folder"
    blocked.write_text("x")
    workspaces.register("broken", str(blocked))
    with pytest.raises(workspaces.WorkspaceError, match="Nothing was switched"):
        workspaces.set_active("broken")
    assert workspaces.workspaces_list()["active"] != "broken"


# --- 2. the Telegram bot token is protected ------------------------------------------

@pytest.fixture
def engine(registry, monkeypatch):
    return _engine_for(registry / "bot", monkeypatch)


def _login(engine):
    engine.settings.web_dashboard_token = TOKEN
    engine.remember_dashboard_token()


@pytest.mark.parametrize("login", [False, True], ids=["no_login", "login"])
def test_the_bot_token_is_protected_for_every_entrance(engine, login):
    if login:
        _login(engine)
    for entrance in (API, DASHBOARD_LOCAL, MCP, TELEGRAM):
        with pytest.raises(ApprovalRefused):
            engine.set_credential("telegram_bot_token", BOT_B, actor=Actor(entrance))
        with pytest.raises(ApprovalRefused):
            engine.delete_credential("telegram_bot_token", actor=Actor(entrance))
    with pytest.raises(TypeError):
        engine.set_credential("telegram_bot_token", BOT_B)  # no actor at all
    assert engine.credentials.get("telegram_bot_token") is None
    for entrance in (CLI, SDK):
        engine.set_credential("telegram_bot_token", BOT_A, actor=Actor(entrance))
    assert engine.credentials.get("telegram_bot_token") == BOT_A
    if login:
        engine.set_credential("telegram_bot_token", BOT_B, actor=Actor(DASHBOARD))
        assert engine.credentials.get("telegram_bot_token") == BOT_B
    else:
        with pytest.raises(ApprovalRefused):
            engine.set_credential("telegram_bot_token", BOT_B, actor=Actor(DASHBOARD))
    refusals = [r for r in audit_rows(engine, "approval.refused") if r.get("setting") == "telegram_bot_token"]
    assert refusals and BOT_B not in json.dumps(refusals) and BOT_A not in json.dumps(refusals)


def _fake_getme(monkeypatch, username="example_bot"):
    import io
    import urllib.request

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    calls: list[str] = []

    def urlopen(req, timeout=30):
        calls.append(req.full_url)
        return Response(json.dumps({"ok": True, "result": {"username": username}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return calls


def _connect(client, body, headers):
    return client.post("/integrations/telegram/connect", json=body, headers=headers)


@pytest.mark.parametrize("caller", ["local_browser", "token_caller"])
def test_connect_refuses_a_new_bot_without_a_dashboard_login(engine, monkeypatch, caller):
    engine.set_credential("telegram_bot_token", BOT_A, actor=Actor(CLI))
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    calls = _fake_getme(monkeypatch)
    if caller == "token_caller":
        _login(engine)
        client, headers = TestClient(api.app, base_url=BASE), {"Authorization": f"Bearer {TOKEN}"}
    else:
        client, headers = _local_client(), LOCAL
    r = _connect(client, {"bot_token": BOT_B, "allowed_chat_ids": "111"}, headers)
    assert r.status_code == 403, r.text
    assert calls == []  # refused before calling Telegram
    assert engine.credentials.get("telegram_bot_token") == BOT_A


def test_connect_with_the_same_bot_and_chats_writes_nothing_and_needs_no_login(engine, monkeypatch):
    engine.set_credential("telegram_bot_token", BOT_A, actor=Actor(CLI))
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    before = engine.db.execute("SELECT name, ciphertext, updated_at FROM credential_vault ORDER BY name").fetchall()
    _fake_getme(monkeypatch)
    for body in ({"bot_token": BOT_A, "allowed_chat_ids": "111"}, {"bot_token": "", "allowed_chat_ids": "111"}):
        r = _connect(_local_client(), body, LOCAL)
        assert r.status_code == 200 and r.json()["ok"], r.text
    after = engine.db.execute("SELECT name, ciphertext, updated_at FROM credential_vault ORDER BY name").fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    rows = audit_rows(engine, "integration.connected")
    assert rows[-1]["bot_changed"] is False and rows[-1]["chats_changed"] is False


def test_a_logged_in_dashboard_connects_a_new_bot(engine, monkeypatch):
    engine.set_credential("telegram_bot_token", BOT_A, actor=Actor(CLI))
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    _login(engine)
    _fake_getme(monkeypatch)
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    client = TestClient(api.app, base_url=BASE)
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(TOKEN))
    r = _connect(client, {"bot_token": BOT_B, "allowed_chat_ids": "111"}, {})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert engine.credentials.get("telegram_bot_token") == BOT_B
    updated = [d for d in audit_rows(engine, "credential_vault.updated") if d.get("name") == "telegram_bot_token"]
    assert updated and updated[-1]["entrance"] == DASHBOARD


def test_restore_and_rotation_follow_the_same_rule(engine):
    """A restore or a key rotation replaces the bot token too: same entrances as before."""
    backup = engine.create_backup(label="example")
    for entrance in (API, DASHBOARD_LOCAL, MCP, TELEGRAM):
        with pytest.raises(ApprovalRefused):
            engine.restore_backup(backup["id"], actor=Actor(entrance))
        with pytest.raises(ApprovalRefused):
            engine.rotate_credential_key(Fernet.generate_key().decode(), actor=Actor(entrance))
