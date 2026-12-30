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

