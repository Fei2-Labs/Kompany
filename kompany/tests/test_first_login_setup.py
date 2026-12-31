"""The first dashboard login is set up in the terminal or in config.yaml.

Login, chat and vault settings (``PROTECTED_CREDENTIALS`` and the vault key)
change only through the dashboard login, the command line or the Python
SDK in the same process. The general settings routes refuse them while no
login is configured, also when a login was configured before and is missing
now, and a token caller (Bearer or ``?token=``) never changes them. The
engine checks this where it writes, so the check holds for every entrance.

Each case runs in three states: no login, a login configured, and a login
seen before but missing now.
"""

from __future__ import annotations

import json
import threading

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from kompany.core.approval_identity import (
    API,
    CLI,
    DASHBOARD,
    DASHBOARD_LOCAL,
    MCP,
    SDK,
    TELEGRAM,
    Actor,
    ApprovalRefused,
)
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from tests.approval_cards import audit_rows

BASE = "http://127.0.0.1:8000"
TOKEN = "example-dashboard-token-0123456789abcdef"
NEW_VALUE = "example-new-value-0123456789abcdefghij"
OLD_VALUE = "example-old-value-0123456789abcdefghij"

SETTINGS = ("web_dashboard_token", "mobile_remote_token", "telegram_chat_id", "telegram_allowed_chat_ids")
STATES = ("no_login", "login", "seen_missing")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = ""
    monkeypatch.setattr(api, "_engine", e)
    return e


def _put_in_state(engine, state: str) -> None:
    if state == "login":
        engine.settings.web_dashboard_token = TOKEN
        engine.remember_dashboard_token()
    elif state == "seen_missing":
        engine.remember_dashboard_token()
        engine.settings.web_dashboard_token = ""
    else:
        engine.settings.web_dashboard_token = ""


def _client() -> TestClient:
    return TestClient(api.app, base_url=BASE, client=("127.0.0.1", 51000))


def _cookie(token: str = TOKEN) -> dict[str, str]:
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    return {"kompany_dashboard_session": _dashboard_session_value(token)}


# How each HTTP caller presents itself.
CALLERS = {
    "local_browser": {"headers": {"Origin": BASE}},  # dashboard-local without a token
    "plain_local_program": {"headers": {}},  # api: no Origin, no token
    "bearer": {"headers": {"Authorization": f"Bearer {TOKEN}"}},  # api
    "query_token": {"headers": {}, "params": {"token": TOKEN}},  # api
    "bearer_and_cookie": {"headers": {"Authorization": f"Bearer {TOKEN}"}, "cookie": True},  # api
}


def _send(client: TestClient, method: str, path: str, caller: dict, body: dict | None = None):
    client.cookies.clear()
    if caller.get("cookie"):
        for k, v in _cookie(caller.get("token", TOKEN)).items():
            client.cookies.set(k, v)
    kwargs = {"headers": caller.get("headers", {}), "params": caller.get("params", {})}
    if body is not None:
        kwargs["json"] = body
    return client.request(method, path, **kwargs)


def _audit_text(engine) -> str:
    rows = engine.db.execute("SELECT action, detail FROM audit_log").fetchall()
    return json.dumps([dict(r) for r in rows])


def _refusals(engine) -> list[dict]:
    return [d for d in audit_rows(engine, "approval.refused") if d.get("action") == "protected_setting"]


def _vault_value(engine, name):
    return engine.credentials.get(name)


# --- the general settings routes --------------------------------------------


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize("name", SETTINGS)
def test_set_route_refuses_without_a_dashboard_login(engine, state, caller, name):
    engine.credentials.set(name, OLD_VALUE)
    _put_in_state(engine, state)
    r = _send(_client(), "POST", "/credentials", CALLERS[caller], {"name": name, "value": NEW_VALUE})
    assert r.status_code in (401, 403), (r.status_code, r.text)
    assert _vault_value(engine, name) == OLD_VALUE
    assert NEW_VALUE not in _audit_text(engine)
    assert OLD_VALUE not in _audit_text(engine)
    if r.status_code == 403:
        rows = _refusals(engine)
        assert rows and rows[-1]["setting"] == name and rows[-1]["change"] == "set"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", sorted(CALLERS))
@pytest.mark.parametrize("name", SETTINGS)
def test_delete_route_refuses_without_a_dashboard_login(engine, state, caller, name):
    engine.credentials.set(name, OLD_VALUE)
    _put_in_state(engine, state)
    r = _send(_client(), "DELETE", f"/credentials/{name}", CALLERS[caller])
    assert r.status_code in (401, 403), (r.status_code, r.text)
    assert _vault_value(engine, name) == OLD_VALUE
    assert OLD_VALUE not in _audit_text(engine)
    if r.status_code == 403:
        rows = _refusals(engine)
        assert rows and rows[-1]["setting"] == name and rows[-1]["change"] == "delete"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_rotate_key_route_refuses_without_a_dashboard_login(engine, state, caller):
    engine.credentials.set("telegram_bot_token", OLD_VALUE)
    _put_in_state(engine, state)
    before = engine.settings.vault_key
    new_key = Fernet.generate_key().decode()
    r = _send(_client(), "POST", "/credentials/rotate-key", CALLERS[caller], {"new_vault_key": new_key})
    assert r.status_code in (401, 403), (r.status_code, r.text)
    assert engine.settings.vault_key == before
    assert _vault_value(engine, "telegram_bot_token") == OLD_VALUE
    assert new_key not in _audit_text(engine)
    if r.status_code == 403:
        rows = [d for d in audit_rows(engine, "approval.refused") if d.get("action") == "vault_key.rotate"]
        assert rows and "kompany vault rotate-key" in rows[-1]["reason"]


def test_without_a_login_no_caller_reaches_the_route_unrefused(engine):
    """In both states without a login every caller is refused by the engine (403)."""
    for state in ("no_login", "seen_missing"):
        _put_in_state(engine, state)
        for caller in CALLERS.values():
            r = _send(_client(), "POST", "/credentials", caller, {"name": "web_dashboard_token", "value": NEW_VALUE})
            assert r.status_code == 403, (state, caller, r.status_code)
            assert "set up in the terminal or in config.yaml" in r.json()["detail"]
    assert _vault_value(engine, "web_dashboard_token") is None
    assert engine.settings.web_dashboard_token == ""


def test_the_refusal_without_a_login_names_the_terminal(engine):
    _put_in_state(engine, "no_login")
    r = _send(_client(), "POST", "/credentials", CALLERS["local_browser"],
              {"name": "web_dashboard_token", "value": NEW_VALUE})
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert "terminal" in detail and "credential-set web_dashboard_token" in detail


@pytest.mark.parametrize("name", SETTINGS)
def test_a_logged_in_dashboard_changes_protected_settings(engine, name):
    engine.credentials.set(name, OLD_VALUE)
    _put_in_state(engine, "login")
    client = _client()
    r = _send(client, "POST", "/credentials", {"headers": {}, "cookie": True}, {"name": name, "value": NEW_VALUE})
    assert r.status_code == 200, r.text
    assert _vault_value(engine, name) == NEW_VALUE
    changed = [d for d in audit_rows(engine, "credential_vault.updated") if d.get("name") == name]
    assert changed and changed[-1]["entrance"] == DASHBOARD
    # A new dashboard token ends the old login; log in with the new one.
    live = NEW_VALUE if name == "web_dashboard_token" else TOKEN
    r = _send(client, "DELETE", f"/credentials/{name}", {"headers": {}, "cookie": True, "token": live})
    assert r.status_code == 200, r.text
    assert _vault_value(engine, name) is None
    deleted = [d for d in audit_rows(engine, "credential_vault.deleted") if d.get("name") == name]
    assert deleted and deleted[-1]["entrance"] == DASHBOARD
    assert NEW_VALUE not in _audit_text(engine) and OLD_VALUE not in _audit_text(engine)


def test_a_logged_in_dashboard_is_told_to_rotate_on_the_command_line(engine):
    engine.credentials.set("telegram_bot_token", OLD_VALUE)
    _put_in_state(engine, "login")
    old_key = engine.settings.vault_key
    new_key = Fernet.generate_key().decode()
    r = _send(_client(), "POST", "/credentials/rotate-key", {"headers": {}, "cookie": True}, {"new_vault_key": new_key})
    assert r.status_code == 403, r.text
    assert "kompany vault rotate-key" in r.json()["detail"]
    assert engine.settings.vault_key == old_key
    assert _vault_value(engine, "telegram_bot_token") == OLD_VALUE
    assert new_key not in _audit_text(engine) and new_key not in r.text


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", ["local_browser", "plain_local_program"])
def test_other_credentials_are_unaffected(engine, state, caller):
    _put_in_state(engine, state)
    cal = CALLERS[caller] if state != "login" else {"headers": {}, "cookie": True}
    r = _send(_client(), "POST", "/credentials", cal, {"name": "custom_base_url", "value": "https://example.com"})
    assert r.status_code == 200, r.text
    assert _vault_value(engine, "custom_base_url") == "https://example.com"


# --- the Telegram connect route -----------------------------------------------


def _patch_getme(monkeypatch):
    import io
    import urllib.request

    def fake_urlopen(req, timeout=30):
        return io.BytesIO(json.dumps({"ok": True, "result": {"username": "example_bot"}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_telegram_connect_cannot_change_the_chat_list_without_a_login(engine, monkeypatch, state, caller):
    _patch_getme(monkeypatch)
    engine.credentials.set("telegram_allowed_chat_ids", "111")
    _put_in_state(engine, state)
    r = _send(_client(), "POST", "/integrations/telegram/connect", CALLERS[caller],
              {"bot_token": "123:example", "allowed_chat_ids": "999"})
    assert r.status_code in (401, 403), (r.status_code, r.text)
    assert _vault_value(engine, "telegram_allowed_chat_ids") == "111"


def test_telegram_connect_with_the_login_changes_the_chat_list(engine, monkeypatch):
    _patch_getme(monkeypatch)
    engine.credentials.set("telegram_allowed_chat_ids", "111")
    _put_in_state(engine, "login")
    r = _send(_client(), "POST", "/integrations/telegram/connect", {"headers": {}, "cookie": True},
              {"bot_token": "123:example", "allowed_chat_ids": "999"})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert _vault_value(engine, "telegram_allowed_chat_ids") == "999"


def test_telegram_connect_without_a_login_keeps_an_unchanged_chat_list(engine, monkeypatch):
    """The bot token is protected too: a new bot needs the login, the same bot does not."""
    _patch_getme(monkeypatch)
    engine.credentials.set("telegram_allowed_chat_ids", "111")
    _put_in_state(engine, "no_login")
    r = _send(_client(), "POST", "/integrations/telegram/connect", CALLERS["local_browser"],
              {"bot_token": "123:example", "allowed_chat_ids": "111"})
    assert r.status_code == 403, r.text
    assert _vault_value(engine, "telegram_bot_token") is None
    engine.credentials.set("telegram_bot_token", "123:example")
    r = _send(_client(), "POST", "/integrations/telegram/connect", CALLERS["local_browser"],
              {"bot_token": "123:example", "allowed_chat_ids": "111"})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert _vault_value(engine, "telegram_bot_token") == "123:example"


# --- backup restore -------------------------------------------------------------


def _changed_after_backup(engine):
    engine.credentials.set("telegram_allowed_chat_ids", "111")
    backup = engine.create_backup(label="example")
    engine.set_credential("telegram_allowed_chat_ids", "222", actor=Actor(CLI))
    return backup


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_restore_route_refuses_without_a_dashboard_login(engine, state, caller):
    backup = _changed_after_backup(engine)
    _put_in_state(engine, state)
    r = _send(_client(), "POST", f"/backups/{backup['id']}/restore", CALLERS[caller])
    assert r.status_code in (401, 403), (r.status_code, r.text)
    assert _vault_value(engine, "telegram_allowed_chat_ids") == "222"
    if r.status_code == 403:
        assert _refusals(engine)[-1]["setting"] == "backup_restore"


@pytest.mark.parametrize("state", ["no_login", "seen_missing"])
def test_restore_route_refuses_also_when_nothing_protected_differs(engine, state):
    engine.credentials.set("telegram_allowed_chat_ids", "111")
    backup = engine.create_backup(label="example")
    engine.set_credential("custom_base_url", "https://example.com", actor=Actor(CLI))
    _put_in_state(engine, state)
    r = _send(_client(), "POST", f"/backups/{backup['id']}/restore", CALLERS["local_browser"])
    assert r.status_code == 403, r.text
    assert "set up in the terminal or in config.yaml" in r.json()["detail"]
    assert _vault_value(engine, "custom_base_url") == "https://example.com"


def test_restore_with_the_login_works_and_says_to_restart(engine):
    backup = _changed_after_backup(engine)
    _put_in_state(engine, "login")
    r = _send(_client(), "POST", f"/backups/{backup['id']}/restore", {"headers": {}, "cookie": True})
    assert r.status_code == 200, r.text
    assert r.json()["restart_required"] is True
    assert "Restart Kompany" in r.json()["note"]
    assert engine.credentials.get("telegram_allowed_chat_ids") == "111"
    restored = audit_rows(engine, "backup.restored")
    assert restored and restored[-1]["entrance"] == DASHBOARD


def test_restore_from_the_terminal(engine):
    backup = _changed_after_backup(engine)
    _put_in_state(engine, "no_login")
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["restart_required"] is True
    assert engine.credentials.get("telegram_allowed_chat_ids") == "111"


def test_the_sdk_entrance_is_refused_by_the_engine_before_anything_happens(engine):
    from kompany.core.restore_cli import SDK_REFUSAL, RestoreRefused

    backup = _changed_after_backup(engine)
    _put_in_state(engine, "no_login")
    with pytest.raises(RestoreRefused) as refused:
        engine.restore_backup(backup["id"], actor=Actor(SDK))
    assert str(refused.value) == SDK_REFUSAL
    assert engine.credentials.get("telegram_allowed_chat_ids") != "111"


@pytest.mark.parametrize("entrance", [API, DASHBOARD_LOCAL, MCP, TELEGRAM])
def test_restore_refuses_other_entrances_in_the_engine(engine, entrance):
    backup = _changed_after_backup(engine)
    _put_in_state(engine, "login")
    with pytest.raises(ApprovalRefused):
        engine._restore_for_dashboard(backup["id"], actor=Actor(entrance))
    assert engine.credentials.get("telegram_allowed_chat_ids") == "222"


def test_restore_needs_an_actor(engine):
    backup = engine.create_backup(label="example")
    with pytest.raises(TypeError):
        engine._restore_for_dashboard(backup["id"], actor=None)


def test_mcp_restore_is_refused(engine):
    from kompany.interfaces.mcp_dispatch import dispatch_tool

    engine.credentials.set("telegram_allowed_chat_ids", "111")
    backup = engine.create_backup(label="example")
    _put_in_state(engine, "login")
    out = dispatch_tool(engine, "kompany_backup_restore", {"backup_id": backup["id"]})
    assert "refused" in json.dumps(out).lower() or "error" in json.dumps(out).lower()
    assert _refusals(engine)[-1]["entrance"] == MCP


def test_the_cli_restore_says_to_restart(engine):
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app as cli_app

    backup = engine.create_backup(label="example")
    engine.db.close()  # the command line restores while no engine runs on the data folder
    result = CliRunner().invoke(cli_app, ["restore", backup["id"]])
    assert result.exit_code == 0, result.output
    assert "Restart Kompany" in " ".join(result.output.split())


def test_restore_keeps_the_note_that_a_token_was_seen(engine):
    backup = engine.create_backup(label="before-any-token")
    engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    assert engine.dashboard_token_was_set()
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert engine.dashboard_token_was_set()
    assert KompanyEngine().dashboard_token_was_set()


def test_restore_keeps_the_note_when_only_the_running_settings_had_a_token(engine):
    backup = engine.create_backup(label="before-any-token")
    engine.db.execute("DELETE FROM company_config WHERE key = 'dashboard_token_seen'")
    engine.db.commit()
    engine._token_seen_cached = False
    engine.settings.web_dashboard_token = TOKEN
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert engine.dashboard_token_was_set()


def test_a_restore_that_fails_after_the_swap_keeps_the_note(engine, monkeypatch):
    backup = engine.create_backup(label="before-any-token")
    engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))

    def fail(*_a, **_k):
        raise OSError("example failure after the swap")

    # The swap is committed; a later step fails. The restore happened, so the
    # answer says "restored" and names the failed step (it is no exception).
    monkeypatch.setattr(type(engine), "_rebind_after_restore", fail)
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["restored"] is True
    assert "example failure after the swap" in result["after_restore_error"]
    assert KompanyEngine().dashboard_token_was_set()


def _pause_the_swap(engine, monkeypatch):
    """Make the file swap of a restore wait until the test lets it go."""
    entered, release = threading.Event(), threading.Event()
    from kompany.core import restore_cli as _rc
    original = _rc._swap

    def slow_swap(prepared, live):
        entered.set()
        assert release.wait(10)
        return original(prepared, live)

    monkeypatch.setattr("kompany.core.restore_cli._swap", slow_swap)
    return entered, release


def test_a_first_token_set_during_a_restore_waits_and_is_kept(engine, monkeypatch):
    """A restore is running; a first token is set in the same process meanwhile."""
    backup = engine.create_backup(label="before-any-token")
    assert not engine.dashboard_token_was_set()
    entered, release = _pause_the_swap(engine, monkeypatch)
    errors: list[BaseException] = []

    def restore():
        try:
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def first_token():
        try:
            engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_restore = threading.Thread(target=restore)
    t_restore.start()
    assert entered.wait(10)
    t_token = threading.Thread(target=first_token)
    t_token.start()
    t_token.join(0.5)
    assert t_token.is_alive(), "the token write must wait for the restore"
    release.set()
    t_restore.join(10)
    t_token.join(10)
    # The token write waited; after the restore this process refuses it
    # plainly until the restart. Nothing vanished without an error.
    from kompany.core.restart_needed import RestartRequired

    assert len(errors) == 1 and isinstance(errors[0], RestartRequired), errors
    assert engine.credentials.get("web_dashboard_token") is None


def test_two_restores_at_once_run_one_after_the_other(engine, monkeypatch):
    first = engine.create_backup(label="first")
    second = engine.create_backup(label="second")
    entered, release = _pause_the_swap(engine, monkeypatch)
    results: list[str] = []
    errors: list[BaseException] = []

    def restore(backup_id):
        try:
            results.append(engine._restore_for_dashboard(backup_id, actor=Actor(CLI))["id"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=restore, args=(first["id"],))
    t1.start()
    assert entered.wait(10)
    t2 = threading.Thread(target=restore, args=(second["id"],))
    t2.start()
    t2.join(0.5)
    assert t2.is_alive(), "the second restore must wait"
    assert results == []
    release.set()
    t1.join(10)
    t2.join(10)
    # The second restore waited, then is refused until the restart.
    from kompany.core.restart_needed import RestartRequired

    assert results == [first["id"]]
    assert len(errors) == 1 and isinstance(errors[0], RestartRequired), errors


# --- other engine objects for the same data folder in this process ----------------


def _simulated_restart() -> None:
    """After a restore the process refuses until it is restarted; a new process starts clean."""
    from kompany.core.restart_needed import _reset_for_tests

    _reset_for_tests()


def _run(target, *args):
    """Run ``target`` in a thread; return the thread and a list that gets its result or error."""
    out: list = []

    def go():
        try:
            out.append(("ok", target(*args)))
        except BaseException as exc:  # noqa: BLE001
            out.append(("error", exc))

    thread = threading.Thread(target=go)
    thread.start()
    return thread, out


def _restore_kwargs_runner(engine):
    return lambda backup_id: engine._restore_for_dashboard(backup_id, actor=Actor(CLI))


def _no_write_vanished(name_engine_factory):
    fresh = name_engine_factory()
    try:
        return fresh.credentials.get("web_dashboard_token"), fresh.dashboard_token_was_set()
    finally:
        fresh.db.close()


@pytest.mark.parametrize("close_second", [False, True], ids=["left_open", "closed"])
def test_a_first_token_through_an_engine_made_before_the_restore_is_refused_not_lost(
    engine, monkeypatch, close_second
):
    backup = engine.create_backup(label="before-any-token")
    second = KompanyEngine()  # e.g. a second SDK object for the same data folder
    entered, release = _pause_the_swap(engine, monkeypatch)
    t_restore, restored = _run(_restore_kwargs_runner(engine), backup["id"])
    assert entered.wait(10)
    t_write, written = _run(lambda: second.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI)))
    t_write.join(0.5)
    assert t_write.is_alive(), "the write through the other engine must wait for the restore"
    t_close = None
    if close_second:
        # The restore holds every database object of the folder still, so the
        # close waits for it too; it runs in its own thread.
        t_close, _closed = _run(second.db.close)
    release.set()
    t_restore.join(20)
    t_write.join(20)
    if t_close is not None:
        t_close.join(20)
        assert not t_close.is_alive()
    assert written and written[0][0] == "error", written
    from kompany.core.approval_identity import EngineOutdated

    assert isinstance(written[0][1], EngineOutdated)
    assert "a backup was restored meanwhile" in str(written[0][1])
    if close_second:
        # Nothing else holds the file: the restore succeeds and the refusal is audited.
        assert restored and restored[0][0] == "ok", restored
        assert restored[0][1]["restart_required"] is True
        later = KompanyEngine()
        refusals = [d for d in _refusals(later) if "restored meanwhile" in d.get("reason", "")]
        assert refusals and refusals[-1]["setting"] == "web_dashboard_token"
        later.db.close()
    else:
        # The other connection stays open over the swap: the restore itself may fail
        # (an older fault of restore), but it fails with an error, not silently.
        assert restored and (restored[0][0] == "ok" or isinstance(restored[0][1], Exception)), restored
    second.db.close()
    engine.db.close()
    written.clear()
    restored.clear()
    import subprocess
    import sys

    # Read the file from a fresh process: after a failed restore this process
    # may still hold connections from before the swap (an older fault of restore).
    query = (
        "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
        "print(c.execute(\"SELECT count(*) FROM credential_vault WHERE name='web_dashboard_token'\").fetchone()[0])"
    )
    out = subprocess.run([sys.executable, "-c", query, str(engine.settings.data_dir / "kompany.db")],
                         capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    row = None if out.stdout.strip() == "0" else out.stdout
    assert row is None  # refused, so nothing was written and nothing vanished


@pytest.mark.parametrize("close_second", [False, True], ids=["left_open", "closed"])
def test_an_engine_made_during_a_restore_waits_and_its_first_token_is_kept(engine, monkeypatch, close_second):
    backup = engine.create_backup(label="before-any-token")
    entered, release = _pause_the_swap(engine, monkeypatch)
    t_restore, restored = _run(_restore_kwargs_runner(engine), backup["id"])
    assert entered.wait(10)
    t_open, opened = _run(KompanyEngine)
    t_open.join(0.5)
    assert t_open.is_alive(), "opening an engine for the folder must wait for the restore"
    release.set()
    t_restore.join(20)
    t_open.join(20)
    assert restored and restored[0][0] == "ok", restored
    assert opened and opened[0][0] == "ok", opened
    second = opened[0][1]
    from kompany.core.restart_needed import RestartRequired

    with pytest.raises(RestartRequired):  # refused plainly until the restart, not lost
        second.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    _simulated_restart()
    second.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    if close_second:
        second.db.close()
    token, seen = _no_write_vanished(KompanyEngine)
    assert token == TOKEN and seen


def test_a_restore_through_an_outdated_engine_is_refused(engine):
    first_backup = engine.create_backup(label="one")
    second = KompanyEngine()
    second.db.close()  # its connection is closed; the object is still outdated after the restore
    engine._restore_for_dashboard(first_backup["id"], actor=Actor(CLI))
    from kompany.core.approval_identity import EngineOutdated

    with pytest.raises(EngineOutdated):
        second._restore_for_dashboard(first_backup["id"], actor=Actor(CLI))
    from kompany.core.approval_identity import VaultKeyRotationRefused
    from kompany.core.restart_needed import RestartRequired

    # The rotation checks the entrance first and refuses in the engine: either
    # refusal is right here (item 1 rebuilds the rotation).
    with pytest.raises((EngineOutdated, RestartRequired, VaultKeyRotationRefused)):
        second.rotate_credential_key(Fernet.generate_key().decode(), actor=Actor(CLI))
    # The engine that restored refuses until the restart, then works.

    with pytest.raises(RestartRequired):
        engine.set_credential("telegram_allowed_chat_ids", "333", actor=Actor(CLI))
    _simulated_restart()
    engine.set_credential("telegram_allowed_chat_ids", "333", actor=Actor(CLI))
    assert engine.credentials.get("telegram_allowed_chat_ids") == "333"
    # An engine opened again is current.
    again = KompanyEngine()
    again.set_credential("telegram_allowed_chat_ids", "444", actor=Actor(CLI))


def test_a_restore_whose_swap_failed_does_not_count(engine, monkeypatch):
    """A failed swap changes nothing (one SQLite transaction), so no engine is outdated."""
    from kompany.core.engine_parts.ops import RestoreNotDone

    backup = engine.create_backup(label="example")
    second = KompanyEngine()

    def fail(_prepared, _live):
        raise OSError("example failure in the swap")

    monkeypatch.setattr("kompany.core.restore_cli._swap", fail)
    with pytest.raises(RestoreNotDone):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    second.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))


def test_a_restore_refused_before_the_swap_does_not_count(engine):
    backup = engine.create_backup(label="example")
    second = KompanyEngine()
    with pytest.raises(ApprovalRefused):
        engine._restore_for_dashboard(backup["id"], actor=Actor(MCP))
    with pytest.raises(FileNotFoundError):
        engine._restore_for_dashboard("no-such-backup", actor=Actor(CLI))
    second.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    assert second.credentials.get("web_dashboard_token") == TOKEN


def test_another_data_folder_is_not_blocked(engine, monkeypatch, tmp_path):
    backup = engine.create_backup(label="example")
    own = engine.settings.data_dir
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "other-folder"))
    other = KompanyEngine()
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(own))
    entered, release = _pause_the_swap(engine, monkeypatch)
    t_restore, restored = _run(_restore_kwargs_runner(engine), backup["id"])
    assert entered.wait(10)
    try:
        t_write, written = _run(lambda: other.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI)))
        t_write.join(10)
        assert not t_write.is_alive(), "another data folder must not wait"
        assert written[0][0] == "ok", written
    finally:
        release.set()
        t_restore.join(20)
    assert restored[0][0] == "ok", restored


def _lock_is_free(engine) -> bool:
    lock = engine._protected_settings_lock()
    got: list[bool] = []

    def probe():
        ok = lock.acquire(timeout=2)
        got.append(ok)
        if ok:
            lock.release()

    t = threading.Thread(target=probe)
    t.start()
    t.join(5)
    return got == [True]


def test_the_lock_is_free_after_every_error(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    second = KompanyEngine()
    with pytest.raises(ApprovalRefused):
        engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(API))
    assert _lock_is_free(engine)
    with pytest.raises(ApprovalRefused):
        engine._restore_for_dashboard(backup["id"], actor=Actor(MCP))
    assert _lock_is_free(engine)
    with pytest.raises(FileNotFoundError):
        engine._restore_for_dashboard("no-such-backup", actor=Actor(CLI))
    assert _lock_is_free(engine)
    original = engine.audit.record

    def failing_record(event_type, *args, **kwargs):
        if event_type == "credential_vault.updated":
            raise RuntimeError("example audit failure")
        return original(event_type, *args, **kwargs)

    monkeypatch.setattr(engine.audit, "record", failing_record)
    with pytest.raises(RuntimeError):
        engine.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    monkeypatch.setattr(engine.audit, "record", original)
    assert _lock_is_free(engine)
    from kompany.core import restore_cli as _rc
    real_swap = _rc._swap
    monkeypatch.setattr("kompany.core.restore_cli._swap", lambda _p, _l: (_ for _ in ()).throw(OSError("example")))
    from kompany.core.engine_parts.ops import RestoreNotDone

    with pytest.raises(RestoreNotDone):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    monkeypatch.setattr("kompany.core.restore_cli._swap", real_swap)
    assert _lock_is_free(engine)
    # The swap did not happen, so the other engine object is not outdated.
    second.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    assert _lock_is_free(engine)


def test_the_folder_lock_is_shared_by_path(engine, tmp_path):
    from kompany.core.data_folder import data_folder

    folder = engine.settings.data_dir
    assert data_folder(folder) is data_folder(str(folder) + "/.")
    assert data_folder(folder) is not data_folder(tmp_path / "elsewhere")


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs fork")
def test_a_forked_child_does_not_inherit_a_held_lock(engine):
    import os

    lock = engine._protected_settings_lock()
    held, done = threading.Event(), threading.Event()

    def hold():
        with lock:
            held.set()
            done.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(10)
    try:
        pid = os.fork()
        if pid == 0:  # child: the holding thread does not exist here
            ok = engine._protected_settings_lock().acquire(timeout=2)
            os._exit(0 if ok else 1)
        _, status = os.waitpid(pid, 0)
        assert os.WEXITSTATUS(status) == 0
    finally:
        done.set()
        t.join(10)


# --- the thread that runs a restore, and spellings of one folder --------------------


def _inside_the_swap(engine, monkeypatch, action):
    """Run ``action()`` in the restoring thread, inside the file swap; return what it gave."""
    seen: list = []
    from kompany.core import restore_cli as _rc
    original = _rc._swap

    def swap(prepared, live):
        try:
            seen.append(("ok", action()))
        except BaseException as exc:  # noqa: BLE001
            seen.append(("error", exc))
        return original(prepared, live)

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    return seen


def _token_rows_from_a_fresh_process(engine) -> int:
    import subprocess
    import sys

    query = (
        "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
        "print(c.execute(\"SELECT count(*) FROM credential_vault WHERE name='web_dashboard_token'\").fetchone()[0])"
    )
    out = subprocess.run([sys.executable, "-c", query, str(engine.settings.data_dir / "kompany.db")],
                         capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    return int(out.stdout.strip())


@pytest.mark.parametrize("close_nested", [False, True], ids=["left_open", "closed"])
def test_an_engine_opened_inside_the_swap_is_refused_at_once(engine, monkeypatch, close_nested):
    backup = engine.create_backup(label="before-any-token")

    def open_and_write():
        nested = KompanyEngine()  # e.g. a Kompany() SDK object made by code the restore calls
        nested.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
        if close_nested:
            nested.db.close()
        return nested

    seen = _inside_the_swap(engine, monkeypatch, open_and_write)
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert seen and seen[0][0] == "error", seen
    assert "restore of this data folder is running in this same thread" in str(seen[0][1])
    from kompany.core.approval_identity import RestoreRunning

    assert isinstance(seen[0][1], RestoreRunning)
    assert result["restart_required"] is True
    engine.db.close()
    assert _token_rows_from_a_fresh_process(engine) == 0
    _simulated_restart()
    after = KompanyEngine()  # after the restore and a restart, opening works again
    after.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    assert after.dashboard_token_was_set()


def test_a_protected_change_and_a_second_restore_in_the_restoring_thread_are_refused(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    seen_change = _inside_the_swap(
        engine, monkeypatch, lambda: engine.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    )
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert seen_change and seen_change[0][0] == "error", seen_change
    assert "running in this same thread" in str(seen_change[0][1])
    monkeypatch.undo()
    _simulated_restart()
    seen_restore = _inside_the_swap(
        engine, monkeypatch, lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    )
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert seen_restore and seen_restore[0][0] == "error", seen_restore
    from kompany.core.approval_identity import RestoreRunning

    assert isinstance(seen_change[0][1], RestoreRunning) and isinstance(seen_restore[0][1], RestoreRunning)
    # The restore's own work went on, and after a restart everything works again.
    _simulated_restart()
    engine.set_credential("telegram_chat_id", "2", actor=Actor(CLI))
    assert engine.credentials.get("telegram_chat_id") == "2"


def test_the_restoring_thread_is_forgotten_after_a_failed_restore(engine, monkeypatch):
    backup = engine.create_backup(label="example")

    def fail(_prepared, _live):
        raise OSError("example failure in the swap")

    monkeypatch.setattr("kompany.core.restore_cli._swap", fail)
    from kompany.core.engine_parts.ops import RestoreNotDone

    with pytest.raises(RestoreNotDone):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert engine._data_folder().restoring_thread is None
    KompanyEngine().set_credential("telegram_chat_id", "1", actor=Actor(CLI))


def test_other_threads_still_wait_during_a_restore(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    entered, release = _pause_the_swap(engine, monkeypatch)
    t_restore, restored = _run(_restore_kwargs_runner(engine), backup["id"])
    assert entered.wait(10)
    t_open, opened = _run(KompanyEngine)
    t_open.join(0.5)
    assert t_open.is_alive()
    release.set()
    t_restore.join(20)
    t_open.join(20)
    assert restored[0][0] == "ok" and opened[0][0] == "ok", (restored, opened)


def test_a_link_to_the_folder_shares_its_state(engine, tmp_path):
    from kompany.core.data_folder import data_folder

    real = engine.settings.data_dir
    link = tmp_path / "link-to-data"
    link.symlink_to(real, target_is_directory=True)
    assert data_folder(link) is data_folder(real)
    assert data_folder(link) is data_folder(str(real))


def test_two_spellings_with_the_same_identity_share_the_state(tmp_path, monkeypatch):
    """Upper and lower case on a case-insensitive file system: one directory, one identity."""
    import os as real_os

    from kompany.core import data_folder as module

    upper, lower = tmp_path / "Company-Data", tmp_path / "company-data"
    upper.mkdir()
    lower.mkdir()  # on this file system two directories; the faked stat makes them one, as on macOS
    true_stat = real_os.stat
    same = true_stat(upper)

    def fake_stat(path, *args, **kwargs):
        if str(path).lower() == str(upper).lower():
            return same
        return true_stat(path, *args, **kwargs)

    monkeypatch.setattr(module.os, "stat", fake_stat)
    assert module.data_folder(upper) is module.data_folder(lower)


def test_two_different_folders_stay_apart(tmp_path):
    from kompany.core.data_folder import data_folder, folder_key

    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    assert data_folder(one) is not data_folder(two)
    assert folder_key(one)[0] == "inode"
    missing = tmp_path / "not-made-yet"
    assert folder_key(missing) == ("path", str(missing.resolve()))


def test_a_folder_made_again_gets_a_new_state(tmp_path):
    from kompany.core.data_folder import data_folder

    folder = tmp_path / "again"
    folder.mkdir()
    keep = folder / "keep"  # keep the old inode in use so it cannot be handed out again at once
    keep.mkdir()
    first = data_folder(folder)
    moved = tmp_path / "moved-away"
    folder.rename(moved)
    folder.mkdir()
    assert data_folder(folder) is not first
    assert data_folder(moved) is first


# --- a write that is rolled back ---------------------------------------------------


def test_a_rolled_back_write_leaves_the_running_settings_as_they_were(engine, monkeypatch):
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    original = engine.audit.record

    def failing_record(event_type, *args, **kwargs):
        if event_type == "credential_vault.updated":
            raise RuntimeError("example audit failure")
        return original(event_type, *args, **kwargs)

    monkeypatch.setattr(engine.audit, "record", failing_record)
    for name, before in (("telegram_allowed_chat_ids", "111"), ("web_dashboard_token", "")):
        with pytest.raises(RuntimeError):
            engine.set_credential(name, NEW_VALUE, actor=Actor(CLI))
        assert str(getattr(engine.settings, name) or "") == before
        assert (engine.credentials.get(name) or "") == before
    assert not engine.dashboard_token_was_set()
    monkeypatch.setattr(engine.audit, "record", original)
    engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    assert engine.dashboard_token_was_set()


def test_a_rotation_through_the_engine_changes_nothing(engine):
    from kompany.core.approval_identity import VaultKeyRotationRefused

    engine.set_credential("telegram_bot_token", OLD_VALUE, actor=Actor(CLI))
    old_key = engine.settings.vault_key
    with pytest.raises(VaultKeyRotationRefused):
        engine.rotate_credential_key(Fernet.generate_key().decode(), actor=Actor(CLI))
    assert engine.settings.vault_key == old_key
    assert engine.credentials.get("telegram_bot_token") == OLD_VALUE


# --- the engine, for every entrance ---------------------------------------------


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name", SETTINGS)
def test_engine_refuses_token_callers_and_local_browsers(engine, state, name):
    _put_in_state(engine, state)
    for entrance in (API, DASHBOARD_LOCAL, MCP, TELEGRAM):
        with pytest.raises(ApprovalRefused):
            engine.set_credential(name, NEW_VALUE, actor=Actor(entrance))
        with pytest.raises(ApprovalRefused):
            engine.delete_credential(name, actor=Actor(entrance))
        with pytest.raises(ApprovalRefused):
            engine.rotate_credential_key(Fernet.generate_key().decode(), actor=Actor(entrance))
    assert _vault_value(engine, name) is None


@pytest.mark.parametrize("state", ["no_login", "seen_missing"])
def test_engine_refuses_a_dashboard_actor_when_no_login_is_configured(engine, state):
    """The login may be gone between the route's check and the write."""
    _put_in_state(engine, state)
    for name in SETTINGS:
        with pytest.raises(ApprovalRefused):
            engine.set_credential(name, NEW_VALUE, actor=Actor(DASHBOARD))
        assert _vault_value(engine, name) is None
    with pytest.raises(ApprovalRefused):
        engine.rotate_credential_key(Fernet.generate_key().decode(), actor=Actor(DASHBOARD))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("entrance", [CLI, SDK])
def test_the_terminal_and_the_sdk_stay_the_way_back(engine, state, entrance):
    _put_in_state(engine, state)
    for name in SETTINGS:
        engine.set_credential(name, NEW_VALUE, actor=Actor(entrance))
        assert _vault_value(engine, name) == NEW_VALUE
        engine.delete_credential(name, actor=Actor(entrance))
        assert _vault_value(engine, name) is None
    rows = [d for d in audit_rows(engine, "credential_vault.updated") if d.get("name") in SETTINGS]
    assert rows and all(d["entrance"] == entrance for d in rows)
    assert NEW_VALUE not in _audit_text(engine)


def test_the_cli_command_sets_the_first_token(engine, tmp_path):
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app as cli_app

    _put_in_state(engine, "seen_missing")
    result = CliRunner().invoke(cli_app, ["credential-set", "web_dashboard_token"], input=f"{TOKEN}\n")
    assert result.exit_code == 0, result.output
    again = KompanyEngine()
    assert again.settings.web_dashboard_token == TOKEN


def test_a_login_removed_between_the_route_and_the_write_is_refused(engine, monkeypatch):
    """The route sees a valid cookie; before the write the login is gone."""
    import kompany.interfaces.api_guard as guard

    _put_in_state(engine, "login")
    original = guard.request_actor

    def actor_then_token_gone(request):
        actor = original(request)
        engine.settings.web_dashboard_token = ""
        return actor

    monkeypatch.setattr(guard, "request_actor", actor_then_token_gone)
    r = _send(_client(), "POST", "/credentials", {"headers": {}, "cookie": True},
              {"name": "telegram_allowed_chat_ids", "value": "999"})
    assert r.status_code == 403, r.text
    assert _vault_value(engine, "telegram_allowed_chat_ids") is None
    assert _refusals(engine)[-1]["entrance"] == DASHBOARD


def test_requests_at_the_same_time_are_all_refused(engine):
    _put_in_state(engine, "no_login")
    barrier = threading.Barrier(8)
    codes: list[int] = []

    def go(i):
        client = _client()
        barrier.wait()
        r = client.post("/credentials", json={"name": "web_dashboard_token", "value": f"{NEW_VALUE}{i}"},
                        headers={"Origin": BASE})
        codes.append(r.status_code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [403] * 8
    assert _vault_value(engine, "web_dashboard_token") is None
    assert len([d for d in _refusals(engine) if d["setting"] == "web_dashboard_token"]) == 8
