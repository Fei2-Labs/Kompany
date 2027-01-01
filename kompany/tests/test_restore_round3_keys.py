"""After an unchecked restore, stored credentials the current key does not open never leave Kompany without a way out.

CISO rulings r312 and r313 (6.3 point 7; supplement 7, readings, point 3): the
key check passes when there are no stored credentials or at least one opens;
the ones that do not open are named (never their contents) in the answer, the
audit, the typed sentence and doctor, and Kompany starts normally. Only when
none opens does the check fail; integrity_check failures go the raw-copy way.

Also: a mark that is valid JSON but no chain of attempts is unreadable (row 2);
``KompanyEngine.restore_backup`` refuses whatever entrance is named; the
command line ends every error in one plain sentence and its prompt before the
typed sentence states no false reason.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from tests.test_restore_round3 import (  # noqa: F401  (the fixture is used by name)
    _keep,
    _mark,
    _marker,
    _restored_but_not_checked,
    _run,
    _start,
    folder,
)


def _put_under_another_key(data: Path, name: str = "openai_api_key") -> None:
    token = Fernet(Fernet.generate_key()).encrypt(b"example value").decode()
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES (?, ?, datetime('now'))",
                 (name, token))
    conn.commit()
    conn.close()


def _break_every_credential(data: Path) -> None:
    conn = sqlite3.connect(str(data / "kompany.db"))
    other = Fernet(Fernet.generate_key())
    for (name,) in conn.execute("SELECT name FROM credential_vault").fetchall():
        conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?",
                     (other.encrypt(b"x").decode(), name))
    conn.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES "
                 "('openai_api_key', ?, datetime('now'))", (other.encrypt(b"y").decode(),))
    conn.commit()
    conn.close()


def _hashes(data: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(data.glob("kompany.db*"))}


def _database_and_key_hashes(data: Path) -> dict:
    files = list(data.glob("kompany.db*")) + [p for p in data.iterdir()
                                               if p.is_file() and (p.name.startswith(".vault") or p.suffix == ".key")]
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def test_an_ordinary_restore_with_a_wrong_key_refuses_before_overwriting(folder):
    """F9 (r337 point 1): a wrong key is a plain refusal, not a damaged database; nothing is written."""
    data, backup = folder
    _break_every_credential(data)
    before = _database_and_key_hashes(data)
    answer = _run({"data": str(data), "backup": backup["id"]})
    assert not answer["ok"] and answer["error"] == "RestoreRefused", answer
    assert answer["asked"] == [], "no confirmation may pass a wrong key"
    assert "none of the stored credentials opens" in answer["text"]
    assert "damaged" not in answer["text"]
    assert _marker(data) == "live" and _mark(data) is None
    assert _database_and_key_hashes(data) == before


DOCTOR = textwrap.dedent('''
    import json
    from kompany.core.doctor import check_stored_credentials
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    node = check_stored_credentials(e)
    try:
        e.credentials.get("openai_api_key")
        error = None
    except Exception as exc:
        error = str(exc)
    print(json.dumps({"node": node, "error": error}))
''')


def _doctor() -> dict:
    out = subprocess.run([sys.executable, "-c", DOCTOR], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# --- row 6 with one credential that does not open --------------------------------------------

def test_row_six_with_one_unopened_credential_can_be_kept_and_starts_normally(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _put_under_another_key(data)  # one more row: the counts differ, and it does not open
    started = _start()
    assert started.returncode != 0 and "openai_api_key" in started.stderr
    kept = _keep({"data": str(data), "answer": "exact"})
    assert kept["ok"], kept
    assert kept["result"]["unopened_credentials"] == ["openai_api_key"]
    assert _mark(data) is None
    rows = sqlite3.connect(str(data / "kompany.db")).execute(
        "SELECT detail FROM audit_log WHERE event_type = 'backup.unchecked_restore_kept'").fetchall()
    assert rows and json.loads(rows[-1][0])["unopened_credentials"] == ["openai_api_key"]
    assert _start().returncode == 0
    report = _doctor()
    assert report["node"]["status"] == "warn" and "openai_api_key" in report["node"]["detail"]
    assert "kompany credential-set openai_api_key" in report["error"]


def test_the_keep_sentence_names_the_unopened_credentials_and_a_sentence_without_them_is_refused(folder):
    from kompany.core.restore_cli import keep_sentence

    data, backup = folder
    _restored_but_not_checked(data, backup)
    _put_under_another_key(data)
    assert "1 of its stored credentials do not open with the current key: openai_api_key" in keep_sentence(
        "r", "/p", ["openai_api_key"])
    wrong = _keep({"data": str(data), "answer": "wrong"})
    assert not wrong["ok"] and "not typed exactly" in wrong["text"]
    assert _mark(data) is not None


def test_row_six_with_one_unopened_credential_can_be_rescued_and_the_answer_names_it(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    _put_under_another_key(data)
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert answer["ok"], answer
    assert answer["result"]["safety_unopened_credentials"] == ["openai_api_key"]
    assert _mark(data) is None and _marker(data) == "live"
    assert _start().returncode == 0


def test_when_no_credential_opens_keep_current_is_refused_and_the_rescue_keeps_a_raw_copy(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    _break_every_credential(data)
    before = _hashes(data)
    kept = _keep({"data": str(data), "answer": "exact"})
    assert not kept["ok"] and "does not pass its check" in kept["text"]
    assert _hashes(data) == before
    started = _start()
    assert started.returncode != 0 and "--after-failed-restore" in started.stderr
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert answer["ok"], answer
    raw = Path(answer["result"]["safety_raw_copy"])
    assert raw.name.startswith("corrupt-") and (raw / "kompany.db").exists()
    assert _start().returncode == 0


def test_a_rescue_with_an_unreadable_mark_writes_back_a_backup_with_one_unopened_credential(folder):
    data, backup = folder
    # The backup itself holds one credential under another key (made like that on purpose).
    conn = sqlite3.connect(backup["path"])
    conn.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('openai_api_key', ?, "
                 "datetime('now'))", (Fernet(Fernet.generate_key()).encrypt(b"y").decode(),))
    conn.commit()
    conn.close()
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    meta["sha256"] = hashlib.sha256(Path(backup["path"]).read_bytes()).hexdigest()
    sidecar.write_text(json.dumps(meta))
    (data / ".kompany-restore-pending.json").write_text("{not json")
    answer = _run({"data": str(data), "backup": backup["id"], "after": True})
    assert answer["ok"], answer
    assert answer["result"]["backup_unopened_credentials"] == ["openai_api_key"]
    assert _mark(data) is None


def test_equal_counts_with_an_unopened_credential_start_and_say_it():
    from kompany.core.restore_cli import settle_rule

    mark = {"attempts": [{"restore_id": "r1", "backup_id": "b1", "table_counts": {"t": 1}}]}
    decision, text = settle_rule(mark, "r1", True, {"t": 1}, ["openai_api_key"])
    assert decision == "start"
    assert "1 stored credentials do not open with the current key: openai_api_key" in text
    assert "the key opens it;" not in text


def test_the_key_check_is_one_place():
    from kompany.core.restore_cli import key_check

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, updated_at TEXT)")
    key = Fernet.generate_key().decode()
    assert key_check(conn, key) == {"total": 0, "unopened": [], "passes": True}
    conn.execute("INSERT INTO credential_vault VALUES ('a', ?, '')", (Fernet(key).encrypt(b"x").decode(),))
    conn.execute("INSERT INTO credential_vault VALUES ('b', ?, '')", (Fernet(Fernet.generate_key()).encrypt(b"x").decode(),))
    assert key_check(conn, key) == {"total": 2, "unopened": ["b"], "passes": True}
    conn.execute("DELETE FROM credential_vault WHERE name = 'a'")
    assert key_check(conn, key) == {"total": 1, "unopened": ["b"], "passes": False}


def test_after_credential_set_the_doctor_note_is_gone(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _put_under_another_key(data)
    assert _keep({"data": str(data), "answer": "exact"})["ok"]
    fix = subprocess.run([sys.executable, "-c", textwrap.dedent('''
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.credentials.set("openai_api_key", "example new value")
    ''')], capture_output=True, text=True, timeout=120)
    assert fix.returncode == 0, fix.stderr
    report = _doctor()
    assert report["node"]["status"] == "ok" and report["error"] is None


def test_a_login_token_that_does_not_open_keeps_every_route_closed(folder, monkeypatch):
    from fastapi.testclient import TestClient

    from kompany.core.effective_settings import load_effective_settings
    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api

    data, _backup = folder
    first = KompanyEngine()
    first.credentials.set("openai_api_key", "example value")
    first.db.close()
    _put_under_another_key(data, "web_dashboard_token")
    engine = KompanyEngine()
    try:
        assert engine.settings.web_dashboard_token  # a random stand-in nobody knows
        monkeypatch.setattr(api, "_engine", engine)
        client = TestClient(api.app, base_url="http://127.0.0.1:8000")
        assert client.get("/status").status_code == 401
        assert client.get("/credentials").status_code == 401
        assert load_effective_settings(None).web_dashboard_token
    finally:
        engine.db.close()


CLOSED = textwrap.dedent('''
    import json, logging, sys
    logging.basicConfig(level=logging.DEBUG)
    from fastapi.testclient import TestClient
    from kompany.core.effective_settings import load_effective_settings
    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api
    seen = "SELECT value, updated_at FROM company_config WHERE key = 'dashboard_token_seen'"
    e = KompanyEngine()
    api._engine = e
    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    for path in ("/status", "/dashboard", "/credentials", "/doctor"):
        client.get(path)
    client.post("/dashboard/login", data={"token": "example wrong token"})
    report = e.doctor()
    e.create_backup(label="example")
    other = load_effective_settings(None).web_dashboard_token
    print(json.dumps({"report": report, "seen": list(e.db.execute(seen).fetchone())}))
    open(sys.argv[1], "w").write(json.dumps([e.settings.web_dashboard_token, other]))
    e.db.close()
''')


def _closed_login(data, tmp_path):
    from kompany.core.engine import KompanyEngine

    first = KompanyEngine()
    first.credentials.set("openai_api_key", "example value")
    first.remember_dashboard_token()
    seen = list(first.db.execute("SELECT value, updated_at FROM company_config WHERE key = "
                                 "'dashboard_token_seen'").fetchone())
    first.db.close()
    _put_under_another_key(data, "web_dashboard_token")
    probe = tmp_path.parent / (tmp_path.name + "-probe.json")  # outside everything that is searched
    out = subprocess.run([sys.executable, "-c", CLOSED, str(probe)], capture_output=True, text=True, timeout=180,
                         cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    return out, json.loads(probe.read_text()), seen


def test_the_stand_in_for_a_login_token_is_never_shown_logged_or_stored(folder, tmp_path):
    data, _backup = folder
    out, values, _seen = _closed_login(data, tmp_path)
    assert len(values) == 2 and all(len(v) >= 32 for v in values) and values[0] != values[1]
    files = [p for root in {data, tmp_path} for p in root.rglob("*") if p.is_file()]
    assert any(p.name == "kompany.db" for p in files)
    for value in values:
        assert value not in out.stdout and value not in out.stderr
        assert [str(p) for p in files if value.encode() in p.read_bytes()] == []


def test_the_record_that_a_login_was_set_stays_as_it_is(folder, tmp_path):
    data, _backup = folder
    out, _values, seen = _closed_login(data, tmp_path)
    assert json.loads(out.stdout.strip().splitlines()[-1])["seen"] == seen and seen[0] == "1"


FOUR_POINTS = (
    "stored dashboard login cannot be opened with the current vault key, so the dashboard and the API are closed",
    "neither the old token nor a token in config.yaml works",
    "run `kompany credential-set web_dashboard_token`",
    "restart Kompany: without that the running engine refuses the new token too",
    "log in with the new token",
)


def test_start_and_doctor_say_the_four_points_and_give_no_wrong_advice(folder, tmp_path):
    data, _backup = folder
    (data / "config.yaml").write_text("web_dashboard_token: example-file-token-0123456789\n")
    out, _values, _seen = _closed_login(data, tmp_path)
    log = " ".join(out.stderr.split())
    nodes = {n["id"]: n for n in json.loads(out.stdout.strip().splitlines()[-1])["report"]["children"]}
    for text in (log, nodes["access"]["detail"], nodes["stored_credentials"]["detail"]):
        for point in FOUR_POINTS:
            assert point in text, (point, text[-900:])
        assert "Remove the web_dashboard_token entry from config.yaml" not in text
        assert "credential-delete" not in text
    assert nodes["access"]["status"] == "fail"
    from kompany.core.doctor import GATE_IGNORED_NODES

    assert {"access", "stored_credentials"} <= GATE_IGNORED_NODES  # no roll-back of an update for this


OLD, FILE, NEW = ("example-old-token-0123456789abcdef", "example-file-token-0123456789abcdef",
                  "example-new-token-0123456789abcdef")


def _answers(engine, *, token=None, cookie=None) -> int:
    from fastapi.testclient import TestClient

    from kompany.interfaces import api

    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    if cookie:
        client.cookies.set("kompany_dashboard_session", cookie)
    return client.get("/status", headers={"Authorization": f"Bearer {token}"} if token else {}).status_code


def test_a_login_that_does_not_open_is_closed_to_every_old_way_until_it_is_set_again(folder, monkeypatch):
    from fastapi.testclient import TestClient

    from kompany.core.approval_identity import Actor, ApprovalRefused
    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    data, _backup = folder
    first = KompanyEngine()
    first.credentials.set("openai_api_key", "example value")
    first.credentials.set("web_dashboard_token", OLD)
    first.db.close()
    engine = KompanyEngine()
    monkeypatch.setattr(api, "_engine", engine)
    old_cookie = _dashboard_session_value(OLD)
    assert _answers(engine, token=OLD) == 200 and _answers(engine, cookie=old_cookie) == 200  # it worked before
    engine.db.close()

    other = Fernet(Fernet.generate_key()).encrypt(OLD.encode()).decode()
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'web_dashboard_token'", (other,))
    conn.commit()
    conn.close()
    (data / "config.yaml").write_text(f"web_dashboard_token: {FILE}\n")

    engine = KompanyEngine()
    monkeypatch.setattr(api, "_engine", engine)
    assert engine.settings._file_dashboard_token == FILE  # the file's token was read, and is not used
    assert _answers(engine) == 401
    assert _answers(engine, token=OLD) == 401
    assert _answers(engine, token=FILE) == 401
    assert _answers(engine, cookie=old_cookie) == 401
    assert engine.dashboard_token_was_set()
    for entrance in ("dashboard-local", "api"):
        with pytest.raises(ApprovalRefused):
            engine.set_credential("web_dashboard_token", NEW, actor=Actor(entrance))
    local = TestClient(api.app, base_url="http://127.0.0.1:8000")
    assert local.post("/credentials", json={"name": "web_dashboard_token", "value": NEW}).status_code in (401, 403)

    done = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", "credential-set",
                           "web_dashboard_token", "--value", NEW], capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _answers(engine, token=NEW) == 401  # the running engine still refuses it: a restart is needed
    engine.db.close()

    engine = KompanyEngine()
    monkeypatch.setattr(api, "_engine", engine)
    try:
        assert _answers(engine, token=NEW) == 200
        assert _answers(engine, token=OLD) == 401 and _answers(engine, token=FILE) == 401
        assert _answers(engine, cookie=old_cookie) == 401
        assert _answers(engine, cookie=_dashboard_session_value(NEW)) == 200
    finally:
        engine.db.close()


def test_the_model_call_that_needs_an_unopened_key_names_the_command(folder):
    from kompany.core.engine import KompanyEngine
    from kompany.state.credentials import CredentialDoesNotOpen

    data, _backup = folder
    first = KompanyEngine()
    first.credentials.set("openai_api_key", "example value")
    first.db.close()
    _put_under_another_key(data, "anthropic_api_key")
    engine = KompanyEngine()
    try:
        with pytest.raises(CredentialDoesNotOpen, match="kompany credential-set anthropic_api_key"):
            engine.llm._get_anthropic_client()
    finally:
        engine.db.close()


# --- F6: odd JSON in the mark ----------------------------------------------------------------

@pytest.mark.parametrize("content", ["{}", '{"attempts": [{}]}', "null", "[]", '{"attempts": "x"}',
                                     '{"attempts": [{"restore_id": 5}]}'])
def test_a_mark_with_valid_json_but_no_chain_is_unreadable(tmp_path, content):
    from kompany.core.restore_cli import read_mark, rescue_command, settle_rule

    (tmp_path / ".kompany-restore-pending.json").write_text(content)
    mark = read_mark(tmp_path)
    assert mark == {"unreadable": True, "attempts": []}
    decision, text = settle_rule(mark, None, True, {})
    assert decision == "refuse" and "cannot be read" in text
    assert "--after-failed-restore" in rescue_command(mark)


def test_a_start_with_an_odd_mark_refuses_and_keeps_the_mark(folder):
    data, _backup = folder
    (data / ".kompany-restore-pending.json").write_text('{"attempts": [{}]}')
    started = _start()
    assert started.returncode != 0 and "cannot be read" in started.stderr
    assert (data / ".kompany-restore-pending.json").exists()


# --- F5: the engine method never restores ---------------------------------------------------------

@pytest.mark.parametrize("entrance", ["cli", "dashboard", "dashboard-local", "api", "mcp", "telegram", "sdk"])
def test_engine_restore_backup_refuses_every_entrance_and_touches_no_file(folder, entrance):
    data, backup = folder
    before = _hashes(data)
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(f'''
        import json
        from kompany.core.approval_identity import Actor
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine()
        try:
            e.restore_backup({backup["id"]!r}, actor=Actor({entrance!r}))
            print("restored")
        except Exception as exc:
            print(type(exc).__name__ + ": " + str(exc))
    ''')], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().startswith("RestoreRefused") and "kompany restore" in out.stdout
    assert _hashes(data) == before
    assert not list((data / "backups").glob("raw-*")) and not (data / ".kompany-restore-pending.json").exists()


# --- F2 and F3: the command line -------------------------------------------------------------------

@pytest.mark.parametrize("error", ["permission", "sqlite", "not-done"])
def test_every_restore_error_on_the_command_line_is_one_plain_sentence(monkeypatch, error):
    from typer.testing import CliRunner

    from kompany.core import restore_cli
    from kompany.core.engine_parts.ops import RestoreNotDone
    from kompany.interfaces.cli import app

    def fail(*a, **k):
        raise {"permission": PermissionError(13, "Permission denied"),
               "sqlite": sqlite3.OperationalError("disk I/O error"),
               "not-done": RestoreNotDone("the restore did not happen (OSError: x). Your data is unchanged; an "
                                          "additional backup (auto-1) was made before the attempt",
                                          OSError("x"), "auto-1")}[error]

    monkeypatch.setattr(restore_cli, "restore_from_command_line", fail)
    result = CliRunner().invoke(app, ["restore", "example-backup"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "unchanged" in result.output


def test_the_prompt_before_the_typed_sentence_states_no_false_reason(monkeypatch, capsys):
    import typer

    from kompany.core import restore_cli
    from kompany.interfaces.cli_parts.runtime import restore

    asked = []

    def keep(data_dir, *, confirm=None, interactive=None):
        asked.append(confirm("I confirm keeping the database as it is after restore r; ..."))
        raise restore_cli.RestoreRefused("example stop; nothing was changed")

    monkeypatch.setattr(restore_cli, "keep_current", keep)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "typed")
    with pytest.raises(typer.Exit):
        restore(backup_id=None, config=None, after_failed_restore=False, keep_current=True, as_json=False)
    assert asked == ["typed"]
    assert "damaged" not in capsys.readouterr().out.lower()


def test_a_blob_credential_does_not_stop_the_start(folder):
    from kompany.core.engine import KompanyEngine
    from kompany.state.credentials import CredentialDoesNotOpen

    data, _backup = folder
    first = KompanyEngine()
    first.credentials.set("openai_api_key", "example value")
    first.credentials.set("anthropic_api_key", "example other value")
    first.db.close()
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'anthropic_api_key'",
                 (sqlite3.Binary(b"\x00\x01\x02"),))
    conn.commit()
    conn.close()
    engine = KompanyEngine()
    try:
        assert "anthropic_api_key" in engine.settings._unopened_credentials
        with pytest.raises(CredentialDoesNotOpen, match="anthropic_api_key"):
            engine.credentials.get("anthropic_api_key")
    finally:
        engine.db.close()


def test_doctor_reads_stored_credentials_through_the_locked_database():
    from types import SimpleNamespace

    from kompany.core.doctor import check_access, check_stored_credentials

    class Result:
        def fetchall(self):
            return []

    class LockedDb:
        @property
        def conn(self):
            raise AssertionError("doctor read through the raw connection")

        def execute(self, sql, params=()):
            assert "credential_vault" in sql
            return Result()

    engine = SimpleNamespace(
        db=LockedDb(),
        settings=SimpleNamespace(vault_key=None, _unopened_credentials=(), web_dashboard_token="example"))
    assert check_stored_credentials(engine)["status"] == "ok"
    assert check_access(engine)["status"] == "ok"
