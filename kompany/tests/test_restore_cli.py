"""The command-line restore (design v9, section 9): order, raw copy, mark, lock checks.

Every restore here runs ``kompany restore`` in its own process, as a person
would, with no other Kompany program on the data folder.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

CLI = [sys.executable, "-c", "import sys; from kompany.interfaces.cli import app; sys.argv[0] = 'kompany'; app()"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    data = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("openai_api_key", "example-key-1")
        e.db.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', 'in-backup', datetime('now'))")
        e.db.commit()
        b = e.create_backup(label="example")
        e.db.execute("UPDATE company_config SET value = 'live' WHERE key = 'example_marker'")
        e.db.commit()
        print(json.dumps(b))
    ''')
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return data, json.loads(out.stdout.strip().splitlines()[-1])


def _restore(*args, env=None):
    return subprocess.run(CLI + ["restore", *args, "--json"], capture_output=True, text=True, timeout=300,
                          env=env)


def _marker(data: Path) -> str | None:
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        row = conn.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_a_command_line_restore_restores_and_keeps_the_files_as_they_were(folder):
    data, backup = folder
    inode = os.stat(data / "kompany.db").st_ino
    out = _restore(backup["id"])
    assert out.returncode == 0, out.stdout + out.stderr
    result = json.loads(out.stdout)
    assert result["restored"] is True
    assert _marker(data) == "in-backup"
    assert os.stat(data / "kompany.db").st_ino == inode  # written into the same file
    assert not (data / ".kompany-restore-pending.json").exists()
    raw = Path(result["raw_copy"])
    assert raw.parent == data / "backups" and raw.name.startswith("raw-")
    assert stat.S_IMODE(raw.stat().st_mode) == 0o700
    manifest = json.loads((raw / "manifest.json").read_text())
    assert {f["name"] for f in manifest["files"]} >= {"kompany.db"}
    for f in manifest["files"]:
        assert stat.S_IMODE((raw / f["name"]).stat().st_mode) == 0o600
    # The raw copy is not a backup in the list.
    listing = subprocess.run(CLI + ["backups", "--json"], capture_output=True, text=True, timeout=120)
    assert raw.name not in listing.stdout


# --- a child that runs the restore with test hooks --------------------------------
#
# The hooks are set up by the child script below, never by Kompany itself.

RUNNER = textwrap.dedent('''
    import json, os, sys, threading, time
    plan = json.loads(sys.argv[1])
    events = []
    if plan.get("record"):
        def hook(event, args):
            if event == "sqlite3.connect":
                events.append(["connect", str(args[0])])
            elif event == "open" and isinstance(args[0], str) and args[0].endswith("manifest.json.tmp"):
                events.append(["manifest", args[0]])
        sys.addaudithook(hook)
    from kompany.core import restore_cli
    from kompany.state import lock_probe
    real_check = lock_probe.lock_still_held
    point = {"n": 0}
    def check(db_path):
        point["n"] += 1
        n = point["n"]
        if plan.get("sync"):
            open(plan["sync"] + f".at{n}", "w").close()
            while not os.path.exists(plan["sync"] + f".go{n}"):
                time.sleep(0.01)
        if plan.get("lose_at") == n:
            return False, "lost on purpose (test)"
        return real_check(db_path)
    lock_probe.lock_still_held = check
    if plan.get("open_db_first"):
        held_fd = os.open(os.path.join(plan["data"], "kompany.db"), os.O_RDONLY)
    if plan.get("thread"):
        threading.Thread(target=time.sleep, args=(30,), daemon=True).start()
    if plan.get("platforms") is not None:
        restore_cli.LOCK_TESTED_PLATFORMS = tuple(plan["platforms"])
    if plan.get("touch_db_while_locked"):
        real_match = restore_cli._match_page_size
        def match(prepared, live):
            open(os.path.join(plan["data"], "kompany.db"), "rb").close()
            return real_match(prepared, live)
        restore_cli._match_page_size = match
    try:
        result = restore_cli.restore_from_command_line(plan["data"], plan["backup"],
                                                       after_failed_restore=plan.get("after", False),
                                                       confirm=lambda sentence: sentence, interactive=True)
        print(json.dumps({"ok": True, "result": result, "events": events}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "text": str(exc), "events": events}))
''')


def _run(plan: dict, background=False):
    cmd = [sys.executable, "-c", RUNNER, json.dumps(plan)]
    if background:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _start_engine():
    return subprocess.run([sys.executable, "-c", "from kompany.core.engine import KompanyEngine; KompanyEngine()"],
                          capture_output=True, text=True, timeout=120)


def test_nothing_opens_the_database_before_the_raw_copy_is_listed(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "record": True})
    assert answer["ok"], answer
    kinds = [kind for kind, path in answer["events"]
             if kind == "manifest" or path.endswith("kompany.db")]
    assert kinds and kinds[0] == "manifest", answer["events"]


def test_with_a_wal_file_the_raw_copy_has_it_and_comes_before_sqlite(folder):
    data, backup = folder
    # Leave a -wal behind: a writer that ends without closing its connection.
    leave = textwrap.dedent('''
        import os, sqlite3, sys
        c = sqlite3.connect(sys.argv[1]); c.execute("PRAGMA wal_autocheckpoint=0")
        c.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_in_wal', '1', datetime('now'))")
        c.commit(); os._exit(0)
    ''')
    subprocess.run([sys.executable, "-c", leave, str(data / "kompany.db")], check=True, timeout=60)
    assert (data / "kompany.db-wal").stat().st_size > 0
    answer = _run({"data": str(data), "backup": backup["id"], "record": True})
    assert answer["ok"], answer
    kinds = [kind for kind, path in answer["events"] if kind == "manifest" or path.endswith("kompany.db")]
    assert kinds[0] == "manifest"
    raw = Path(answer["result"]["raw_copy"])
    names = {f["name"] for f in json.loads((raw / "manifest.json").read_text())["files"]}
    assert "kompany.db-wal" in names


def _outside_try(db: Path) -> dict:
    probe = textwrap.dedent('''
        import json, sqlite3, sys
        r = {}
        c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE"); c.execute("ROLLBACK"); r["write"] = "got in"
        except sqlite3.OperationalError as e: r["write"] = str(e)
        try:
            c.execute("SELECT count(*) FROM company_config").fetchone(); r["read"] = "got in"
        except sqlite3.OperationalError as e: r["read"] = str(e)
        print(json.dumps(r))
    ''')
    out = subprocess.run([sys.executable, "-c", probe, str(db)], capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_from_the_lock_to_the_release_no_other_process_gets_in(folder, tmp_path):
    """At every lock check (before the copy, before the checkpoint, before the release)."""
    data, backup = folder
    sync = str(tmp_path / "sync")
    child = _run({"data": str(data), "backup": backup["id"], "sync": sync}, background=True)
    import time

    seen = []
    for n in (1, 2, 3):
        deadline = time.time() + 120
        while not os.path.exists(f"{sync}.at{n}") and time.time() < deadline:
            time.sleep(0.02)
        assert os.path.exists(f"{sync}.at{n}"), child.stderr.read() if child.poll() is not None else "no point"
        seen.append(_outside_try(data / "kompany.db"))
        open(f"{sync}.go{n}", "w").close()
    out, err = child.communicate(timeout=300)
    assert json.loads(out.strip().splitlines()[-1])["ok"], out + err
    for got in seen:
        assert "locked" in got["write"] and "locked" in got["read"], seen
    assert _outside_try(data / "kompany.db") == {"write": "got in", "read": "got in"}


def test_a_program_that_waits_during_the_restore_writes_into_the_restored_database(folder, tmp_path):
    data, backup = folder
    inode = os.stat(data / "kompany.db").st_ino
    sync = str(tmp_path / "sync")
    child = _run({"data": str(data), "backup": backup["id"], "sync": sync}, background=True)
    import time

    while not os.path.exists(f"{sync}.at1"):
        time.sleep(0.02)
    writer = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sqlite3, sys
        c = sqlite3.connect(sys.argv[1], timeout=120)
        print("trying", flush=True)
        c.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_waiting', 'x', datetime('now'))")
        c.commit(); print("committed")
    '''), str(data / "kompany.db")], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert writer.stdout.readline().strip() == "trying"
    for n in (1, 2, 3):
        while not os.path.exists(f"{sync}.at{n}"):
            time.sleep(0.02)
        assert writer.poll() is None  # at every lock check of the restore, the writer still waits
        open(f"{sync}.go{n}", "w").close()
    out, _ = child.communicate(timeout=300)
    assert json.loads(out.strip().splitlines()[-1])["ok"]
    wout, werr = writer.communicate(timeout=180)
    assert wout.strip() == "committed", werr
    assert _marker(data) == "in-backup"
    conn = sqlite3.connect(str(data / "kompany.db"))
    assert conn.execute("SELECT value FROM company_config WHERE key = 'example_waiting'").fetchone() == ("x",)
    conn.close()
    assert os.stat(data / "kompany.db").st_ino == inode


def test_a_lost_lock_before_the_copy_stops_keeps_the_mark_and_the_next_start_clears_it(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "lose_at": 1})
    assert not answer["ok"] and answer["error"] == "RestoreUnverified", answer
    assert (data / ".kompany-restore-pending.json").exists()
    assert _marker(data) == "live"
    started = _start_engine()
    assert started.returncode == 0, started.stderr
    assert not (data / ".kompany-restore-pending.json").exists()
    assert _marker(data) == "live"


def test_a_lost_lock_after_the_copy_keeps_the_mark_and_the_next_start_checks_the_restored_data(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "lose_at": 2})
    # The copy was committed: the answer is "restored", with the failed step, and the mark stays.
    assert answer["ok"] and answer["result"]["restored"] is True, answer
    assert "the database lock may have been lost" in answer["result"]["after_restore_error"]
    assert (data / ".kompany-restore-pending.json").exists()
    assert _marker(data) == "in-backup"
    started = _start_engine()
    assert started.returncode == 0, started.stderr
    assert not (data / ".kompany-restore-pending.json").exists()


def test_a_mark_that_does_not_pass_stops_the_start_and_names_the_command(folder):
    data, backup = folder
    _run({"data": str(data), "backup": backup["id"], "lose_at": 2})
    mark_path = data / ".kompany-restore-pending.json"
    mark = json.loads(mark_path.read_text())
    auto = mark["attempts"][0]["auto_backup_id"]
    mark["attempts"][0]["table_counts"]["company_config"] += 1  # does not match the data any more
    mark_path.write_text(json.dumps(mark))
    started = _start_engine()
    assert started.returncode != 0
    assert f"kompany restore {auto} --after-failed-restore" in started.stderr
    assert "not checked" in started.stderr and "damage" in started.stderr  # "this is not damage"
    assert mark_path.exists()
    # The command named there keeps the database as it is now, then writes the automatic backup back.
    again = _run({"data": str(data), "backup": auto, "after": True})
    assert again["ok"], again
    assert again["result"]["safety_backup_id"]
    assert not mark_path.exists()
    assert _marker(data) == "live"


def test_after_failed_restore_refuses_another_backup_than_the_one_in_the_mark(folder):
    data, backup = folder
    _run({"data": str(data), "backup": backup["id"], "lose_at": 2})
    answer = _run({"data": str(data), "backup": backup["id"], "after": True})
    assert not answer["ok"] and "not the backup named in the mark" in answer["text"]


def test_opening_a_database_file_while_the_lock_is_held_is_stopped(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "touch_db_while_locked": True})
    assert not answer["ok"] and answer["error"] == "GuardedFileOpened", answer
    assert _marker(data) == "live"


def test_a_database_file_open_in_this_program_before_the_lock_stops_the_restore(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "open_db_first": True})
    assert not answer["ok"] and "has the database files open" in answer["text"], answer
    assert _marker(data) == "live"


def test_another_thread_in_this_program_stops_the_restore(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "thread": True})
    assert not answer["ok"] and "other threads" in answer["text"]


def test_a_system_where_the_gap_tests_did_not_pass_is_refused(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"], "platforms": []})
    assert not answer["ok"] and "not verified on this system" in answer["text"]
    assert _marker(data) == "live"


def test_which_entrance_may_restore_is_decided_in_one_place(folder, monkeypatch):
    from kompany.core import restore_cli

    assert restore_cli.refusal_for_entrance("cli") is None
    assert restore_cli.refusal_for_entrance("dashboard") is None  # Linux, logged in
    assert restore_cli.refusal_for_entrance("sdk") == restore_cli.SDK_REFUSAL
    for entrance in ("api", "mcp", "telegram"):
        assert "kompany restore" in restore_cli.refusal_for_entrance(entrance)
    monkeypatch.setattr(restore_cli, "DASHBOARD_TESTED_PLATFORMS", ())
    assert "kompany restore" in restore_cli.refusal_for_entrance("dashboard")


# --- a live database that is already damaged (A4) ------------------------------------

DAMAGED_RUNNER = textwrap.dedent('''
    import json, sys
    from kompany.core import restore_cli
    plan = json.loads(sys.argv[1])
    confirm = None
    if plan.get("answer") is not None:
        def confirm(sentence):
            return sentence if plan["answer"] == "exact" else plan["answer"]
    try:
        r = restore_cli.restore_from_command_line(plan["data"], plan["backup"], confirm=confirm)
        print(json.dumps({"ok": True, "result": r}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "text": str(exc)}))
''')


def _damage(db: Path, header: bool = False) -> None:
    size = db.stat().st_size
    with open(db, "r+b") as fh:
        if header:
            fh.write(b"\0" * 16)
        else:  # garbage in the middle: SQLite opens it, integrity_check fails
            fh.seek(size // 2 // 4096 * 4096)
            fh.write(b"\xff" * 4096)


def _run_damaged(plan):
    out = subprocess.run([sys.executable, "-c", DAMAGED_RUNNER, json.dumps(plan)], capture_output=True,
                         text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _grow(data: Path) -> None:
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("CREATE TABLE IF NOT EXISTS example_bulk (id INTEGER PRIMARY KEY, blob TEXT)")
    conn.executemany("INSERT INTO example_bulk (blob) VALUES (?)", [("b" * 3000,) for _ in range(300)])
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


@pytest.mark.parametrize("answer", [None, "something else", "exact"], ids=["no-terminal", "wrong", "typed"])
def test_a_damaged_live_database_needs_the_typed_sentence(folder, answer):
    data, backup = folder
    _grow(data)
    _damage(data / "kompany.db")
    before = (data / "kompany.db").read_bytes()
    result = _run_damaged({"data": str(data), "backup": backup["id"], "answer": answer})
    raws = sorted((data / "backups").glob("raw-*"))
    assert raws, "the files as they were must be kept"
    manifest = json.loads((raws[-1] / "manifest.json").read_text())
    assert manifest["verified"] is False and "never removed automatically" in manifest["note"]
    if answer == "exact":
        assert result["ok"], result
        assert _marker(data) == "in-backup"
    else:
        assert not result["ok"] and result["error"] == "RestoreRefused", result
        assert (data / "kompany.db").read_bytes() == before  # unchanged


def test_a_broken_file_header_is_refused_and_the_files_are_kept(folder):
    data, backup = folder
    _damage(data / "kompany.db", header=True)
    before = (data / "kompany.db").read_bytes()
    result = _run_damaged({"data": str(data), "backup": backup["id"], "answer": "exact"})
    assert not result["ok"] and "cannot be opened by SQLite" in result["text"], result
    assert (data / "kompany.db").read_bytes() == before
    assert sorted((data / "backups").glob("raw-*"))


def test_this_process_has_exactly_one_sqlite_and_the_database_files_are_not_read(folder):
    from kompany.state import db_guard
    from kompany.state.sqlite_count import sqlite_copies

    data, _backup = folder
    found = sqlite_copies(skip=db_guard.database_paths(data / "kompany.db"))
    assert found is not None and len(found) == 1, found
    assert not any(p.endswith(("kompany.db", "-wal", "-shm")) for p in found)


def test_the_command_line_reports_the_sqlite_count(folder):
    data, backup = folder
    answer = _run({"data": str(data), "backup": backup["id"]})
    assert answer["ok"] and len(answer["result"]["sqlite_copies"]) == 1, answer


@pytest.mark.parametrize("folder_name", ["data #1", "data ?2", "data %23"])
def test_a_data_folder_with_hash_question_or_percent_uses_the_right_database_file(tmp_path, folder_name):
    from kompany.core.executed_approvals import list_executed
    from kompany.core.restore_cli import _read_live_state
    from kompany.state.backup import verify_backup
    from kompany.state.exclusive_check import hold_exclusive

    data = tmp_path / folder_name
    data.mkdir()
    db = data / "kompany.db"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, timestamp TEXT, detail TEXT, event_type TEXT)")
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, plan TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE approval_requests (id TEXT PRIMARY KEY, action_type TEXT, summary TEXT, status TEXT, "
                 "resolved_by TEXT, resolved_at TEXT, payload TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.commit()
    conn.close()

    assert verify_backup(db, None) == {"sha256": None, "integrity_check": True}
    assert list_executed(db) == {"packets": [], "deliveries": []}
    assert _read_live_state(data)[0] is True

    hold = hold_exclusive(db, in_use_text="test", refuse_unknown=False)
    try:
        other = sqlite3.connect(str(db), timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError):
                other.execute("BEGIN EXCLUSIVE")
        finally:
            other.close()
    finally:
        hold.release()
    assert sorted(p.name for p in tmp_path.iterdir()) == [folder_name]



def test_the_sqlite_count_is_known_on_this_system():
    if os.name != "posix" or sys.platform not in ("linux", "darwin"):
        pytest.skip("the count is implemented on Linux and macOS")
    from kompany.state.sqlite_count import sqlite_copies

    found = sqlite_copies()
    assert found is not None and len(found) >= 1, found


def test_the_mac_dyld_count_reads_real_files_and_names_a_cached_library(tmp_path, monkeypatch):
    from kompany.state import sqlite_count

    real = tmp_path / "python-real"
    real.write_bytes(b"head " + sqlite_count.MARKER + b" tail")
    other = tmp_path / "other"
    other.write_bytes(b"no marker here")
    db = tmp_path / "kompany.db"
    db.write_bytes(sqlite_count.MARKER + b"\x00" * 64)
    monkeypatch.setattr(sqlite_count.sys, "platform", "darwin")
    monkeypatch.setattr(sqlite_count, "_dyld_image_paths", lambda: [
        "/usr/lib/libsqlite3.dylib", str(real), str(other), str(db)])
    assert sqlite_count.sqlite_copies(skip=[db]) == ["/usr/lib/libsqlite3.dylib", str(real)]
