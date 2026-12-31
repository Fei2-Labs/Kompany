"""Items 3 and 4, round 3: the whole-computer login scan and workspace creation.

* I4R2-1: a registered workspace is worked out by its own ``config.yaml``,
  never by the ``KOMPANY_DATA_DIR`` of the process that looks.
* I4R2-2: looking into another workspace changes nothing there: no new,
  missing or changed file, not even a time of change.
* I4R2-3: creating a workspace is all or nothing.

Invented tokens and keys only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.config import workspaces
from tests.approval_cards import file_card
from tests.test_workspace_login_and_bot import (  # noqa: F401 — the fixture is used by name
    LOCAL,
    _approve_locally,
    _engine_for,
    _local_client,
    _seen_folder,
    _write_registry,
    registry,
)

# --- I4R2-1: KOMPANY_DATA_DIR pins only the process that has it -----------------------


def _redirected_login(registry: Path) -> tuple[Path, Path]:
    """Workspace a: registered folder with a ``config.yaml`` redirect; the login was seen in the redirect."""
    registered, effective = registry / "a-registered", registry / "a-effective"
    registered.mkdir()
    (registered / "config.yaml").write_text(f"data_dir: {effective}\n")
    _seen_folder(effective)
    return registered, effective


def test_a_login_behind_a_redirect_is_seen_from_an_engine_pinned_by_kompany_data_dir(registry, monkeypatch):
    registered, _ = _redirected_login(registry)
    b = registry / "b"
    b.mkdir()
    _write_registry(registry, {"a": registered, "b": b}, "b")
    engine = _engine_for(b, monkeypatch)  # KOMPANY_DATA_DIR=b, the supported override
    assert workspaces.machine_login_state()["seen"] == ["a"]
    r, _ = _approve_locally(engine)
    assert r.status_code == 403, r.text
    assert "a login has been set on this computer (in workspace a)" in r.json()["detail"]
    assert workspaces.login_seen_path().exists()


def test_effective_data_dir_ignores_the_override_of_this_process(registry, monkeypatch):
    registered, effective = _redirected_login(registry)
    plain = registry / "plain"
    plain.mkdir()
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(registry / "somewhere-else"))
    assert workspaces.effective_data_dir(registered) == effective
    assert workspaces.effective_data_dir(plain) == plain
    assert workspaces.current_data_dir() == registry / "somewhere-else"


def test_the_folder_this_engine_uses_is_looked_at_too(registry, monkeypatch):
    a, b, pinned = registry / "a", registry / "b", registry / "pinned"
    a.mkdir()
    b.mkdir()
    _seen_folder(pinned)  # not registered at all
    _write_registry(registry, {"a": a, "b": b}, "b")
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(pinned))
    state = workspaces.machine_login_state()
    assert state["seen"] == [f"the folder in use ({pinned})"], state


def test_a_switch_from_a_pinned_process_marks_the_redirect_as_well(registry, monkeypatch):
    registered, effective = _redirected_login(registry)
    _write_registry(registry, {"a": registered, "b": registry / "b"}, "b")
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(registry / "b"))
    workspaces.set_active("a")
    assert workspaces.needs_login(registered) and workspaces.needs_login(effective)


def test_a_new_key_cannot_be_kept_in_the_redirect_of_another_workspace(registry, monkeypatch):
    from kompany.core import vault_rotate

    registered, effective = _redirected_login(registry)
    b = registry / "b"
    b.mkdir()
    _write_registry(registry, {"a": registered, "b": b}, "b")
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(b))
    with pytest.raises(vault_rotate.RotationRefused, match="inside the data folder"):
        vault_rotate.save_new_key(str(effective / "new.key"), Fernet.generate_key().decode(), b)
    assert not (effective / "new.key").exists()


# --- the list is read once per decision ------------------------------------------------


@pytest.mark.parametrize("broken", ["{broken", '{"active": ["b"], "workspaces": {"b": {"data_dir": "/x"}}}'],
                         ids=["not-json", "active-is-a-list"])
def test_a_list_that_breaks_during_the_decision_gives_the_plain_refusal(registry, monkeypatch, broken):
    a, b = registry / "a", registry / "b"
    a.mkdir()
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "b")
    engine = _engine_for(b, monkeypatch)
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    aid = file_card(engine, "system_alert")
    good = path.read_text()
    real_read = Path.read_text
    served = {"n": 0, "break_from": 0}

    def changing(self, *args, **kwargs):
        if self != path:
            return real_read(self, *args, **kwargs)
        served["n"] += 1
        return broken if served["n"] >= served["break_from"] else good

    monkeypatch.setattr(Path, "read_text", changing)
    # The one read of the decision finds the broken list: the plain refusal, nothing approved.
    refusal = workspaces.local_approval_blocker(b, "STEPS")
    assert served["n"] == 1 and f"the workspace list {path}" in refusal and "repair" in refusal
    r = _local_client().post(f"/approvals/{aid}/approve", json={}, headers=LOCAL)
    assert r.status_code == 403 and f"the workspace list {path}" in r.json()["detail"], r.text
    # It breaks right after that read: the decision uses what it read, and reads no second time.
    served.update(n=0, break_from=2)
    assert workspaces.local_approval_blocker(b, "STEPS") is None and served["n"] == 1


def test_the_state_names_the_marked_workspaces(registry, monkeypatch):
    a, b = registry / "a", registry / "b"
    a.mkdir()
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "b")
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    workspaces.set_active("a")
    assert workspaces.machine_login_state()["marked"] == ["a"]



# --- I4R2-2: looking into another workspace changes nothing there ----------------------

_HOLDER = r"""
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("PRAGMA journal_mode=WAL")
c.execute("PRAGMA wal_autocheckpoint=0")
if sys.argv[2] == "write":  # the login note only in the WAL file
    c.execute("INSERT OR REPLACE INTO company_config VALUES ('dashboard_token_seen', '1', 'y')")
else:
    c.execute("SELECT count(*) FROM company_config").fetchall()
print("open", flush=True)
sys.stdin.readline()
"""


def _listing(folder: Path) -> dict:
    """Every entry of the folder with its size, time of change and content; the folder's own time too."""
    import hashlib

    out = {".": folder.stat().st_mtime_ns}
    for p in sorted(folder.rglob("*")):
        st = p.stat()
        out[str(p.relative_to(folder))] = (st.st_size, st.st_mtime_ns, st.st_mode,
                                           hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return out


def _empty_config_db(folder: Path, *, wal: bool) -> None:
    import sqlite3

    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(folder / "kompany.db"))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.commit()
    conn.close()


def _hold(db: Path, mode: str):
    import subprocess
    import sys

    p = subprocess.Popen([sys.executable, "-c", _HOLDER, str(db), mode],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "open"
    return p


@pytest.mark.parametrize("case", ["wal-closed-cleanly", "wal-empty-and-shm-open", "wal-with-content-and-shm",
                                  "wal-with-content-no-shm", "rollback-mode"])
def test_the_scan_changes_nothing_in_another_workspace(registry, monkeypatch, case):
    import shutil
    import time

    a, b = registry / "a", registry / "b"
    b.mkdir()
    holder = None
    if case == "rollback-mode":
        _seen_folder(a)
    elif case == "wal-closed-cleanly":
        _seen_folder(a)
        import sqlite3

        c = sqlite3.connect(str(a / "kompany.db"))
        c.execute("PRAGMA journal_mode=WAL")
        c.close()
        assert not (a / "kompany.db-wal").exists()
    elif case == "wal-empty-and-shm-open":
        _seen_folder(a)
        holder = _hold(a / "kompany.db", "read")
    else:
        _empty_config_db(a, wal=True)
        holder = _hold(a / "kompany.db", "write")
        assert (a / "kompany.db-wal").stat().st_size > 0
        if case == "wal-with-content-no-shm":  # a program that stopped: its WAL file stays, no -shm
            stopped = registry / "a-stopped"
            stopped.mkdir()
            shutil.copyfile(a / "kompany.db", stopped / "kompany.db")
            shutil.copyfile(a / "kompany.db-wal", stopped / "kompany.db-wal")
            holder.communicate("done\n", timeout=60)
            holder = None
            shutil.rmtree(a)
            stopped.rename(a)
            assert not (a / "kompany.db-shm").exists()
    try:
        _write_registry(registry, {"a": a, "b": b}, "b")
        monkeypatch.setenv("KOMPANY_DATA_DIR", str(b))
        before = _listing(a)
        time.sleep(0.05)  # a change of time would show
        state = workspaces.machine_login_state()
        assert _listing(a) == before, case
        assert state["seen"] == ["a"], state  # never the main file alone: the note in the WAL is seen
        assert not state["unknown"], state
    finally:
        if holder is not None:
            holder.communicate("done\n", timeout=60)


def test_a_database_that_keeps_changing_is_unknown_not_no_login(registry, monkeypatch):
    a, b = registry / "a", registry / "b"
    b.mkdir()
    _empty_config_db(a, wal=True)
    holder = _hold(a / "kompany.db", "write")
    try:
        _write_registry(registry, {"a": a, "b": b}, "b")
        monkeypatch.setenv("KOMPANY_DATA_DIR", str(b))
        import shutil

        real_copy = shutil.copyfile

        def copy_and_touch(src, dst, *args, **kwargs):
            out = real_copy(src, dst, *args, **kwargs)
            os.utime(src, ns=(time_ns := os.stat(src).st_mtime_ns + 1_000_000, time_ns))  # a writer meanwhile
            return out

        monkeypatch.setattr(shutil, "copyfile", copy_and_touch)
        state = workspaces.machine_login_state()
        assert state["seen"] == [] and state["unknown"][0]["workspace"] == "a", state
        assert "changed while it was read" in state["unknown"][0]["why"]
    finally:
        holder.communicate("done\n", timeout=60)


# --- I4R2-3: creating a workspace is all or nothing ------------------------------------


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.is_dir(), p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


def test_a_list_that_cannot_be_saved_after_the_mark_leaves_nothing_behind(registry, monkeypatch):
    blocker = registry / "blocker"
    blocker.write_text("a file where the list's folder should be")
    monkeypatch.setenv("KOMPANY_WORKSPACES_FILE", str(blocker / "workspaces.json"))
    before = _tree(registry)
    with pytest.raises(workspaces.WorkspaceError, match="Nothing was created") as err:
        workspaces.create("cannot")
    assert "FileExistsError" in str(err.value) or "NotADirectoryError" in str(err.value)
    assert _tree(registry) == before  # no folder, no mark, no parent folder


def test_a_failure_while_saving_removes_the_temporary_list_too(registry, monkeypatch):
    real = workspaces._save_registry

    def half_saved(data):
        path = workspaces.registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        workspaces._registry_tmp_path(path).write_text("{}")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(workspaces, "_save_registry", half_saved)
    before = _tree(registry)
    with pytest.raises(workspaces.WorkspaceError, match="No space left on device. Nothing was created"):
        workspaces.create("full")
    assert _tree(registry) == before
    monkeypatch.setattr(workspaces, "_save_registry", real)
    assert workspaces.create("full")["created"] is True  # nothing left over blocks a second try


def test_a_folder_that_was_there_before_is_never_touched(registry, monkeypatch):
    target = registry / "workspaces" / "kept"
    target.mkdir(parents=True)
    (target / "notes.txt").write_text("the user's own file")
    monkeypatch.setattr(workspaces, "register", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "Permission denied")))
    before = _tree(registry)
    with pytest.raises(workspaces.WorkspaceError, match="Nothing was created"):
        workspaces.create("kept")
    assert _tree(registry) == before


def test_an_interruption_in_the_middle_also_removes_what_was_made(registry, monkeypatch):
    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(workspaces, "register", interrupted)
    before = _tree(registry)
    with pytest.raises(KeyboardInterrupt):
        workspaces.create("stopped")
    assert _tree(registry) == before


def test_a_duplicate_name_creates_nothing_and_says_so(registry, monkeypatch):
    workspaces.create("twice")
    before = _tree(registry)
    with pytest.raises(workspaces.WorkspaceError, match="already exists. Nothing was created"):
        workspaces.create("twice")
    assert _tree(registry) == before


# --- I4R2-1a: a list that is not UTF-8 gives the plain refusal --------------------------


def test_a_workspace_list_that_is_not_utf8_refuses_and_doctor_still_answers(registry, monkeypatch):
    engine = _engine_for(registry / "engine-folder", monkeypatch)
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff")
    r, _ = _approve_locally(engine)
    assert r.status_code == 403, r.text
    assert f"the workspace list {path} cannot be read" in r.json()["detail"]
    from kompany.core.doctor import check_workspace_logins

    node = check_workspace_logins(engine)
    assert node["status"] == "warn" and str(path) in node["detail"], node
    assert workspaces.load_registry()["active"] == "default"  # the reader falls back, no exception


def test_the_check_at_start_looks_at_the_folder_the_engine_was_started_with(registry, monkeypatch):
    a = registry / "a"
    a.mkdir()
    _write_registry(registry, {"a": a}, "a")
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    started = registry / "given-by-argument"
    _seen_folder(started)
    from kompany.core.engine import KompanyEngine

    engine = KompanyEngine.__new__(KompanyEngine)
    recorded = []
    engine.settings = type("S", (), {"data_dir": started})()
    engine.audit = type("A", (), {"record": lambda self, *a, **k: recorded.append((a, k))})()
    engine._note_login_on_this_computer()
    assert workspaces.login_seen_path().exists()
    assert recorded and f"the folder in use ({started})" in recorded[0][1]["detail"]["seen_in"]


# --- I4R2-2a / I4R2-2b: the own folder is read directly; copies stay in the own folder --


def test_the_own_folder_is_read_directly_while_this_process_keeps_writing(registry, monkeypatch):
    import sqlite3
    import threading

    a, b = registry / "a", registry / "b"
    a.mkdir()
    _empty_config_db(b, wal=True)
    _write_registry(registry, {"a": a, "b": b}, "b")
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(b))
    stop = threading.Event()

    def keep_writing():
        conn = sqlite3.connect(str(b / "kompany.db"), isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE IF NOT EXISTS busy (x TEXT)")
        while not stop.is_set():
            conn.execute("INSERT INTO busy VALUES (?)", ("x" * 2000,))
        conn.close()

    writer = threading.Thread(target=keep_writing)
    writer.start()
    try:
        import time

        deadline = time.monotonic() + 5
        while not (b / "kompany.db-wal").exists() or (b / "kompany.db-wal").stat().st_size == 0:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        copies = []
        import shutil

        real_copy = shutil.copyfile
        monkeypatch.setattr(shutil, "copyfile", lambda s, d, *x, **k: (copies.append(s), real_copy(s, d, *x, **k))[1])
        for _ in range(20):
            state = workspaces.machine_login_state(b)
            assert state["unknown"] == [] and state["seen"] == [], state
        assert not any(Path(c).parent == b for c in copies), copies
    finally:
        stop.set()
        writer.join(timeout=30)


def _a_with_wal_content(registry):
    a = registry / "a"
    _empty_config_db(a, wal=True)
    return a, _hold(a / "kompany.db", "write")


def test_private_copies_go_into_a_0700_folder_of_the_own_data_folder(registry, monkeypatch):
    import shutil
    import tempfile

    b = registry / "b"
    b.mkdir()
    a, holder = _a_with_wal_content(registry)
    try:
        _write_registry(registry, {"a": a, "b": b}, "b")
        targets = []
        real_copy = shutil.copyfile

        def watching(src, dst, *x, **k):
            targets.append(Path(dst))
            return real_copy(src, dst, *x, **k)

        monkeypatch.setattr(shutil, "copyfile", watching)
        state = workspaces.machine_login_state(b)
        assert state["seen"] == ["a"], state
        root = b / workspaces.SCAN_COPIES_DIRNAME
        assert targets and all(t.parent.parent == root for t in targets), targets
        assert not any(Path(tempfile.gettempdir()) in t.parents and root not in t.parents for t in targets)
        assert oct(root.stat().st_mode & 0o777) == "0o700"
        assert list(root.iterdir()) == []  # removed at once
    finally:
        holder.communicate("done\n", timeout=60)


def test_leftovers_of_a_stopped_scan_are_removed_but_not_a_running_one(registry, monkeypatch):
    import subprocess
    import sys

    b = registry / "b"
    b.mkdir()
    root = b / workspaces.SCAN_COPIES_DIRNAME
    root.mkdir(mode=0o700)
    stale = root / "kompany-login-scan-stale"
    stale.mkdir()
    (stale / "lock").write_text("")
    (stale / "kompany.db").write_bytes(b"old copy")
    os.utime(stale, (1, 1))
    running = root / "kompany-login-scan-running"
    running.mkdir()
    (running / "lock").write_text("")
    (running / "kompany.db").write_bytes(b"copy in use")
    os.utime(running, (1, 1))
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('locked', flush=True); sys.stdin.readline()\n"), str(running / "lock")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        a = registry / "a"
        a.mkdir()
        _write_registry(registry, {"a": a, "b": b}, "b")
        workspaces.machine_login_state(b)
        assert not stale.exists()
        assert (running / "kompany.db").read_bytes() == b"copy in use"
    finally:
        holder.communicate("done\n", timeout=60)


# --- I4R2-3a: a list that cannot be read is never overwritten ---------------------------


@pytest.mark.parametrize("content", [b"\xff", b"{broken"], ids=["not-utf8", "not-json"])
@pytest.mark.parametrize("action", ["create", "register", "remove", "switch"])
def test_an_unreadable_list_refuses_every_write_and_keeps_every_byte(registry, monkeypatch, action, content):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    before = _tree(registry)
    call = {
        "create": lambda: workspaces.create("new"),
        "register": lambda: workspaces.register("new", str(registry / "new")),
        "remove": lambda: workspaces.remove("default"),
        "switch": lambda: workspaces.set_active("default"),
    }[action]
    with pytest.raises(workspaces.WorkspaceError, match=f"the workspace list {path}") as err:
        call()
    assert "Nothing was" in str(err.value)
    assert path.read_bytes() == content
    assert _tree(registry) == before  # no mark, no folder, no temporary file


def test_the_list_is_written_0600_whole_with_a_temporary_name_per_process(registry, monkeypatch):
    workspaces.register("one", str(registry / "one"))
    path = workspaces.registry_path()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert str(os.getpid()) in workspaces._registry_tmp_path(path).name
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    workspaces.register("two", str(registry / "two"))
    assert len(synced) >= 2  # the file and its folder


# --- I4R2-3: reuse of a folder that a stopped create left ------------------------------


def _left_by_a_stopped_create(registry, name="left"):
    target = registry / "workspaces" / name
    target.mkdir(parents=True, mode=0o700)
    os.chmod(target, 0o700)
    (target / workspaces.NEEDS_LOGIN_FILENAME).write_text("mark")
    return target


def test_a_folder_holding_only_the_mark_is_reused_and_keeps_the_mark(registry, monkeypatch):
    target = _left_by_a_stopped_create(registry)
    assert workspaces.marked_folders_not_in_list() == [str(target)]
    assert workspaces.create("left")["created"] is True
    assert (target / workspaces.NEEDS_LOGIN_FILENAME).read_text() in ("mark", workspaces._NEEDS_LOGIN_TEXT)
    assert workspaces.marked_folders_not_in_list() == []


@pytest.mark.parametrize("extra", ["kompany.db", "config.yaml", ".vault-master.key", "anything"])
def test_a_folder_with_anything_else_inside_is_refused_and_untouched(registry, monkeypatch, extra):
    target = _left_by_a_stopped_create(registry)
    (target / extra).write_text("somebody's data")
    before = _tree(registry)
    with pytest.raises(workspaces.WorkspaceError, match="Nothing was created") as err:
        workspaces.create("left")
    assert str(target) in str(err.value) and extra in str(err.value)
    assert _tree(registry) == before
    assert "left" not in {w["name"] for w in workspaces.workspaces_list()["workspaces"]}


def test_a_symbolic_link_or_a_loose_mode_is_refused(registry, monkeypatch):
    elsewhere = registry / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (registry / "workspaces").mkdir()
    (registry / "workspaces" / "linked").symlink_to(elsewhere)
    with pytest.raises(workspaces.WorkspaceError, match="symbolic link. Nothing was created"):
        workspaces.create("linked")
    assert list(elsewhere.iterdir()) == []
    loose = _left_by_a_stopped_create(registry, "loose")
    os.chmod(loose, 0o755)
    with pytest.raises(workspaces.WorkspaceError, match="not 700. Run: chmod 700"):
        workspaces.create("loose")
    assert oct(loose.stat().st_mode & 0o777) == "0o755"


# --- I4R2-5: the list keeps a note too; deleting the mark file is not enough ------------


def test_deleting_the_mark_file_after_a_switch_does_not_open_local_approval(registry, monkeypatch):
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    w = registry / "w"
    w.mkdir()
    workspaces.register("w", str(w))
    workspaces.set_active("w")
    (w / workspaces.NEEDS_LOGIN_FILENAME).unlink()
    assert json.loads(workspaces.registry_path().read_text())["workspaces"]["w"][workspaces.LIST_NOTE_KEY]
    from tests.test_workspace_login_and_bot import _engine_by_resolution

    engine = _engine_by_resolution(monkeypatch)
    r, _ = _approve_locally(engine)
    assert r.status_code == 403 and "created or switched to" in r.json()["detail"], r.text
    assert "w" in workspaces.machine_login_state()["marked"]


def test_a_created_workspace_is_noted_in_the_list_and_found_from_a_pinned_engine(registry, monkeypatch):
    workspaces.create("c")
    folder = registry / "workspaces" / "c"
    (folder / workspaces.NEEDS_LOGIN_FILENAME).unlink()
    engine = _engine_for(folder, monkeypatch)  # pinned by KOMPANY_DATA_DIR; the active one is still default
    r, _ = _approve_locally(engine)
    assert r.status_code == 403 and "created or switched to" in r.json()["detail"], r.text
