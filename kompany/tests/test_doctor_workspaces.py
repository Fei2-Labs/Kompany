"""``kompany doctor`` and the workspaces (CISO 7.5 condition 4, 7.7, 7.8 point 7).

Doctor passes the engine's own data folder to the login scan, so the scan never
opens and closes the engine's live database as if it were a foreign one: that
would drop the engine's SQLite locks. It also names folders that carry the mark
but are in no list entry.
"""

from __future__ import annotations

import os
import sys

import pytest

from kompany.config import workspaces
from kompany.core.approval_identity import DASHBOARD_LOCAL, Actor
from kompany.core.doctor import check_workspace_logins
from tests.test_workspace_login_and_bot import (  # noqa: F401  (the fixture is used by name)
    _engine_for,
    _write_registry,
    registry,
)


def _locks(folder) -> list[str]:
    """This computer's locks on kompany.db and its two side files, by inode (no process numbers)."""
    inodes = {}
    for name in ("kompany.db", "kompany.db-wal", "kompany.db-shm"):
        path = folder / name
        if path.exists():
            inodes[str(path.stat().st_ino)] = name
    found = []
    with open("/proc/locks") as fh:
        for line in fh:
            parts = line.split()
            inode = parts[5].rsplit(":", 1)[-1] if len(parts) >= 8 else ""
            if inode in inodes:
                found.append(" ".join([inodes[inode], *parts[1:4], *parts[6:8]]))
    return sorted(found)


@pytest.fixture
def engine_elsewhere(registry, monkeypatch):  # noqa: F811
    """An engine on folder ``mine`` while the current data folder of the process is another one."""
    mine, other = registry / "mine", registry / "other"
    mine.mkdir()
    other.mkdir()
    engine = _engine_for(mine, monkeypatch)
    _write_registry(registry, {"mine": mine, "other": other}, "other")
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(other))
    engine.db.execute("SELECT count(*) FROM audit_log").fetchone()  # the connection is open
    yield engine, mine
    engine.db.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/locks exists on Linux only")
def test_doctor_leaves_the_engines_own_database_locks_alone(engine_elsewhere):
    engine, mine = engine_elsewhere
    assert workspaces.current_data_dir() != mine
    before = _locks(mine)
    assert any(line.startswith("kompany.db ") for line in before), before  # there is a lock to lose
    node = check_workspace_logins(engine)
    assert _locks(mine) == before, node


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/locks exists on Linux only")
def test_the_check_for_a_local_approval_leaves_the_engines_own_database_locks_alone(engine_elsewhere):
    engine, mine = engine_elsewhere
    before = _locks(mine)
    assert any(line.startswith("kompany.db ") for line in before), before
    engine._local_mode_refusal(Actor(DASHBOARD_LOCAL))
    assert _locks(mine) == before


def test_doctor_passes_the_engines_own_folder(engine_elsewhere, monkeypatch):
    engine, mine = engine_elsewhere
    seen = []
    real = workspaces.machine_login_state

    def state(current=None, *args, **kwargs):
        seen.append(current)
        return real(current, *args, **kwargs)

    monkeypatch.setattr(workspaces, "machine_login_state", state)
    check_workspace_logins(engine)
    assert [os.fspath(s) for s in seen] == [os.fspath(mine)]


def test_doctor_names_marked_folders_that_are_not_in_the_list(engine_elsewhere, registry, monkeypatch):  # noqa: F811
    engine, _mine = engine_elsewhere
    root = registry / "workspaces-root"
    left = root / "left"
    left.mkdir(parents=True)
    monkeypatch.setenv("KOMPANY_WORKSPACES_ROOT", str(root))
    clean = check_workspace_logins(engine)
    assert str(left) not in clean["detail"]
    workspaces.mark_needs_login(left)
    node = check_workspace_logins(engine)
    assert node["status"] == "warn" and str(left) in node["detail"]
    assert "not in the workspace list" in node["detail"]
