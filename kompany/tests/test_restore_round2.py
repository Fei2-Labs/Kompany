"""Restore, second round: the seven findings of the review and the lock rule.

Each test turns one reproduction of the review into a check. New names are
imported inside the tests, so the file also runs (red) on the first version.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import types
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core.approval_identity import CLI, Actor
from kompany.core.engine import KompanyEngine

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.db.execute("CREATE TABLE IF NOT EXISTS example_pair (part TEXT PRIMARY KEY)")
    e.db.commit()
    yield e
    e.db.close()


def _data_dir() -> Path:
    return Path(os.environ["KOMPANY_DATA_DIR"])


def _db() -> Path:
    return _data_dir() / "kompany.db"


def _child_env() -> dict:
    env = dict(os.environ)
    assert "kompany-data" in env["KOMPANY_DATA_DIR"]
    return env


def _marker(engine, value: str) -> None:
    engine.db.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))
    engine.db.commit()


def _read(sql: str, params: tuple = ()):
    conn = sqlite3.connect(str(_db()), timeout=10)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _thread(target):
    out: list = []

    def go():
        try:
            out.append(("ok", target()))
        except BaseException as exc:  # noqa: BLE001
            out.append(("error", exc))

    t = threading.Thread(target=go)
    t.start()
    return t, out


def _pause_swap(engine, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    from kompany.core import restore_cli as _rc
    real = _rc._swap

    def swap(prepared, live, *args, **kwargs):
        entered.set()
        assert release.wait(60)
        return real(prepared, live, *args, **kwargs)

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    return entered, release


def _outside_writer_holding_the_lock():
    """Another program (not Kompany) in the middle of a write transaction."""
    child = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sqlite3, sys
        c = sqlite3.connect(sys.argv[1], isolation_level=None); c.execute("BEGIN IMMEDIATE")
        print("holding", flush=True); sys.stdin.readline(); c.execute("ROLLBACK")
    '''), str(_db())], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "holding"
    return child


def _hand_over(engine) -> None:
    engine.db.close()
    release = getattr(engine._data_folder(), "release", None)
    if release is not None:
        release()


# --- finding 1: a write of another thread is never cut in two -----------------------

def _half_way_writer(engine, release_second: threading.Event, first_done: threading.Event):
    # The pattern several stores used: two statements in one `with db.conn` transaction.
    with engine.db.conn:
        engine.db.execute("INSERT INTO example_pair (part) VALUES ('first')")
        first_done.set()
        assert release_second.wait(60)
        engine.db.execute("INSERT INTO example_pair (part) VALUES ('second')")


def test_a_restore_waits_for_a_write_half_way_and_never_splits_it(engine, monkeypatch):
    from kompany.core import data_folder

    backup = engine.create_backup(label="before-the-pair")
    first_done, release_second, waiting = threading.Event(), threading.Event(), threading.Event()
    real_time = data_folder.time

    def sleep(seconds):  # the restore's wait for writes half way
        waiting.set()
        real_time.sleep(seconds)

    monkeypatch.setattr(data_folder, "time", types.SimpleNamespace(monotonic=real_time.monotonic, sleep=sleep))
    t_write, written = _thread(lambda: _half_way_writer(engine, release_second, first_done))
    assert first_done.wait(30)
    t_restore, restored = _thread(lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI)))
    assert waiting.wait(30)  # the restore is waiting for the writer
    release_second.set()  # the writer finishes while the restore waits for it
    t_write.join(60)
    t_restore.join(90)
    assert written and written[0][0] == "ok", written
    assert restored and restored[0][0] == "ok", restored
    rows = sorted(r[0] for r in _read("SELECT part FROM example_pair"))
    # The whole write was before the restore, so the restore replaced all of it.
    assert rows == [], rows


def test_a_write_that_does_not_finish_in_time_makes_the_restore_refuse_and_stays_whole(engine, monkeypatch):
    from kompany.core import data_folder

    monkeypatch.setattr(data_folder, "QUIET_WAIT", 1.0, raising=False)
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="before-the-pair")
    _marker(engine, "live")
    first_done, release_second = threading.Event(), threading.Event()
    t_write, written = _thread(lambda: _half_way_writer(engine, release_second, first_done))
    assert first_done.wait(30)
    t_restore, restored = _thread(lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI)))
    t_restore.join(60)
    release_second.set()
    t_write.join(60)
    assert written and written[0][0] == "ok", written
    assert restored and restored[0][0] == "error", restored
    assert "busy" in str(restored[0][1])
    assert sorted(r[0] for r in _read("SELECT part FROM example_pair")) == ["first", "second"]
    assert _read("SELECT value FROM company_config WHERE key = 'example_marker'") == [("live",)]


def test_no_store_writes_several_statements_outside_one_transaction_lock():
    src = Path(__file__).resolve().parents[1] / "src" / "kompany"
    offenders = [str(p.relative_to(src)) for p in src.rglob("*.py")
                 if "with self.db.conn:" in p.read_text() or "with db.conn:" in p.read_text()]
    assert offenders == []


# --- finding 2: programs that do not know the lock file ---------------------------------

IDLE_RAW = textwrap.dedent('''
    import sqlite3, sys
    c = sqlite3.connect(sys.argv[1])
    c.execute("SELECT count(*) FROM company_config").fetchone()
    print("open", flush=True)
    sys.stdin.readline()
''')


def test_a_restore_is_refused_while_a_program_without_the_lock_file_has_the_database_open(engine):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    child = subprocess.Popen([sys.executable, "-c", IDLE_RAW, str(_db())], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "open"
        with pytest.raises(Exception) as refused:
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
        assert type(refused.value).__name__ == "FolderInUse"
        assert f"process {child.pid}" in str(refused.value)  # named
    finally:
        child.communicate("done\n", timeout=60)
    assert _read("SELECT value FROM company_config WHERE key = 'example_marker'") == [("live",)]


RAW_WRITER = textwrap.dedent('''
    import sqlite3, sys
    print("started", flush=True)
    sys.stdin.readline()
    print("trying", flush=True)
    try:
        c = sqlite3.connect(sys.argv[1], timeout=float(sys.argv[2]))
        c.execute("INSERT INTO company_config (key, value, updated_at) "
                  "VALUES ('example_outside_write', 'x', datetime('now'))")
        c.commit()
        print("committed", flush=True)
    except sqlite3.Error as exc:
        print("error: " + str(exc), flush=True)
''')


@pytest.mark.parametrize("wait", [0.5, 30.0], ids=["gives-up", "waits"])
def test_a_program_without_the_lock_file_writing_during_a_restore_never_loses_a_reported_write(
        engine, monkeypatch, wait):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    child = subprocess.Popen([sys.executable, "-c", RAW_WRITER, str(_db()), str(wait)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "started"
    entered, release = _pause_swap(engine, monkeypatch)
    t_restore, restored = _thread(lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI)))
    assert entered.wait(60)
    child.stdin.write("go\n")
    child.stdin.flush()
    assert child.stdout.readline().strip() == "trying"
    if wait < 1:
        first = child.stdout.readline()  # the program gave up while the restore held the database
        assert first.startswith("error:"), first
    release.set()
    t_restore.join(90)
    out, err = child.communicate(timeout=120)
    if wait < 1:
        out = "error: gave up"
    assert restored and restored[0][0] == "ok", restored
    landed = _read("SELECT value FROM company_config WHERE key = 'example_outside_write'")
    if out.strip() == "committed":
        assert landed == [("x",)], "a write the program reported as committed is gone"
        assert _read("SELECT value FROM company_config WHERE key = 'example_marker'") == [("in-the-backup",)]
    else:
        assert out.startswith("error:"), (out, err)
        assert landed == []


def test_with_no_list_of_processes_the_restore_goes_on_and_says_so(engine, monkeypatch):
    from kompany.state import exclusive_check

    monkeypatch.setattr(exclusive_check, "processes_using",
                        lambda paths: exclusive_check.ProcessReport(error="no way to list processes here"))
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["other_programs"]["checked"] == "unknown"
    assert "could not be checked" in result["other_programs"]["note"]


def test_with_no_list_of_processes_an_open_program_still_stops_the_restore(engine, monkeypatch):
    """'unknown' never costs a committed write: SQLite's own lock still refuses."""
    from kompany.state import exclusive_check

    monkeypatch.setattr(exclusive_check, "processes_using",
                        lambda paths: exclusive_check.ProcessReport(error="no way to list processes here"))
    backup = engine.create_backup(label="example")
    child = subprocess.Popen([sys.executable, "-c", IDLE_RAW, str(_db())], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "open"
        conn_rows_before = _read("SELECT count(*) FROM company_config")
        with pytest.raises(exclusive_check.FolderInUse, match="database is locked"):
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
        assert _read("SELECT count(*) FROM company_config") == conn_rows_before
    finally:
        child.communicate("done\n", timeout=60)


LOCK_ONLY = textwrap.dedent('''
    import sys
    from kompany.core.data_folder import data_folder
    data_folder(sys.argv[1]).hold()   # what kompany-mcp-http does at start
    print("holding", flush=True)
    sys.stdin.readline()
''')


def test_a_program_that_holds_only_the_lock_file_is_named_in_the_refusal(engine):
    backup = engine.create_backup(label="example")
    child = subprocess.Popen([sys.executable, "-c", LOCK_ONLY, str(_data_dir())], env=_child_env(),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "holding", child.stderr.read()
        from kompany.state.exclusive_check import FolderInUse

        with pytest.raises(FolderInUse) as refused:
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
        assert f"process {child.pid}" in str(refused.value)
    finally:
        child.communicate("done\n", timeout=60)


# --- the lock rule: held from the start until the process ends ----------------------

CHILD_RESTORE = textwrap.dedent('''
    import json, sys
    from kompany.core.approval_identity import Actor
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    try:
        e._restore_for_dashboard(sys.argv[1], actor=Actor("cli"))
        print(json.dumps({"ok": True}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}))
''')


def test_a_process_that_closed_its_database_still_holds_the_folder(engine):
    backup = engine.create_backup(label="example")
    engine.db.close()  # closed, but this process keeps the folder until it ends
    out = subprocess.run([sys.executable, "-c", CHILD_RESTORE, backup["id"]], env=_child_env(),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"ok": False, "error": "FolderInUse"}


def test_a_program_that_starts_while_the_folder_is_held_alone_waits_a_limited_time(engine):
    import fcntl

    from kompany.core.data_folder import FolderBusy, LOCK_FILENAME

    _hand_over(engine)
    fd = os.open(str(_data_dir() / LOCK_FILENAME), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # what a restore in another program holds
    script = textwrap.dedent('''
        import json, sys, time
        from kompany.core.data_folder import data_folder
        started = time.monotonic()
        try:
            data_folder(sys.argv[1]).hold(wait=1.0)
            print(json.dumps({"held": True}))
        except Exception as exc:
            print(json.dumps({"held": False, "error": type(exc).__name__,
                              "waited": round(time.monotonic() - started, 1)}))
    ''')
    try:
        out = subprocess.run([sys.executable, "-c", script, str(_data_dir())], env=_child_env(),
                             capture_output=True, text=True, timeout=60)
    finally:
        os.close(fd)
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["held"] is False and result["error"] == FolderBusy.__name__
    assert 0.9 <= result["waited"] < 10


# --- finding 3: fork ------------------------------------------------------------------

@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_database_opened_before_a_fork_refuses_to_work_in_the_child(engine):
    engine.db.execute("SELECT 1").fetchone()
    pid = os.fork()
    if pid == 0:  # child
        code = 0
        try:
            engine.db.execute("INSERT INTO example_pair (part) VALUES ('from-the-child')")
            engine.db.commit()
            code = 3  # worked: wrong
        except Exception as exc:  # noqa: BLE001
            code = 0 if type(exc).__name__ == "ForkedDatabaseError" else 4
        os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0
    assert _read("SELECT part FROM example_pair") == []


# --- finding 4: the truth after the swap ---------------------------------------------------

def test_a_failure_after_the_swap_is_reported_as_restored_with_the_failed_step(engine, monkeypatch):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")

    def broken(*_a, **_k):
        raise OSError("example failure after the swap")

    # The step right after the committed copy (checkpoint and checks).
    monkeypatch.setattr("kompany.core.restore_cli._after_the_copy", broken)
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["restored"] is True
    assert result["after_restore_error"].startswith("restored; restart Kompany; this step after the restore failed")
    assert "example failure after the swap" in result["after_restore_error"]
    assert _read("SELECT value FROM company_config WHERE key = 'example_marker'") == [("in-the-backup",)]


def test_a_swap_that_did_not_happen_does_not_make_other_engine_objects_outdated(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    other = KompanyEngine()

    def failing(*_a, **_k):
        raise OSError("example failure in the swap")

    monkeypatch.setattr("kompany.core.restore_cli._swap", failing)
    with pytest.raises(Exception):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    # No restore happened: the other engine object may still change protected settings.
    other.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    assert other.credentials.get("telegram_chat_id") == "1"
    other.db.close()


# --- finding 5: the live event only after the swap -------------------------------------

def _recorded_events(monkeypatch) -> list[str]:
    from kompany.core.event_hub import get_event_hub

    hub = get_event_hub()
    seen: list[str] = []
    real = hub.publish

    def publish(event_type, payload=None):
        seen.append(event_type)
        return real(event_type, payload)

    monkeypatch.setattr(hub, "publish", publish)
    return seen


def test_backup_restored_is_not_announced_when_the_swap_does_not_happen(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    seen = _recorded_events(monkeypatch)

    def failing(*_a, **_k):
        raise OSError("example failure before the swap")

    monkeypatch.setattr("kompany.core.restore_cli._swap", failing)
    with pytest.raises(Exception):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert "audit.backup.restored" not in seen


def test_backup_restored_is_announced_once_after_the_swap(engine, monkeypatch):
    backup = engine.create_backup(label="example")
    seen = _recorded_events(monkeypatch)
    order: list[str] = []
    from kompany.core import restore_cli as _rc
    real = _rc._swap

    def swap(prepared, live, *args, **kwargs):
        real(prepared, live, *args, **kwargs)
        order.append("swapped:" + str(seen.count("audit.backup.restored")))

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert order == ["swapped:0"] and seen.count("audit.backup.restored") == 1


# --- finding 6: restored settings count after the restart, also empty ones ----------

def test_a_restore_puts_no_setting_from_the_restored_vault_into_the_running_engine(engine):
    engine.credentials.set("web_dashboard_token", TOKEN)
    engine.credentials.set("custom_api_key", "example-provider-key")
    backup = engine.create_backup(label="with-settings")
    engine.credentials.delete("web_dashboard_token")
    engine.credentials.delete("custom_api_key")
    engine.settings.web_dashboard_token = ""
    engine.settings.custom_api_key = ""
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert engine.settings.web_dashboard_token == ""
    assert engine.settings.custom_api_key == ""
    assert "provider keys" in result["note"] and "after the restart" in result["note"]
    # The restored vault itself is there; it counts after the restart.
    assert engine.credentials.get("custom_api_key") == "example-provider-key"


# --- finding 8: without a usable lock the program says so --------------------------

def test_without_a_usable_lock_file_the_log_doctor_and_restore_answer_say_so(tmp_path, monkeypatch, caplog):
    from kompany.core.data_folder import LOCK_FILENAME
    from kompany.core.doctor import check_folder_lock

    data = tmp_path / "kompany-data-nolock"
    data.mkdir()
    (data / LOCK_FILENAME).mkdir()  # the lock file cannot be opened
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(data))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    with caplog.at_level("WARNING"):
        e = KompanyEngine()
    assert sum("Data folder lock not available" in r.getMessage() for r in caplog.records) == 1
    assert check_folder_lock(e)["status"] == "warn"
    backup = e.create_backup(label="example")
    result = e._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert "stop them yourself" in result["folder_lock"]
    e.db.close()


# --- finding 9: busy is a plain refusal, 409 -----------------------------------------------

def test_a_locked_database_is_a_plain_refusal_not_a_crash(engine):
    """Busy becomes the plain refusal (the API maps FolderInUse and FolderBusy to 409)."""
    from kompany.state.exclusive_check import FolderInUse

    backup = engine.create_backup(label="example")
    holder = _outside_writer_holding_the_lock()
    try:
        with pytest.raises(FolderInUse, match="database is locked"):
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    finally:
        holder.communicate("done\n", timeout=60)


def test_the_api_maps_a_busy_folder_to_409():
    import asyncio

    from kompany.core.data_folder import FolderBusy
    from kompany.interfaces import api

    response = asyncio.run(api._folder_not_free(None, FolderBusy("example busy")))
    assert response.status_code == 409


# --- finding 10: copies are 0600, leftovers go at the next start ------------------

def test_the_restore_copy_is_0600_from_the_start(engine, monkeypatch):
    import stat

    backup = engine.create_backup(label="example")
    modes: list[int] = []
    from kompany.core import restore_cli as _rc
    real = _rc._swap

    def swap(copy_conn, live):
        path = Path(copy_conn.execute("PRAGMA database_list").fetchone()[2])
        modes.append(stat.S_IMODE(os.stat(path).st_mode))
        assert path.parent.name == ".kompany-restore"
        assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
        return real(copy_conn, live)

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert modes == [0o600]


def test_leftover_copies_are_removed_at_the_next_start(engine):
    (_data_dir() / ".kompany-restore").mkdir(mode=0o700, exist_ok=True)
    leftover = _data_dir() / ".kompany-restore" / "kompany.db.restore-1-leftover"
    leftover.write_bytes(b"left over")
    _hand_over(engine)
    out = subprocess.run([sys.executable, "-c", "from kompany.core.engine import KompanyEngine; KompanyEngine()"],
                         env=_child_env(), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert not leftover.exists()
