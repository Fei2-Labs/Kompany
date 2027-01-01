"""Restore, third round: the nine findings of the second review, through the production paths.

Every restore here runs through ``core/restore_cli.py``: the command-line
restore in its own process, or the dashboard route. Signals between
processes are files, not sleeps.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    data = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("web_dashboard_token", "example-dashboard-token-0123456789abcdef")
        e.db.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', 'in-backup', datetime('now'))")
        e.db.commit()
        b = e.create_backup(label="example")
        e.credentials.delete("web_dashboard_token")
        e.db.execute("UPDATE company_config SET value = 'live' WHERE key = 'example_marker'")
        e.db.commit()
        print(json.dumps(b))
    ''')
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return data, json.loads(out.stdout.strip().splitlines()[-1])


RUN = textwrap.dedent('''
    import json, os, sys
    plan = json.loads(sys.argv[1])
    from kompany.core import restore_cli
    from kompany.state import backup as backup_module
    if plan.get("backup_fails"):
        def failing(self, *a, **k):
            raise {"disk": OSError(28, "No space left on device"), "taken": FileExistsError("a backup named x already exists"),
                   "readonly": PermissionError(13, "Permission denied")}[plan["backup_fails"]]
        backup_module.BackupManager.create_backup = failing
    if plan.get("raw_fails"):
        def raw_failing(*a, **k):
            raise OSError(28, "No space left on device")
        restore_cli._raw_copy = raw_failing
    if plan.get("kill_before_copy"):
        real_check = restore_cli._check_lock
        def check(db, where):
            if where == "before the copy":
                os._exit(17)
            return real_check(db, where)
        restore_cli._check_lock = check
    if plan.get("kill_at") == "mark":
        def write_mark_then_die(*a, **k):
            os._exit(17)
        restore_cli._write_mark = write_mark_then_die
    elif plan.get("kill_at"):
        real_check3 = restore_cli._check_lock
        def check3(db, where):
            if where == plan["kill_at"]:
                os._exit(17)
            return real_check3(db, where)
        restore_cli._check_lock = check3
    if plan.get("lose_after_copy"):
        real_check2 = restore_cli._check_lock
        def check2(db, where):
            if where == "before the checkpoint":
                raise restore_cli.RestoreUnverified("lost on purpose (test)")
            return real_check2(db, where)
        restore_cli._check_lock = check2
    asked = []
    def confirm(sentence):
        asked.append(sentence)
        return sentence
    try:
        r = restore_cli.restore_from_command_line(plan["data"], plan["backup"], after_failed_restore=plan.get("after", False),
                                                  confirm=confirm)
        print(json.dumps({"ok": True, "result": r, "asked": asked}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "text": str(exc), "asked": asked}))
''')


def _run(plan: dict) -> dict:
    out = subprocess.run([sys.executable, "-c", RUN, json.dumps(plan)], capture_output=True, text=True, timeout=300)
    if plan.get("kill_before_copy") or plan.get("kill_at"):
        assert out.returncode == 17, out.stdout + out.stderr
        return {}
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _q(data: Path, sql: str, params=()):
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _marker(data: Path):
    rows = _q(data, "SELECT value FROM company_config WHERE key = 'example_marker'")
    return rows[0][0] if rows else None


def _start():
    return subprocess.run([sys.executable, "-c", "from kompany.core.engine import KompanyEngine; KompanyEngine()"],
                          capture_output=True, text=True, timeout=120)


def _mark(data: Path):
    path = data / ".kompany-restore-pending.json"
    return json.loads(path.read_text()) if path.exists() else None


# --- finding 1: a failed automatic backup is not damage ----------------------------------

@pytest.mark.parametrize("why", ["disk", "taken", "readonly"])
def test_a_failed_automatic_backup_is_a_plain_refusal_never_the_damage_path(folder, why):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "backup_fails": why})
    assert not answer["ok"] and answer["error"] == "RestoreRefused", answer
    assert answer["asked"] == [], "the typed confirmation is only for a damaged database"
    assert "could not be made" in answer["text"] and "damaged" not in answer["text"]
    assert _marker(data) == "live" and _mark(data) is None


def test_the_answer_never_names_another_backup_as_the_automatic_one(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"]})
    assert answer["ok"]
    assert answer["result"]["auto_pre_restore_id"] != backup["id"]
    assert "pre-restore" in answer["result"]["auto_pre_restore_id"]


# --- finding 2: a missing or empty live database stays exactly as it was ----------------

@pytest.mark.parametrize("state", ["missing", "empty"])
def test_a_missing_or_empty_live_database_is_left_exactly_as_it_was(folder, state):
    data, backup = folder
    db = data / "kompany.db"
    for extra in (data / "kompany.db-wal", data / "kompany.db-shm"):
        extra.unlink(missing_ok=True)
    if state == "missing":
        db.unlink()
    else:
        db.write_bytes(b"")
    backups_before = sorted(p.name for p in (data / "backups").iterdir())
    answer = _run({"data": str(data), "backup": backup["id"]})
    assert not answer["ok"] and answer["error"] == "RestoreRefused", answer
    assert ("no live database" if state == "missing" else "is empty") in answer["text"]
    if state == "missing":
        assert not db.exists()
    else:
        assert db.stat().st_size == 0
    assert sorted(p.name for p in (data / "backups").iterdir()) == backups_before


def test_a_failed_raw_copy_changes_nothing(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "raw_fails": True})
    assert not answer["ok"] and "No space left" in answer["text"]
    assert _marker(data) == "live" and _mark(data) is None


# --- finding 3: the mark chain and the rescue ------------------------------------------

def _restored_but_not_checked(data, backup):
    answer = _run({"data": str(data), "backup": backup["id"], "lose_after_copy": True})
    assert answer["ok"] and answer["result"]["restored"] and "after_restore_error" in answer["result"], answer
    assert _marker(data) == "in-backup" and _mark(data)
    return _mark(data)["attempts"][0]["auto_backup_id"]


def test_a_write_after_an_unchecked_restore_is_not_called_damage_and_the_rescue_keeps_it(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.close()
    started = _start()
    assert started.returncode != 0
    assert "happened but was not checked" in started.stderr and "This is not damage" in started.stderr
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert answer["ok"], answer
    safety = answer["result"]["safety_backup_id"]
    assert safety
    meta = json.loads((data / "backups" / f"{safety}.json").read_text())
    kept = sqlite3.connect(meta["path"])
    assert kept.execute("SELECT value FROM company_config WHERE key = 'written_after'").fetchone() == ("x",)
    kept.close()
    assert _marker(data) == "live" and _mark(data) is None
    from kompany.state.backup import BackupManager

    listed = {b["id"]: b for b in BackupManager(data).list_backups()}
    assert listed[safety]["note"] == "unverified state after a restore"


def test_an_interrupted_rescue_keeps_the_chain_and_never_says_unchanged(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.close()
    _run({"data": str(data), "backup": auto, "after": True, "kill_before_copy": True})
    mark = _mark(data)
    assert mark and len(mark["attempts"]) == 2 and mark["attempts"][1]["kind"] == "rescue"
    started = _start()
    assert started.returncode != 0 and "unchanged" not in started.stderr
    assert _mark(data) is not None
    # Running it again gives the same result: checked, old content back, chain gone.
    again = _run({"data": str(data), "backup": auto, "after": True})
    assert again["ok"], again
    assert _marker(data) == "live" and _mark(data) is None


def _write_after(data):
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.close()


def _safety_backups_keep_the_write(data):
    found = []
    for meta_file in (data / "backups").glob("*.json"):
        meta = json.loads(meta_file.read_text())
        if meta.get("label") != "unverified-state-after-restore":
            continue
        kept = sqlite3.connect(meta["path"])
        try:
            found.append(kept.execute("SELECT value FROM company_config WHERE key = 'written_after'").fetchone())
        finally:
            kept.close()
    return found


@pytest.mark.parametrize("step", ["mark", "before the copy", "before the checkpoint", "before the release"])
def test_a_rescue_killed_at_each_step_never_says_unchanged_and_a_second_run_finishes(folder, step):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    _write_after(data)
    _run({"data": str(data), "backup": auto, "after": True, "kill_at": step})
    assert _mark(data) is not None  # the chain stays until a rescue is verified
    assert _safety_backups_keep_the_write(data) == [("x",)]  # the present state was kept before anything else
    started = _start()
    assert "unchanged" not in started.stderr
    if started.returncode != 0:
        again = _run({"data": str(data), "backup": auto, "after": True})
        assert again["ok"], again
    assert _marker(data) == "live" and _mark(data) is None
    assert ("x",) in _safety_backups_keep_the_write(data)  # the first safety backup is never cleaned up


def test_a_second_rescue_after_a_finished_one_is_refused_and_changes_nothing(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    _write_after(data)
    first = _run({"data": str(data), "backup": auto, "after": True})
    assert first["ok"], first
    before = (data / "kompany.db").read_bytes()
    second = _run({"data": str(data), "backup": auto, "after": True})
    assert not second["ok"] and "there is no mark of a restore that was cut off" in second["text"]
    assert (data / "kompany.db").read_bytes() == before and _marker(data) == "live"


def test_equal_row_counts_start_but_are_not_called_fully_checked(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    started = _start()
    assert started.returncode == 0, started.stderr
    assert ("the database passed its check and the key opens it; it cannot be ruled out that content was "
            "changed after the restore") in " ".join(started.stderr.split())
    rows = _q(data, "SELECT detail FROM audit_log WHERE event_type = 'backup.restore_checked_at_start'")
    assert rows and _mark(data) is None


def test_a_rescue_whose_backup_file_is_gone_is_refused_plainly(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    meta = json.loads((data / "backups" / f"{auto}.json").read_text())
    Path(meta["path"]).unlink()
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert not answer["ok"] and "file is gone" in answer["text"]
    assert _mark(data) is not None


def test_a_rescue_over_a_database_that_fails_its_check_keeps_the_raw_copy(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("CREATE TABLE example_bulk (id INTEGER PRIMARY KEY, blob TEXT)")
    conn.executemany("INSERT INTO example_bulk (blob) VALUES (?)", [("b" * 3000,) for _ in range(200)])
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    size = (data / "kompany.db").stat().st_size
    with open(data / "kompany.db", "r+b") as fh:
        fh.seek(size // 2 // 4096 * 4096)
        fh.write(b"\xff" * 4096)
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert answer["ok"], answer
    raw = answer["result"]["safety_raw_copy"]
    assert raw and Path(raw).name.startswith("corrupt-") and Path(raw, "kompany.db").exists()
    manifest = json.loads(Path(raw, "manifest.json").read_text())
    assert manifest["verified"] is False and "state before the rescue" in manifest["note"]
    assert stat.S_IMODE(Path(raw).stat().st_mode) == 0o700
    assert _marker(data) == "live"


def test_doctor_and_status_say_why_without_an_engine(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.close()
    for cmd in (["doctor"], ["status"]):
        out = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", *cmd, "--json"],
                             capture_output=True, text=True, timeout=120)
        assert out.returncode == 1, out.stdout + out.stderr
        report = json.loads(out.stdout)
        assert report["engine"] == "cannot start" and "--after-failed-restore" in report["restore_mark"]["command"]


# --- findings 4 and 9: the dashboard after the copy, and the protected settings --------

@pytest.fixture
def dashboard(folder, monkeypatch):
    from fastapi.testclient import TestClient

    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    data, backup = folder
    e = KompanyEngine()
    e.settings.web_dashboard_token = TOKEN
    e.remember_dashboard_token()
    monkeypatch.setattr(api, "_engine", e)
    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(TOKEN))
    yield e, backup, client
    e.db.close()


def test_a_failure_after_the_copy_is_restored_but_with_the_restart_mark(dashboard, monkeypatch):
    from kompany.core import maintenance, restart_needed

    engine, backup, client = dashboard

    def broken(*_a, **_k):
        raise OSError("example failure after the copy")

    monkeypatch.setattr("kompany.core.restore_cli._after_the_copy", broken)
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 200, r.text
    assert r.json()["restored"] is True and "example failure after the copy" in r.json()["after_restore_error"]
    assert restart_needed.pending_here() is not None and maintenance.active()


def test_an_unexpected_error_before_the_copy_ends_maintenance(dashboard, monkeypatch):
    from kompany.core import maintenance

    engine, backup, client = dashboard

    def broken(*_a, **_k):
        raise OSError("example failure before the copy")

    monkeypatch.setattr("kompany.core.restore_cli._write_mark", broken)
    r = client.post(f"/backups/{backup['id']}/restore")
    assert r.status_code == 500 and "did not happen" in r.json()["detail"]
    assert not maintenance.active()


def test_a_request_that_never_ends_lets_the_restore_refuse_and_end_maintenance(dashboard, monkeypatch):
    from kompany.core import maintenance, restore_cli

    engine, backup, client = dashboard
    monkeypatch.setattr(restore_cli, "MAINTENANCE_WAIT", 0.5)
    from kompany.state.models import Project, ProjectType, Task, TaskStatus

    engine.projects.create(Project(id="p1", name="P", type=ProjectType.OPERATIONAL, assigned_agents=["coo"]))
    engine.projects.create_task(Task(id="t1", project_id="p1", title="Do stuff", assigned_agent="coo",
                                     status=TaskStatus.ACTIVE))
    columns = "SELECT status, retry_count, block_reason FROM tasks WHERE id = 't1'"
    before = tuple(engine.db.execute(columns).fetchone())
    maintenance.request_started()  # a request that does not finish
    try:
        r = client.post(f"/backups/{backup['id']}/restore")
    finally:
        maintenance.request_finished()
    assert r.status_code == 409 and "did not finish in time" in r.json()["detail"]
    assert not maintenance.active()
    assert tuple(engine.db.execute(columns).fetchone()) == before  # not put back in the queue


@pytest.mark.parametrize("where", ["command line", "dashboard"])
def test_the_answer_names_the_protected_settings_that_differ(folder, where, monkeypatch, request):
    data, backup = folder
    if where == "command line":
        result = _run({"data": str(data), "backup": backup["id"]})["result"]
    else:
        engine, backup, client = request.getfixturevalue("dashboard")
        result = client.post(f"/backups/{backup['id']}/restore").json()
    assert result["changed_protected_settings"] == ["web_dashboard_token"]
    assert "Log out everywhere" in result["protected_note"] and "web_dashboard_token" in result["protected_note"]


# --- finding 6: fork while the database lock is held -------------------------------------

@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_child_forked_while_the_database_lock_is_held_refuses_at_once(folder):
    import threading

    from kompany.core.engine import KompanyEngine

    e = KompanyEngine()
    held, release = threading.Event(), threading.Event()

    def hold():
        with e.db.locked():
            held.set()
            release.wait(30)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(10)
    pid = os.fork()
    if pid == 0:
        code = 3
        try:
            e.db.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001
            code = 0 if type(exc).__name__ == "ForkedDatabaseError" else 4
        os._exit(code)
    deadline = time.monotonic() + 20
    status = None
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        time.sleep(0.05)
    release.set()
    t.join(10)
    if status is None or not os.WIFEXITED(status):
        os.kill(pid, 9)
        pytest.fail("the child hung on the inherited lock")
    assert os.WEXITSTATUS(status) == 0
    e.db.close()


# --- finding 7: a new data folder is 0700 --------------------------------------------------

def test_a_new_data_folder_is_0700_and_an_inherited_0775_one_is_left_and_reported(tmp_path, monkeypatch):
    from kompany.core.engine import KompanyEngine

    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    new = tmp_path / "brand-new-data"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(new))
    e = KompanyEngine()
    assert stat.S_IMODE(new.stat().st_mode) == 0o700
    e.db.close()
    old = tmp_path / "inherited"
    old.mkdir()
    os.chmod(old, 0o775)
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(old))
    e2 = KompanyEngine()
    assert stat.S_IMODE(old.stat().st_mode) == 0o775  # not changed
    from kompany.core.doctor import check_file_rights

    assert "chmod 700" in check_file_rights(e2)["fix"]
    e2.db.close()


# --- finding 8: the mark is settled before anything opens the live database ---------------

def test_effective_settings_settles_the_mark_before_any_other_open(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    script = textwrap.dedent('''
        import json, sys
        events = []
        def hook(event, args):
            if event == "sqlite3.connect":
                events.append(str(args[0]))
        sys.addaudithook(hook)
        from kompany.core.effective_settings import load_effective_settings
        load_effective_settings()
        print(json.dumps(events))
    ''')
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    events = [e for e in json.loads(out.stdout.strip().splitlines()[-1]) if "kompany.db" in e]
    assert events and "mode=rw" in events[0], events  # the settle's own check comes first
    assert _mark(data) is None


def test_a_mark_that_does_not_pass_stops_effective_settings_and_changes_nothing(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    before = (data / "kompany.db").read_bytes()
    out = subprocess.run([sys.executable, "-c", "from kompany.core.effective_settings import load_effective_settings; "
                          "load_effective_settings()"], capture_output=True, text=True, timeout=120)
    assert out.returncode != 0 and "RestoreUnverified" in out.stderr
    assert (data / "kompany.db").read_bytes() == before


# --- CISO 6.6 supplement 7: keep the current data, reuse of the safety backup -------------

KEEP = textwrap.dedent('''
    import json, sys
    plan = json.loads(sys.argv[1])
    from kompany.core import restore_cli
    from kompany.state import backup as backup_module
    if plan.get("backup_fails"):
        def failing(self, *a, **k):
            raise OSError(28, "No space left on device")
        backup_module.BackupManager.create_backup = failing
    def confirm(sentence):
        return sentence if plan.get("answer") == "exact" else "something else"
    try:
        r = restore_cli.keep_current(plan["data"], confirm=confirm if plan.get("answer") else None,
                                     interactive=plan.get("interactive", True))
        print(json.dumps({"ok": True, "result": r}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "text": str(exc)}))
''')


def _keep(plan):
    out = subprocess.run([sys.executable, "-c", KEEP, json.dumps(plan)], capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _written_after(data):
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_after', 'x', datetime('now'))")
    conn.commit()
    conn.close()


def _hashes(data: Path) -> dict:
    import hashlib

    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(data.glob("kompany.db*"))}


def _unverified_backups(data: Path) -> list[str]:
    return sorted(p.name for p in (data / "backups").glob("*unverified-state-after-restore*.db"))


def test_keep_current_keeps_the_data_removes_the_mark_and_audits(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _written_after(data)
    answer = _keep({"data": str(data), "answer": "exact"})
    assert answer["ok"], answer
    assert _mark(data) is None
    assert _q(data, "SELECT value FROM company_config WHERE key = 'written_after'") == [("x",)]
    rows = _q(data, "SELECT detail FROM audit_log WHERE event_type = 'backup.unchecked_restore_kept'")
    assert rows and json.loads(rows[0][0])["decision"] == "kept by the operator"
    safety = answer["result"]["safety_backup_id"]
    import hashlib

    meta = json.loads((data / "backups" / f"{safety}.json").read_text())
    assert hashlib.sha256(Path(meta["path"]).read_bytes()).hexdigest() == answer["result"]["safety_backup_sha256"]
    assert "unverified-state-after-restore" in safety
    assert _start().returncode == 0


@pytest.mark.parametrize("case", ["wrong-sentence", "not-a-terminal", "wrong-state", "backup-fails"])
def test_keep_current_is_refused_and_leaves_the_files(folder, case):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    if case != "wrong-state":
        _written_after(data)  # the state where it is allowed
    before = _hashes(data)
    plan = {"data": str(data), "answer": "exact"}
    if case == "wrong-sentence":
        plan["answer"] = "wrong"
    elif case == "not-a-terminal":
        plan["interactive"] = False
    elif case == "backup-fails":
        plan["backup_fails"] = True
    answer = _keep(plan)
    assert not answer["ok"] and answer["error"] == "RestoreRefused", answer
    assert _mark(data) is not None
    if case != "wrong-sentence":  # a wrong sentence keeps the one new safety backup, nothing else
        assert _hashes(data) == before


def test_keep_current_from_the_dashboard_or_the_sdk_does_not_exist_and_restore_refuses(folder):
    from kompany.core.restore_cli import refusal_for_entrance

    assert "kompany restore" in refusal_for_entrance("sdk") and "kompany restore" in refusal_for_entrance("mcp")


def test_wrong_twice_then_right_makes_one_safety_backup(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _written_after(data)
    for _ in range(2):
        assert not _keep({"data": str(data), "answer": "wrong"})["ok"]
    assert _keep({"data": str(data), "answer": "exact"})["ok"]
    assert len(_unverified_backups(data)) == 1


def test_a_database_changed_between_tries_makes_a_second_safety_backup_and_keeps_both(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _written_after(data)
    assert not _keep({"data": str(data), "answer": "wrong"})["ok"]
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('written_later', 'y', datetime('now'))")
    conn.commit()
    conn.close()
    assert _keep({"data": str(data), "answer": "exact"})["ok"]
    assert len(_unverified_backups(data)) == 2


def test_a_changed_safety_backup_file_is_not_used_again(folder):
    data, backup = folder
    _restored_but_not_checked(data, backup)
    _written_after(data)
    assert not _keep({"data": str(data), "answer": "wrong"})["ok"]
    first = _unverified_backups(data)[0]
    with open(data / "backups" / first, "ab") as fh:
        fh.write(b"changed")
    answer = _keep({"data": str(data), "answer": "exact"})
    assert answer["ok"] and answer["result"]["safety_backup_id"] + ".db" != first
    assert len(_unverified_backups(data)) == 2


def test_a_rescue_with_an_unreadable_mark_keeps_the_present_state_and_checks_the_backup(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    (data / ".kompany-restore-pending.json").write_text("{broken")
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert answer["ok"], answer
    assert answer["asked"] and auto in answer["asked"][0] and "raw-" in answer["asked"][0]
    assert answer["result"]["safety_backup_id"] and _marker(data) == "live"


def test_a_rescue_with_an_unreadable_mark_and_a_backup_that_does_not_match_its_checksum_is_refused(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    (data / ".kompany-restore-pending.json").write_text("{broken")
    sidecar = data / "backups" / f"{auto}.json"
    meta = json.loads(sidecar.read_text())
    meta["sha256"] = "0" * 64
    sidecar.write_text(json.dumps(meta))
    answer = _run({"data": str(data), "backup": auto, "after": True})
    assert not answer["ok"] and "checksum" in answer["text"]
    assert _marker(data) == "in-backup"


def test_a_rescue_is_refused_without_an_interactive_terminal(folder):
    data, backup = folder
    auto = _restored_but_not_checked(data, backup)
    out = subprocess.run([sys.executable, "-c", textwrap.dedent('''
        import json, sys
        from kompany.core import restore_cli
        try:
            restore_cli.restore_from_command_line(sys.argv[1], sys.argv[2], after_failed_restore=True,
                                                  confirm=lambda s: s, interactive=False)
            print("restored")
        except Exception as exc:
            print(type(exc).__name__)
    '''), str(data), auto], capture_output=True, text=True, timeout=120)
    assert out.stdout.strip() == "RestoreRefused"
    assert _mark(data) is not None
