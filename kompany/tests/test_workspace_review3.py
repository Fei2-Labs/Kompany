"""Item 4, corrections after the independent review of round 3.

* the default folder ``~/.kompany`` always belongs to the login scan;
* no ``fcntl``, no ``os.getuid``, no sync of a folder (Windows, simulated);
* one lock beside the workspace list for register, create, remove and switch;
* a hand-damaged ``active``; the refusal names the workspace that is the reason;
* the scan never drops this process's SQLite locks and never raises.

Invented data in temporary folders only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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
from tests.test_workspace_round3 import _empty_config_db, _hold, _tree


@pytest.fixture
def home(registry, monkeypatch):  # noqa: F811
    """The default workspace of this 'computer': ``~/.kompany`` below a temporary HOME."""
    default = Path("~/.kompany").expanduser()
    assert registry in default.parents
    return default


def _list_file() -> Path:
    return Path(os.environ["KOMPANY_WORKSPACES_FILE"])


def _refused_and_pending(engine) -> str:
    """Local approval over the API is refused and the card stays pending; the refusal text."""
    aid = file_card(engine, "system_alert")
    r = _local_client().post(f"/approvals/{aid}/approve", json={}, headers=LOCAL)
    assert r.status_code == 403, r.text
    status = engine.db.execute("SELECT status FROM approval_requests WHERE id = ?", (aid,)).fetchone()["status"]
    assert status == "pending"
    return r.json()["detail"]


# --- the default folder is always scanned ---------------------------------------------------


@pytest.mark.parametrize("case", ["no-list", "redirected", "list-without-it", "list-names-another-default"])
def test_a_login_in_the_default_folder_protects_a_pinned_engine(home, registry, monkeypatch, case):  # noqa: F811
    x = registry / "brand-x"
    x.mkdir()
    login = home
    if case == "redirected":
        login = registry / "moved"
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(f"data_dir: {login}\n")
    _seen_folder(login)  # as 0.1.40 wrote it; no engine of this version ever started there
    if case == "list-without-it":
        _write_registry(registry, {"x": x}, "x")
    elif case == "list-names-another-default":
        _write_registry(registry, {"default": x}, "default")
    engine = _engine_for(x, monkeypatch)
    assert "a login has been set on this computer" in _refused_and_pending(engine)
    assert workspaces.login_seen_path().exists()


def test_a_default_folder_that_cannot_be_read_is_named_in_the_refusal(home, registry, monkeypatch):  # noqa: F811
    home.mkdir(parents=True)
    (home / "kompany.db").write_bytes(b"not a database at all, " * 100)
    detail = _refused_and_pending(_engine_for(registry / "brand-x", monkeypatch))
    assert f"workspace default ({home}) cannot be checked" in detail
    assert "remove the workspace from the list" not in detail  # there is no list


@pytest.mark.parametrize("case", ["absent", "empty", "used-without-login"])
def test_a_computer_without_any_login_still_approves(home, registry, monkeypatch, case):  # noqa: F811
    if case == "empty":
        home.mkdir(parents=True)
    elif case == "used-without-login":
        _empty_config_db(home, wal=True)
    r, _ = _approve_locally(_engine_for(registry / "brand-x", monkeypatch))
    assert r.status_code == 200, r.text


# --- a system without fcntl, os.getuid and folder sync ---------------------------------------


@pytest.fixture
def like_windows(monkeypatch):
    import shutil

    real_open = os.open
    monkeypatch.setattr(shutil, "_use_fd_functions", False)  # as shutil itself decides on Windows

    def no_folders(path, flags, *args, **kwargs):
        if os.path.isdir(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setitem(sys.modules, "fcntl", None)  # a late import fails as well
    monkeypatch.setattr(workspaces, "fcntl", None, raising=False)
    monkeypatch.delattr(os, "getuid")
    monkeypatch.setattr(os, "open", no_folders)


def test_without_fcntl_the_list_can_be_changed_in_every_way(registry, monkeypatch, like_windows):  # noqa: F811
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    names = lambda: {w["name"] for w in workspaces.workspaces_list()["workspaces"]}  # noqa: E731
    workspaces.register("one", str(registry / "one"))
    assert workspaces.create("two")["created"] is True
    assert (registry / "workspaces" / "two").is_dir()
    assert workspaces.set_active("two")["active"] is True
    assert workspaces.remove("one")["removed"] is True
    assert names() == {"default", "two"}
    assert sorted(p.name for p in _list_file().parent.iterdir()
                  if p.name.startswith(_list_file().name)) == [_list_file().name]


def test_without_owner_numbers_a_left_folder_is_reused_and_the_answer_says_what_was_not_checked(
        registry, monkeypatch, like_windows):  # noqa: F811
    left = registry / "workspaces" / "left"
    left.mkdir(parents=True)
    os.chmod(left, 0o777)  # what Windows reports for every folder
    (left / workspaces.NEEDS_LOGIN_FILENAME).write_text("mark")
    answer = workspaces.create("left")
    assert answer["created"] is True and "cannot be checked on this system" in answer["warnings"][0]


@pytest.mark.parametrize("login", [False, True], ids=["no-login", "login"])
def test_without_fcntl_the_check_before_a_local_approval_works(
        registry, monkeypatch, like_windows, caplog, login):  # noqa: F811
    from kompany.core.doctor import check_workspace_logins

    a, b = registry / "a", registry / "b"
    _empty_config_db(a, wal=True)
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "b")
    holder = _hold(a / "kompany.db", "write") if login else None  # read from a private copy
    try:
        engine = _engine_for(b, monkeypatch)
        old = b / ".login-scan" / "kompany-login-scan-old"
        old.mkdir(parents=True)
        os.utime(old, (1, 1))
        if login:
            _refused_and_pending(engine)
        else:
            r, _ = _approve_locally(engine)
            assert r.status_code == 200, r.text
            assert not old.exists()
        assert check_workspace_logins(engine)["status"] == "ok"
        assert "Could not look at the workspaces" not in caplog.text
    finally:
        if holder is not None:
            holder.communicate("done\n", timeout=60)


# --- one lock beside the list ------------------------------------------------------------------

_RUN = r"""
import sys, time
mode, action, name, start = sys.argv[1:5]
if mode == "no-fcntl":
    sys.modules["fcntl"] = None
from kompany.config import workspaces as w
real = w._save_registry
def slow(data):
    time.sleep(0.4)  # between reading and writing the list
    real(data)
w._save_registry = slow
while time.time() < float(start):
    time.sleep(0.005)
try:
    (w.create(name) if action == "create" else w.register(name, "/nowhere/" + name))
    print("done")
except w.WorkspaceError as exc:
    print("refused:", exc)
"""


def _two_at_once(mode: str, action: str, names: tuple[str, str]) -> list[str]:
    import time

    start = str(time.time() + 1.5)
    runs = [subprocess.Popen([sys.executable, "-c", _RUN, mode, action, n, start],
                             stdout=subprocess.PIPE, text=True) for n in names]
    return [p.communicate(timeout=60)[0].strip() for p in runs]


@pytest.mark.parametrize("mode", ["fcntl", "no-fcntl"])
def test_two_programs_creating_the_same_name_leave_one_whole_workspace(registry, mode):  # noqa: F811
    answers = sorted(_two_at_once(mode, "create", ("same", "same")))
    assert answers[0] == "done", answers
    assert "already exists. Nothing was created" in answers[1], answers
    folder = registry / "workspaces" / "same"
    assert folder.is_dir() and workspaces.needs_login(folder)
    assert "same" in {w["name"] for w in workspaces.workspaces_list()["workspaces"]}


@pytest.mark.parametrize("mode", ["fcntl", "no-fcntl"])
def test_two_programs_registering_different_names_both_stay(registry, mode):  # noqa: F811
    assert _two_at_once(mode, "register", ("one", "two")) == ["done", "done"]
    assert {"one", "two"} <= {w["name"] for w in workspaces.workspaces_list()["workspaces"]}


def test_a_list_held_by_another_program_is_a_plain_refusal(registry, monkeypatch):  # noqa: F811
    workspaces.register("one", str(registry / "one"))
    lock = _list_file().with_name(_list_file().name + ".lock")
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('locked', flush=True); sys.stdin.readline()\n"), str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        monkeypatch.setattr(workspaces, "LIST_LOCK_WAIT", 0.2, raising=False)
        before = _tree(registry)
        for call in (lambda: workspaces.create("two"), lambda: workspaces.register("two", "/x"),
                     lambda: workspaces.remove("one"), lambda: workspaces.set_active("one")):
            with pytest.raises(workspaces.WorkspaceError, match="Another program is changing .* Nothing was"):
                call()
        assert _tree(registry) == before
    finally:
        holder.communicate("done\n", timeout=60)


def test_a_folder_sync_that_fails_after_the_list_was_replaced_is_no_failure(registry, monkeypatch):  # noqa: F811
    import stat

    real = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    assert workspaces.create("p1")["created"] is True
    assert "p1" in {w["name"] for w in workspaces.workspaces_list()["workspaces"]}
    assert workspaces.needs_login(registry / "workspaces" / "p1")


def test_an_interruption_after_the_list_was_replaced_keeps_the_folder(registry, monkeypatch):  # noqa: F811
    real = workspaces._save_registry

    def interrupted(data):
        real(data)
        raise KeyboardInterrupt

    monkeypatch.setattr(workspaces, "_save_registry", interrupted)
    with pytest.raises(KeyboardInterrupt):
        workspaces.create("p2")
    assert "p2" in {w["name"] for w in workspaces.workspaces_list()["workspaces"]}
    assert workspaces.needs_login(registry / "workspaces" / "p2")


def test_a_folder_of_another_user_is_not_reused(registry, monkeypatch):  # noqa: F811
    left = registry / "workspaces" / "theirs"
    left.mkdir(parents=True)
    os.chmod(left, 0o700)
    before = _tree(registry)
    mine = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: mine + 1)
    with pytest.raises(workspaces.WorkspaceError, match="belongs to another user. Nothing was created"):
        workspaces.create("theirs")
    assert _tree(registry) == before


# --- a hand-damaged "active" --------------------------------------------------------------------


@pytest.mark.parametrize("active", [["only"], {"only": 1}, 7, None], ids=["list", "object", "number", "null"])
def test_an_active_of_the_wrong_kind_is_a_plain_refusal_everywhere(registry, monkeypatch, active):  # noqa: F811
    from kompany.core.doctor import check_workspace_logins

    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    only = registry / "only"
    only.mkdir()
    path = _list_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"active": active, "workspaces": {"only": {"data_dir": str(only)}}}))
    content = path.read_bytes()
    assert workspaces.active_data_dir() == only  # a start still finds a folder
    for call in (lambda: workspaces.create("new"), lambda: workspaces.register("new", "/x"),
                 lambda: workspaces.remove("only"), lambda: workspaces.set_active("only")):
        with pytest.raises(workspaces.WorkspaceError, match="names an active workspace .* Nothing was"):
            call()
    engine = _engine_for(only, monkeypatch)
    assert f"the workspace list {path} names an active workspace" in _refused_and_pending(engine)
    assert check_workspace_logins(engine)["status"] == "warn"
    assert path.read_bytes() == content


# --- the refusal names the real reason -----------------------------------------------------------


@pytest.mark.parametrize("by", ["mark", "note"])
def test_the_refusal_names_the_workspace_that_carries_the_mark(registry, monkeypatch, by):  # noqa: F811
    a, b = registry / "a", registry / "b"
    a.mkdir()
    b.mkdir()
    workspaces.register("a", str(a))
    workspaces.register("b", str(b))
    workspaces.set_active("a")
    if by == "note":
        (a / workspaces.NEEDS_LOGIN_FILENAME).unlink()
    text = workspaces.local_approval_blocker(b, "STEPS")
    assert f"workspace a ({a}) was created or switched to" in text
    assert "this workspace was created" not in text


@pytest.mark.parametrize("by", ["mark", "note"])
def test_the_refusal_names_the_active_workspace_in_its_own_folder(registry, monkeypatch, by):  # noqa: F811
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    a = registry / "a"
    a.mkdir()
    workspaces.register("a", str(a))
    workspaces.set_active("a")
    if by == "note":
        (a / workspaces.NEEDS_LOGIN_FILENAME).unlink()
    text = workspaces.local_approval_blocker(a, "STEPS")
    assert f"workspace a ({a}) was created or switched to" in text
    assert "this workspace was created" not in text


def test_without_an_own_folder_yet_the_reason_names_that_folder(registry, monkeypatch):  # noqa: F811
    a, b = registry / "a", registry / "not-yet"
    _empty_config_db(a, wal=True)
    holder = _hold(a / "kompany.db", "write")
    try:
        _write_registry(registry, {"a": a, "b": a}, "a")
        text = workspaces.local_approval_blocker(b, "STEPS")
        assert f"the data folder in use here ({b}) does not exist yet" in text
        assert not b.exists()
    finally:
        holder.communicate("done\n", timeout=60)


# --- the scan and this process's own database ------------------------------------------------------


def _own_locks(db: Path) -> list[str]:
    """This process's file locks on ``db`` (Linux)."""
    st = db.stat()
    where = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    rows = [line.split() for line in Path("/proc/locks").read_text().splitlines()]
    return sorted(" ".join(r[1:]) for r in rows if where in r and str(os.getpid()) in r)


def _open_engine_beside_the_active(registry, monkeypatch):  # noqa: F811
    """An engine open on workspace b while the resolution of this process says a."""
    a, b = registry / "a", registry / "b"
    a.mkdir()
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "a")
    engine = _engine_for(b, monkeypatch)
    monkeypatch.delenv("KOMPANY_DATA_DIR", raising=False)
    engine.db.execute("SELECT 1")
    return b, engine


@pytest.mark.skipif(not os.path.exists("/proc/locks"), reason="needs /proc/locks (Linux)")
def test_the_check_and_doctor_keep_the_locks_on_the_open_database(registry, monkeypatch):  # noqa: F811
    from kompany.core.doctor import check_workspace_logins

    b, engine = _open_engine_beside_the_active(registry, monkeypatch)
    before = _own_locks(b / "kompany.db")
    if not before:
        pytest.skip("file locks are not visible in /proc/locks here")
    workspaces.local_approval_blocker(b, "STEPS")
    assert _own_locks(b / "kompany.db") == before
    check_workspace_logins(engine)
    assert _own_locks(b / "kompany.db") == before


def test_doctor_reads_an_open_database_of_this_process_through_sqlite_only(registry, monkeypatch):  # noqa: F811
    from kompany.core.doctor import check_workspace_logins

    b, engine = _open_engine_beside_the_active(registry, monkeypatch)
    opened = []
    real = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (opened.append(self), real(self, *a, **k))[1])
    check_workspace_logins(engine)
    assert b / "kompany.db" not in opened


def test_a_database_guarded_by_a_restore_is_unknown_not_an_exception(registry, monkeypatch):  # noqa: F811
    from kompany.state import db_guard

    a, b = registry / "a", registry / "b"
    _empty_config_db(a, wal=True)
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "b")
    with db_guard.guarded(a / "kompany.db"):  # the window in which a restore writes
        state = workspaces.machine_login_state(b)
        text = workspaces.local_approval_blocker(b, "STEPS")
    assert [u["workspace"] for u in state["unknown"]] == ["a"], state
    assert f"workspace a ({a}) cannot be checked" in text
