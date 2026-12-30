"""Items 3 and 4, round 3: the whole-computer login scan and workspace creation.

* I4R2-1: a registered workspace is worked out by its own ``config.yaml``,
  never by the ``KOMPANY_DATA_DIR`` of the process that looks.
* I4R2-2: looking into another workspace changes nothing there: no new,
  missing or changed file, not even a time of change.
* I4R2-3: creating a workspace is all or nothing.

Invented tokens and keys only.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.config import workspaces
from tests.test_workspace_login_and_bot import (  # noqa: F401 — the fixture is used by name
    _approve_locally,
    _engine_for,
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


def test_a_list_that_breaks_during_the_decision_gives_the_plain_refusal(registry, monkeypatch):
    a, b = registry / "a", registry / "b"
    a.mkdir()
    b.mkdir()
    _write_registry(registry, {"a": a, "b": b}, "b")
    engine = _engine_for(b, monkeypatch)
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    real_read = Path.read_text
    reads = {"n": 0}

    def changing(self, *args, **kwargs):
        if self == path:
            reads["n"] += 1
            if reads["n"] > 1:  # every read after the first sees a list that broke meanwhile
                return "{broken"
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", changing)
    r, _ = _approve_locally(engine)
    assert r.status_code in (200, 403), r.text  # an answer, never a crash
    assert reads["n"] == 1, reads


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
