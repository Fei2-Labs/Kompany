"""A restore succeeds completely or changes nothing.

Also when it is cut off at any step, when another program uses the same data
folder, and when other engine objects or threads of this process read and
write meanwhile. Live content is compared logically (``iterdump``): in WAL
mode the bytes of the main file change on every checkpoint.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core.approval_identity import CLI, Actor
from kompany.core.data_folder import FolderBusy, FolderInUse
from kompany.core.engine import KompanyEngine
from kompany.state import backup as backup_module
from kompany.state.backup import BackupIntegrityError

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    yield e
    e.db.close()


def _data_dir() -> Path:
    return Path(os.environ["KOMPANY_DATA_DIR"])


def _dump(path: Path | None = None) -> list[str]:
    """Logical content of the live database, read through a fresh connection.

    Audit rows are left out: the automatic backup before a restore writes
    ``backup.auto_created`` into the live database on purpose.
    """
    conn = sqlite3.connect(str(path or _data_dir() / "kompany.db"))
    try:
        return [line for line in conn.iterdump()
                if not line.startswith('INSERT INTO "audit_log"') and "'audit_log'" not in line]
    finally:
        conn.close()


def _marker(engine, value: str) -> None:
    engine.db.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (value,),
    )
    engine.db.commit()


def _read_marker(path: Path | None = None) -> str | None:
    conn = sqlite3.connect(str(path or _data_dir() / "kompany.db"))
    try:
        row = conn.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _hand_over(engine) -> None:
    """Close this process's connection and give the folder's lock back for a child."""
    engine.db.close()
    engine._data_folder().release()


def _child_env() -> dict:
    env = dict(os.environ)
    assert "kompany-data" in env["KOMPANY_DATA_DIR"]  # the test's own folder only
    return env


def _copies() -> list[str]:
    return sorted(p.name for p in (_data_dir() / ".kompany-restore").glob(backup_module.RESTORE_COPY_PREFIX + "*"))


# --- a failure at every step leaves the live content as it was ---------------

def _break(monkeypatch, engine, step):
    def boom(*_a, **_k):
        raise OSError(f"injected failure: {step}")

    if step == "auto_backup":
        monkeypatch.setattr(engine.backups, "create_backup", boom)
    elif step == "copy":
        monkeypatch.setattr(backup_module, "_copy_synced", boom)
    elif step == "verify":
        monkeypatch.setattr(backup_module, "verify_backup", boom)
    elif step == "migrate":
        real = backup_module.BackupManager.prepare_restore

        def prepare(self, backup_id):
            from kompany.state import database

            original = database.Database._migrate

            def failing(db):
                if db.db_path.name.startswith(backup_module.RESTORE_COPY_PREFIX):
                    raise OSError("injected failure: migrate")
                return original(db)

            monkeypatch.setattr(database.Database, "_migrate", failing)
            try:
                return real(self, backup_id)
            finally:
                monkeypatch.setattr(database.Database, "_migrate", original)

        monkeypatch.setattr(backup_module.BackupManager, "prepare_restore", prepare)
    elif step == "write_copy":  # a step after the automatic backup, before the copy
        monkeypatch.setattr("kompany.core.restore_cli._protected_differences", boom)
    elif step == "swap":
        monkeypatch.setattr("kompany.core.restore_cli._swap", boom)


def _audit_events() -> list[str]:
    conn = sqlite3.connect(str(_data_dir() / "kompany.db"))
    try:
        return [r[0] for r in conn.execute("SELECT event_type FROM audit_log ORDER BY id")]
    finally:
        conn.close()


@pytest.mark.parametrize("step", ["auto_backup", "copy", "verify", "migrate"])
def test_a_failure_before_the_automatic_backup_changes_nothing_at_all(engine, step):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    before, events_before = _dump(), _audit_events()
    backups_before = sorted(b["id"] for b in engine.list_backups())

    from kompany.core.restore_cli import RestoreRefused

    # A local patch: undoing the fixtures' patches would change the data folder.
    with pytest.MonkeyPatch.context() as local:
        _break(local, engine, step)
        # A failed automatic backup is a plain refusal (not damage); the others pass the error on.
        with pytest.raises((OSError, RestoreRefused), match="injected failure"):
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))

    assert _dump() == before
    assert _audit_events() == events_before  # not one row added
    assert sorted(b["id"] for b in engine.list_backups()) == backups_before
    assert _copies() == []
    assert engine._data_folder().restoring_thread is None
    _marker(engine, "still-live")
    assert _read_marker() == "still-live"


@pytest.mark.parametrize("step", ["write_copy", "swap"])
def test_a_failure_after_the_automatic_backup_says_data_unchanged_and_an_extra_backup(engine, step):
    from kompany.core.engine_parts.ops import RestoreNotDone

    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    before, events_before = _dump(), _audit_events()
    backups_before = {b["id"] for b in engine.list_backups()}

    with pytest.MonkeyPatch.context() as local:
        _break(local, engine, step)
        with pytest.raises(RestoreNotDone) as failed:
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))

    text = str(failed.value)
    assert "did not happen" in text and "Your data is unchanged" in text
    assert "additional backup" in text and "nothing was changed" not in text.lower()
    assert _dump() == before
    # Only the automatic backup's row was added, and only that backup.
    assert _audit_events() == events_before + ["backup.auto_created"]
    extra = {b["id"] for b in engine.list_backups()} - backups_before
    assert extra == {failed.value.extra_backup_id}
    assert _copies() == []


def test_an_outside_writer_makes_the_restore_refuse_plainly(engine):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sqlite3, sys
        c = sqlite3.connect(sys.argv[1], isolation_level=None); c.execute("BEGIN IMMEDIATE")
        print("holding", flush=True); sys.stdin.readline(); c.execute("ROLLBACK")
    '''), str(_data_dir() / "kompany.db")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "holding"  # an outside writer, not Kompany
    try:
        with pytest.raises(FolderInUse, match="database is locked"):
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    finally:
        holder.communicate("done\n", timeout=60)
    assert _read_marker() == "live"
    assert _copies() == []


def test_a_snapshot_with_a_write_ahead_log_next_to_it_is_refused(engine):
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    before = _dump()
    Path(backup["path"] + "-wal").write_bytes(b"x" * 64)
    with pytest.raises(BackupIntegrityError, match="write-ahead log"):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert _dump() == before


def test_a_changed_snapshot_is_refused_and_nothing_changes(engine):
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    with open(backup["path"], "ab") as fh:
        fh.write(b"\0")
    with pytest.raises(BackupIntegrityError):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert _read_marker() == "live"


# --- a successful restore ------------------------------------------------------

RESTART_READ = textwrap.dedent('''
    import json, sqlite3
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    row = e.db.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
    restored = e.db.execute("SELECT count(*) AS n FROM audit_log WHERE event_type = 'backup.restored'").fetchone()
    print(json.dumps({"marker": row["value"] if row else None, "restored_rows": restored["n"],
                      "seen": e.dashboard_token_was_set(),
                      "integrity": e.db.execute("PRAGMA integrity_check").fetchone()[0]}))
''')


def _restart() -> dict:
    out = subprocess.run([sys.executable, "-c", RESTART_READ], env=_child_env(), capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_note_and_the_audit_row_are_in_the_restored_content_and_survive_a_restart(engine, monkeypatch):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="before-any-token")
    engine.set_credential("web_dashboard_token", TOKEN, actor=Actor(CLI))
    seen_at_swap: list = []
    from kompany.core import restore_cli as _rc
    real = _rc._swap

    def swap(prepared, live):
        real(prepared, live)
        # Right after the swap, before anything else runs, through the
        # connection that still holds the database alone.
        seen_at_swap.append((
            live.execute("SELECT value FROM company_config WHERE key = 'dashboard_token_seen'").fetchone(),
            live.execute("SELECT count(*) FROM audit_log WHERE event_type = 'backup.restored'").fetchone()[0],
        ))

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["restart_required"] is True
    assert seen_at_swap == [(("1",), 1)]
    assert _copies() == []
    _hand_over(engine)
    after = _restart()
    assert after == {"marker": "in-the-backup", "restored_rows": 1, "seen": True, "integrity": "ok"}


def test_leftover_copies_of_a_cut_off_restore_stay_until_the_next_start(engine):
    """A restore never removes them (they may be all that is left of a crash); the next start does."""
    (_data_dir() / ".kompany-restore").mkdir(mode=0o700, exist_ok=True)
    stale = _data_dir() / ".kompany-restore" / (backup_module.RESTORE_COPY_PREFIX + "1-stale")
    stale.write_bytes(b"left over")
    backup = engine.create_backup(label="example")
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert stale.exists()
    _hand_over(engine)
    out = subprocess.run([sys.executable, "-c", "from kompany.core.engine import KompanyEngine; KompanyEngine()"],
                         env=_child_env(), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert not stale.exists()


# --- other engine objects and threads of this process ------------------------

def test_another_engine_object_with_an_open_connection_does_not_break_the_restore(engine):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    other = KompanyEngine()
    assert other.db.execute("SELECT 1").fetchone()  # connection open
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    # The other object reads the restored content through its old connection.
    row = other.db.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
    assert row["value"] == "in-the-backup"
    assert other.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    other.db.close()


def _pause_swap(engine, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    from kompany.core import restore_cli as _rc
    real = _rc._swap

    def swap(prepared, live):
        entered.set()
        assert release.wait(30)
        return real(prepared, live)

    monkeypatch.setattr("kompany.core.restore_cli._swap", swap)
    return entered, release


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


@pytest.mark.parametrize("through", ["other_engine", "restoring_engine"])
def test_an_ordinary_write_during_a_restore_waits_and_lands_after_it(engine, monkeypatch, through):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    writer = KompanyEngine() if through == "other_engine" else engine
    entered, release = _pause_swap(engine, monkeypatch)
    t_restore, restored = _thread(lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI)))
    assert entered.wait(30)
    t_write, written = _thread(lambda: _marker(writer, "written-during-the-restore"))
    t_write.join(1.0)
    assert t_write.is_alive(), "the write must wait for the restore"
    release.set()
    t_restore.join(60)
    t_write.join(60)
    assert restored and restored[0][0] == "ok", restored
    assert written and written[0][0] == "ok", written
    assert _read_marker() == "written-during-the-restore"  # not lost: it landed after the restore
    if writer is not engine:
        writer.db.close()


# --- other programs --------------------------------------------------------------

HOLDER = textwrap.dedent('''
    import sys
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    e.db.execute("SELECT 1").fetchone()
    print("open", flush=True)
    sys.stdin.readline()
''')


def test_a_restore_is_refused_while_another_program_has_the_folder_open(engine):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER], env=_child_env(), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        with pytest.raises(FolderInUse, match="another program uses this data folder"):
            engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
        assert _read_marker() == "live"
        assert engine._data_folder().restoring_thread is None
    finally:
        holder.communicate("done\n", timeout=60)
    # The other program has ended: now the restore goes through.
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert _read_marker() == "in-the-backup"


OPENER = textwrap.dedent('''
    import json, os, sys
    released = sys.argv[1]
    print("starting", flush=True)
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    opened_after_release = os.path.exists(released)
    row = e.db.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
    e.db.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_other', 'x', "
                 "datetime('now')) ON CONFLICT(key) DO NOTHING")
    e.db.commit()
    print(json.dumps({"marker": row["value"] if row else None,
                      "opened_after_release": opened_after_release}), flush=True)
''')


def test_a_program_that_opens_the_folder_during_a_restore_waits_and_sees_the_result(engine, monkeypatch):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    entered, release = _pause_swap(engine, monkeypatch)
    t_restore, restored = _thread(lambda: engine._restore_for_dashboard(backup["id"], actor=Actor(CLI)))
    assert entered.wait(30)
    released = _data_dir().parent / "released"
    opener = subprocess.Popen([sys.executable, "-c", OPENER, str(released)], env=_child_env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert opener.stdout.readline().strip() == "starting"
    released.touch()  # written just before the restore is let go
    release.set()
    t_restore.join(60)
    out, err = opener.communicate(timeout=120)
    assert opener.returncode == 0, err
    assert restored and restored[0][0] == "ok", restored
    answer = json.loads(out.strip().splitlines()[-1])
    assert answer == {"marker": "in-the-backup", "opened_after_release": True}, answer
    row = engine.db.execute("SELECT value FROM company_config WHERE key = 'example_other'").fetchone()
    assert row["value"] == "x"  # its write landed after the restore


def test_two_programs_restoring_at_once_do_not_both_run(engine, tmp_path):
    """Each holds the folder open; at most one restore may go through."""
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    _hand_over(engine)
    script = textwrap.dedent('''
        import json, os, sys, time
        from kompany.core.approval_identity import Actor
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine()
        e.db.execute("SELECT 1").fetchone()
        open(sys.argv[2] + "." + str(os.getpid()), "w").close()
        while not os.path.exists(sys.argv[2]):
            time.sleep(0.01)
        try:
            e._restore_for_dashboard(sys.argv[1], actor=Actor("cli"))
            print(json.dumps({"ok": True}))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": type(exc).__name__}))
    ''')
    go = tmp_path / "go"
    kids = [subprocess.Popen([sys.executable, "-c", script, backup["id"], str(go)], env=_child_env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    deadline = time.time() + 120
    while len(list(tmp_path.glob("go.*"))) < 2 and time.time() < deadline:
        time.sleep(0.05)
    go.touch()
    results = []
    for kid in kids:
        out, err = kid.communicate(timeout=120)
        assert kid.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1]))
    # Both see each other: both are refused (or, if one has already ended, one runs).
    assert sum(r["ok"] for r in results) <= 1, results
    assert all(r["ok"] or r["error"] == "FolderInUse" for r in results), results
    assert _restart()["integrity"] == "ok"


# --- a crash at any moment, then a restart -----------------------------------------

CRASH_RESTORE = textwrap.dedent('''
    import os, sys
    from kompany.config.settings import KompanySettings
    from kompany.core import restore_cli
    from kompany.state import backup as backup_module
    point = sys.argv[2]
    real_swap = restore_cli._swap
    def swap(copy_conn, live):
        if point == "before_swap":
            os._exit(17)
        real_swap(copy_conn, live)
        if point == "after_swap":
            os._exit(17)
    restore_cli._swap = swap
    real_prepare = backup_module.BackupManager.prepare_restore
    def prepare(self, backup_id):
        prepared = real_prepare(self, backup_id)
        if point == "after_copy":
            os._exit(17)
        return prepared
    backup_module.BackupManager.prepare_restore = prepare
    print("restoring", flush=True)
    restore_cli.restore_from_command_line(KompanySettings.load(None).data_dir, sys.argv[1])
    print("done", flush=True)
''')


@pytest.mark.parametrize("point", ["after_copy", "before_swap", "after_swap"])
def test_a_crash_at_a_step_leaves_old_or_new_content_whole(engine, point):
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="example")
    _marker(engine, "live")
    _hand_over(engine)
    out = subprocess.run([sys.executable, "-c", CRASH_RESTORE, backup["id"], point], env=_child_env(),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 17, out.stdout + out.stderr
    after = _restart()
    assert after["integrity"] == "ok"
    assert after["marker"] == ("in-the-backup" if point == "after_swap" else "live")
    # The leftover copy does not harm, and the next restore removes it.
    e = KompanyEngine()
    e._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert _copies() == []
    _hand_over(e)


def test_a_kill_at_a_random_moment_of_a_large_restore_leaves_old_or_new_content_whole(engine):
    """SIGKILL during the copy and the swap of a ~20 MB snapshot, several times."""
    engine.db.execute("CREATE TABLE IF NOT EXISTS example_bulk (id INTEGER PRIMARY KEY, blob TEXT)")
    with engine.db.write_transaction():
        for i in range(2000):
            engine.db.execute("INSERT INTO example_bulk (blob) VALUES (?)", ("b" * 10_000,))
    _marker(engine, "in-the-backup")
    backup = engine.create_backup(label="large")
    _marker(engine, "live")
    with engine.db.write_transaction():
        engine.db.execute("DELETE FROM example_bulk")
    _hand_over(engine)
    # How long one full restore takes here, to spread the kills over it.
    full = subprocess.Popen([sys.executable, "-c", CRASH_RESTORE, backup["id"], "none"], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert full.stdout.readline().strip() == "restoring"
    started = time.monotonic()
    _out, err = full.communicate(timeout=300)
    assert full.returncode == 0, err
    duration = time.monotonic() - started
    e = KompanyEngine()
    _marker(e, "live")
    with e.db.write_transaction():
        e.db.execute("DELETE FROM example_bulk")
    _hand_over(e)
    rng = random.Random(41)
    outcomes = set()
    for _ in range(10):
        child = subprocess.Popen([sys.executable, "-c", CRASH_RESTORE, backup["id"], "none"], env=_child_env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == "restoring"
        time.sleep(rng.uniform(0.0, 1.1) * duration)
        child.kill()
        child.communicate(timeout=60)
        after = _restart()
        assert after["integrity"] == "ok"
        assert after["marker"] in ("in-the-backup", "live")
        conn = sqlite3.connect(str(_data_dir() / "kompany.db"))
        rows = conn.execute("SELECT count(*) FROM example_bulk").fetchone()[0]
        conn.close()
        # Whole: either the old content (no rows, marker "live") or the backup (2000 rows).
        assert (after["marker"], rows) in (("live", 0), ("in-the-backup", 2000)), (after, rows)
        outcomes.add(after["marker"])
        if after["marker"] == "in-the-backup":  # make the next round start from the old content again
            e = KompanyEngine()
            _marker(e, "live")
            with e.db.write_transaction():
                e.db.execute("DELETE FROM example_bulk")
            _hand_over(e)
    print("outcomes:", outcomes, "full restore took", round(duration, 2), "s")
