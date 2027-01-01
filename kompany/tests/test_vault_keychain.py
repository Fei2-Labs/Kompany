"""The compromised key in the keychain (design v10 section 8) and the age of Kompany programs (section 5 step 6).

The keychain is never reached: reading and deleting are replaced by a fake
that holds one entry in memory. HOME points into the test folder, so the
default ``~/.kompany`` is a test folder too. Keys are made up here.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core import keychain_cleanup as kc
from kompany.core import process_age
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint


class FakeKeychain:
    def __init__(self, value=None, answer=None):
        self.value, self.answer, self.deletes, self.writes = value, answer, 0, 0

    def read(self):
        if self.answer:
            return {"answer": self.answer, "why": "test"}
        if self.value:
            return {"answer": "found", "key": self.value}
        return {"answer": "none", "why": "no entry"}

    def delete(self, key):
        self.deletes += 1
        if self.value == key:
            self.value = None
            return {"answer": "deleted"}
        return {"answer": "other"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert Path("~/.kompany").expanduser() == home / ".kompany"
    return home


@pytest.fixture
def chain(monkeypatch):
    fake = FakeKeychain()
    monkeypatch.setattr(kc, "_read", fake.read)
    monkeypatch.setattr(kc, "_delete", fake.delete)
    return fake


def _folder(path: Path, key: str | None, *, fingerprint: str | None = "same", rows=(("a", b"x"),)) -> Path:
    """A data folder with a database (vault rows under ``key``) and a key file."""
    path.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path / "kompany.db")
    conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT)")
    data_key = key or Fernet.generate_key().decode()
    for name, plain in rows:
        conn.execute("INSERT INTO credential_vault VALUES (?, ?)",
                     (name, Fernet(data_key.encode()).encrypt(plain).decode()))
    if fingerprint == "same":
        kr.write_db_fingerprint(conn, data_key)
    elif fingerprint:
        conn.execute("INSERT INTO company_config VALUES (?, ?, '')", (kr.FINGERPRINT_KEY, fingerprint))
    conn.commit()
    conn.close()
    if key:
        kr.write_private_atomic(kr.key_file_path(path), key.encode())
    return path


def _register(*folders: Path) -> None:
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"workspaces": {f"w{i}": {"data_dir": str(f)} for i, f in enumerate(folders)},
                                "active": "w0"}))


def _new() -> str:
    return Fernet.generate_key().decode()


# -- what the keychain holds --------------------------------------------------------------

@pytest.mark.parametrize("answer,expected", [("found", "yes"), ("other", "no"), ("none", "no"),
                                             ("unknown", "unknown")])
def test_keychain_answers(chain, answer, expected):
    k0 = _new()
    if answer == "found":
        chain.value = k0
    elif answer == "other":
        chain.value = _new()
    elif answer == "unknown":
        chain.answer = "unknown"
    assert kc.keychain_holds(k0) == expected


# -- section 8, point 1 and 2: which folders may need the entry -----------------------------

def test_the_compromised_flow_does_not_delete_an_entry_that_a_needs(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    a = _folder(tmp_path / "a", None, fingerprint=key_fingerprint(k0))  # opens only through the keychain
    b = _folder(tmp_path / "b", k1)
    _register(a, b)
    chain.value = k0
    asked = []
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: asked.append(q) or kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0 and chain.deletes == 0
    assert str(a) in " ".join(texts) and "own" in " ".join(texts)
    assert asked == []  # refused before anybody is asked
    assert k0 not in " ".join(texts) and k1 not in " ".join(texts)


def test_the_entry_is_deleted_when_all_have_files_and_a_person_confirms(home, chain, tmp_path):
    k0, k1, k2 = _new(), _new(), _new()
    a = _folder(tmp_path / "a", k2)
    b = _folder(tmp_path / "b", k1)
    old = _folder(tmp_path / "old", k2, fingerprint=None)  # not upgraded yet: its key file opens every row
    _register(a, b, old)
    chain.value = k0
    asked = []
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: asked.append(q) or kc.UNREGISTERED_SENTENCE)
    assert status == "deleted" and chain.value is None and chain.deletes == 1
    assert len(asked) == 1 and str(a) in asked[0] and str(old) in asked[0]
    assert k0 not in asked[0] + " ".join(texts)


def test_without_the_typed_sentence_nothing_is_deleted(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    _register(b)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: "yes")
    assert status == "kept" and chain.value == k0 and chain.deletes == 0
    assert "--compromised --resume" in " ".join(texts)


@pytest.mark.parametrize("broken", ["not json", '{"workspaces": 3}', '{"nothing": {}}'])
def test_a_broken_workspace_list_refuses_the_delete(home, chain, tmp_path, broken):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    path = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(broken)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0
    assert str(path) in " ".join(texts)


@pytest.mark.parametrize("case", ["not-mounted", "no-key-file", "wrong-key-file", "unreadable-config",
                                  "old-key-file-opens-nothing", "default-folder"])
def test_a_folder_that_may_need_the_entry_refuses(home, chain, tmp_path, case):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    other = tmp_path / "other"
    if case == "not-mounted":
        pass
    elif case == "no-key-file":
        _folder(other, None, fingerprint=key_fingerprint(k0))
    elif case == "wrong-key-file":
        _folder(other, _new(), fingerprint=key_fingerprint(k0))
    elif case == "unreadable-config":
        other.mkdir()
        (other / "config.yaml").write_text("data_dir: [unclosed")
    elif case == "old-key-file-opens-nothing":
        _folder(other, _new(), fingerprint=None)
        conn = sqlite3.connect(other / "kompany.db")
        conn.execute("UPDATE credential_vault SET ciphertext = ?", (Fernet(k0.encode()).encrypt(b"x").decode(),))
        conn.commit()
        conn.close()
    elif case == "default-folder":
        other = home / ".kompany"
        _folder(other, None, fingerprint=key_fingerprint(k0))
    _register(b) if case == "default-folder" else _register(b, other)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0 and chain.deletes == 0
    assert str(other) in " ".join(texts)


def test_a_folder_with_the_same_key_in_its_own_file_is_named_but_does_not_block(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    a = _folder(tmp_path / "a", k0)
    b = _folder(tmp_path / "b", k1)
    _register(a, b)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "deleted"
    assert any(str(a) in t and "own compromised rotation" in t for t in texts)


def test_an_entry_with_another_key_is_left_alone(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    _register(b)
    chain.value = _new()
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: pytest.fail("not asked"))
    assert status == "deleted" and chain.value is not None and chain.deletes == 0


def test_an_unreadable_keychain_is_unknown_and_not_finished(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    chain.answer = "unknown"
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: pytest.fail("not asked"))
    assert status == "unknown" and chain.deletes == 0 and "--resume" in texts[0]


def test_a_keychain_entry_that_cannot_be_deleted_is_reported(home, chain, tmp_path, monkeypatch):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    _register(b)
    chain.value = k0
    monkeypatch.setattr(kc, "_delete", lambda key: {"answer": "failed", "why": "deleting failed (test)"})
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0
    assert "could not be deleted" in texts[-1] and "Keychain Access" in texts[-1]


def test_unknown_after_the_delete_is_not_reported_as_deleted(home, chain, tmp_path, monkeypatch):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    _register(b)
    chain.value = k0

    def delete(key):
        chain.answer = "unknown"
        return {"answer": "unknown"}
    monkeypatch.setattr(kc, "_delete", delete)
    status, _texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "unknown"


def test_nothing_is_ever_written_to_the_keychain(home, tmp_path, monkeypatch):
    """The child that deletes compares first and only deletes; no ``set_password`` anywhere."""
    import sys
    import types

    calls = []
    fake = types.SimpleNamespace(
        get_password=lambda s, a: calls.append(("get", s, a)) or "stored-value",
        delete_password=lambda s, a: calls.append(("delete", s, a)),
        set_password=lambda *a: calls.append(("set",)),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    assert kc._delete_here("kompany-test-x", "acc", "another-value")["answer"] == "other"
    assert kc._delete_here("kompany-test-x", "acc", "stored-value")["answer"] == "deleted"
    assert ("set",) not in calls and [c[0] for c in calls] == ["get", "get", "delete"]
    source = Path(kc.__file__).read_text() + Path(process_age.__file__).read_text()
    assert "set_password" not in source


def test_the_key_goes_to_the_child_on_standard_input_only(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["input"] = cmd, kw.get("input")

        class Out:
            stdout = '{"answer": "deleted"}\n'
        return Out()
    monkeypatch.setattr(kc.subprocess, "run", run)
    key = _new()
    assert kc._delete(key)["answer"] == "deleted"
    assert key not in " ".join(seen["cmd"]) and seen["input"].strip() == key


def test_a_child_that_hangs_counts_as_unknown(monkeypatch):
    def run(cmd, **kw):
        raise kc.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(kc.subprocess, "run", run)
    assert kc._delete(_new())["answer"] == "unknown"
    assert kc.TIMEOUT == 20.0


# -- process age ------------------------------------------------------------------------------

def test_a_kompany_process_older_than_the_key_file_is_found(monkeypatch):
    now = time.time()
    rows = [(os.getpid(), "python -m kompany vault retire-key", now - 999),  # this program: left out
            (101, "/usr/bin/kompany-engine serve", now - 500),
            (102, "python3 -m kompany.interfaces.remote", now + 5),
            (103, "/usr/bin/vim notes", now - 500)]
    monkeypatch.setattr(process_age, "_processes", lambda: rows)
    assert process_age.kompany_processes_started_before(now) == [(101, "/usr/bin/kompany-engine serve")]


@pytest.mark.parametrize("rows", [None, [(104, "kompany serve", None)], [(105, "", 0.0)]],
                         ids=["no-list", "kompany-without-start-time", "unreadable-command-older"])
def test_unknown_start_time_means_cannot_tell(monkeypatch, rows):
    monkeypatch.setattr(process_age, "_processes", lambda: rows)
    assert process_age.kompany_processes_started_before(time.time()) is None


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs /proc (Linux)")
def test_on_linux_this_test_process_is_seen_with_its_real_start_time():
    rows = process_age._linux()
    assert rows is not None
    mine = [r for r in rows if r[0] == os.getpid()]
    assert mine and mine[0][2] is not None and mine[0][2] <= time.time()
    assert process_age.boot_time() is not None and process_age.boot_time() <= mine[0][2] + 1


def test_mac_ps_lines_are_read(monkeypatch):
    class Out:
        returncode = 0
        stdout = ("  201 Wed Dec 30 10:00:00 2026     /Applications/Kompany.app/Contents/MacOS/kompany-sidecar\n"
                  "  202 Thu Dec 31 09:00:00 2026     /bin/zsh\n")
    monkeypatch.setattr(process_age.subprocess, "run", lambda *a, **k: Out())
    rows = process_age._mac()
    assert [(r[0], r[2] is not None) for r in rows] == [(201, True), (202, True)]
    assert rows[0][2] < rows[1][2]


# -- review findings on 706371f -----------------------------------------------------------------

def test_f1_a_folder_whose_config_points_to_an_unmounted_data_folder_refuses(home, chain, tmp_path):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    w = tmp_path / "w"
    w.mkdir()
    missing = tmp_path / "external-disk" / "kompany-data"
    (w / "config.yaml").write_text(f"data_dir: {missing}\n")
    _register(b, w)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0 and chain.deletes == 0
    assert str(missing) in " ".join(texts) and "not mounted" in " ".join(texts)


@pytest.mark.parametrize("content", [b"this is not a database\n" * 300, b"SQLite format 3\x00" + b"\xff" * 4096])
def test_f2_an_unreadable_database_with_a_valid_key_file_refuses(home, chain, tmp_path, content):
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    c = tmp_path / "c"
    c.mkdir()
    (c / "kompany.db").write_bytes(content)
    kr.write_private_atomic(kr.key_file_path(c), _new().encode())
    _register(b, c)
    chain.value = k0
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "kept" and chain.value == k0
    assert str(c) in " ".join(texts) and "cannot be read" in " ".join(texts)


@pytest.mark.parametrize("name", ["backup #2", "backup ?2", "backup %23"])
def test_b3_2_a_folder_name_with_uri_characters_is_read_correctly(home, chain, tmp_path, name):
    """CISO 7.3 (B3-2): #, ? and %23 in a path must not hide a folder's database from the checks."""
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    c = _folder(tmp_path / name, k1)
    _register(b, c)
    chain.value = k0
    assert kc.workspaces_that_need_it(k0, b) == []
    status, _ = kc.delete_leaked_entry(k0, b, lambda q: kc.UNREGISTERED_SENTENCE)
    assert status == "deleted"


def test_f3_a_keychain_switched_off_is_unknown_not_absent(home, tmp_path, monkeypatch):
    """With KOMPANY_VAULT_KEYCHAIN=off the keychain was not looked at: never "does not hold"."""
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "off")
    k0, k1 = _new(), _new()
    b = _folder(tmp_path / "b", k1)
    assert kc.keychain_holds(k0) == "unknown"
    status, texts = kc.delete_leaked_entry(k0, b, lambda q: pytest.fail("not asked"))
    assert status == "unknown" and "not looked at" in texts[0] and "does not hold" not in texts[0]


@pytest.mark.parametrize("why,expected", [("keyring is not installed", "no"), ("backend keyring.backends.fail.Keyring", "no"),
                                          ("no entry", "no"), ("switched off in the settings", "unknown")])
def test_f3_each_none_answer_says_what_was_looked_at(chain, monkeypatch, why, expected):
    monkeypatch.setattr(kc, "_read", lambda: {"answer": "none", "why": why})
    k0 = _new()
    assert kc.keychain_holds(k0) == expected
    status, texts = kc.delete_leaked_entry(k0, Path("/nonexistent-b2"), lambda q: kc.UNREGISTERED_SENTENCE)
    if expected == "no":
        assert status == "deleted"
        assert ("no Kompany entry" in texts[0]) if why == "no entry" else ("no keychain for Kompany" in texts[0])


@pytest.mark.parametrize("command", [
    "uvicorn kompany.interfaces.api:app --host 127.0.0.1 --port 8000",
    "/opt/venv/bin/python /opt/venv/bin/gunicorn -k uvicorn.workers.UvicornWorker kompany.interfaces.api:app",
    "python3 -W ignore -m kompany.interfaces.remote",
    "python3 -X dev -m kompany",
    "/Users/u/My Python/bin/python3 -m kompany.interfaces.mcp_server",
    "/usr/local/bin/kompany serve",
    "/opt/venv/bin/python /opt/venv/bin/kompany vault status",
    "python3 -c from kompany.interfaces.cli import app; app()",
    "/Applications/Kompany.app/Contents/MacOS/kompany-sidecar",
    "KOMPANY-MCP",
    # Named too, on purpose: refusing once too often is fine, missing one is not.
    "vim /home/u/kompany/src/kompany/core/vault_retire.py",
    "sh -c cd kompany && make test",
])
def test_f12_every_command_line_that_names_kompany_counts(monkeypatch, command):
    now = time.time()
    monkeypatch.setattr(process_age, "_processes", lambda: [(4321, command, now - 60)])
    assert process_age.kompany_processes_started_before(now) == [(4321, command)]
    assert "shell or an editor" in process_age.WHAT_IT_IS and "close it or check it" in process_age.WHAT_IT_IS


def test_a_command_line_without_kompany_does_not_count(monkeypatch):
    monkeypatch.setattr(process_age, "_processes", lambda: [(1, "/usr/bin/vim notes.txt", 0.0)])
    assert process_age.kompany_processes_started_before(time.time()) == []


def test_the_delete_child_runs_isolated(monkeypatch):
    """CISO 7.2: the child starts with -I; an answer that cannot be read counts as not known."""
    assert kc._delete_command()[1:3] == ["-I", "-m"]

    class Out:
        stdout = "something else\n"
    monkeypatch.setattr(kc.subprocess, "run", lambda *a, **k: Out())
    assert kc._delete(_new())["answer"] == "unknown"


def test_the_sidecar_runs_the_keychain_delete_child(monkeypatch, capsys):
    import importlib.util
    import io
    import sys

    sidecar_path = Path(__file__).resolve().parents[1] / "sidecar_main.py"
    spec = importlib.util.spec_from_file_location("sidecar_main_under_test", sidecar_path)
    sidecar_main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sidecar_main)

    k0 = _new()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cmd = kc._delete_command()
    assert cmd[1:] == ["keychain-delete"]
    monkeypatch.setattr(kc, "_delete_here", lambda service, account, key: {"answer": "deleted", "key": "x"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(k0 + "\n"))
    assert sidecar_main.main(cmd[1:]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"answer": "deleted", "key": "x"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(k0 + "\n"))
    assert sidecar_main.main(["keychain-delete"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["answer"] == "deleted"
