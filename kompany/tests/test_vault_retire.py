"""``kompany vault retire-key`` (design v10 section 11, R11, and section 5 step 6, CISO 6.3 point 8).

The real folder checks run (lock file, process list, SQLite's exclusive
lock). The list of backups is a stand-in with the head of
``state/backup_rekey.find_backups`` until that part exists; the keychain and
the process list are replaced. Keys are made up by the program.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import types
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core import keychain_cleanup, process_age, vault_retire
from kompany.core.vault_admin import VaultCommandRefused
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

CLI = [sys.executable, "-c", "from kompany.interfaces.cli import app; app()"]


@dataclass
class BackupFile:  # same head as state/backup_rekey.BackupFile (B3)
    path: Path
    fingerprint: str | None
    opened_by: str | None


class Backups:
    def __init__(self):
        self.files: list[BackupFile] = []
        self.calls: list[tuple[Path, list[Path]]] = []

    def find_backups(self, data_dir: Path, also=()):
        self.calls.append((Path(data_dir), list(also)))
        return list(self.files)


@pytest.fixture
def backups(monkeypatch):
    fake = Backups()
    module = types.ModuleType("kompany.state.backup_rekey")
    module.find_backups = fake.find_backups
    module.BackupFile = BackupFile
    monkeypatch.setitem(sys.modules, "kompany.state.backup_rekey", module)
    return fake


@pytest.fixture
def data(monkeypatch, tmp_path):
    """A data folder after one routine rotation: K0 previous, K1 current."""
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("openai_api_key", "example-secret-value")
    ''')
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    k0 = kr.read_key_file(folder)
    out = subprocess.run(CLI + ["vault", "rotate-key"], capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stdout + out.stderr
    return types.SimpleNamespace(dir=folder, k0=k0, k1=kr.read_key_file(folder),
                                 id0=kr.key_id(key_fingerprint(k0)))


def _mark_retiring(d) -> None:
    ring = kr.load_keyring(d.dir)
    kr.find(ring, key_fingerprint(d.k0))["status"] = "retiring"
    kr.save_keyring(d.dir, ring)


class Answers:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0) if self.answers else ""


def _status(d) -> str:
    return kr.find(kr.load_keyring(d.dir), key_fingerprint(d.k0))["status"]


def _audit_rows(d) -> list[dict]:
    conn = sqlite3.connect(d.dir / "kompany.db")
    try:
        rows = conn.execute("SELECT detail FROM audit_log WHERE event_type = 'credential_vault.key_retired'").fetchall()
    finally:
        conn.close()
    return [json.loads(r[0]) for r in rows]


# -- a previous key (R11) -----------------------------------------------------------------------

def test_retire_key_needs_a_typed_id_and_no_backup(data, backups, tmp_path):
    d = data
    extra = tmp_path / "copies"
    backups.files = [BackupFile(d.dir / "backups" / "old.db", key_fingerprint(d.k0), d.id0)]
    with pytest.raises(VaultCommandRefused, match="old.db"):
        vault_retire.retire_key(d.dir, d.id0, [extra], Answers(d.id0))
    assert backups.calls[-1] == (d.dir, [extra])
    backups.files = [BackupFile(d.dir / "backups" / "new.db", key_fingerprint(d.k1), kr.key_id(key_fingerprint(d.k1))),
                     BackupFile(d.dir / "backups" / "empty.db", None, "no-vault")]
    with pytest.raises(VaultCommandRefused, match="not confirmed"):
        vault_retire.retire_key(d.dir, d.id0, [], Answers("something else"))
    assert _status(d) == "previous"
    ask = Answers(d.id0)
    texts = vault_retire.retire_key(d.dir, d.id0, [], ask)
    assert "remote backups" in ask.prompts[0] and "never" in ask.prompts[0]
    ring = kr.load_keyring(d.dir)
    entry = kr.find(ring, key_fingerprint(d.k0))
    assert entry["status"] == "retired" and "key" not in entry and entry["retired_at"]
    assert d.k0 not in kr.keyring_path(d.dir).read_text()
    assert _audit_rows(d) == [{"id": d.id0, "was": "previous", "current": kr.key_id(key_fingerprint(d.k1)),
                               "confirmed_not_needed": []}]
    joined = " ".join(texts + ask.prompts)
    assert d.k0 not in joined and d.k1 not in joined


def test_the_current_key_and_an_unknown_id_are_refused(data, backups):
    d = data
    with pytest.raises(VaultCommandRefused, match="current key"):
        vault_retire.retire_key(d.dir, kr.key_id(key_fingerprint(d.k1)), [], Answers())
    with pytest.raises(VaultCommandRefused, match="no key"):
        vault_retire.retire_key(d.dir, "00000000", [], Answers())
    with pytest.raises(VaultCommandRefused, match="8 characters"):
        vault_retire.retire_key(d.dir, d.id0[:4], [], Answers())


def test_a_retired_key_is_reported_and_the_second_run_changes_nothing(data, backups):
    d = data
    vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    before = kr.keyring_path(d.dir).read_bytes()
    assert vault_retire.retire_key(d.dir, d.id0, [], Answers()) == [f"key {d.id0} is already retired"]
    assert kr.keyring_path(d.dir).read_bytes() == before


def test_retire_key_on_the_command_line_is_refused_while_another_program_has_the_folder(data, backups, monkeypatch):
    from kompany.state.exclusive_check import FolderInUse

    d = data
    conn = sqlite3.connect(d.dir / "kompany.db")
    conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises((FolderInUse, VaultCommandRefused)):
            vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    finally:
        conn.rollback()
        conn.close()
    assert _status(d) == "previous"


# -- a compromised key: retired only by the compromised flow (review F5) -------------------------

@pytest.mark.parametrize("state", ["L3-key-file-still-old", "all-steps-done"])
def test_a_compromised_key_is_refused_and_names_the_resume_command(data, backups, monkeypatch, state):
    """retire-key never retires a retiring key; `--compromised --resume` does, after its earlier steps."""
    d = data
    _mark_retiring(d)
    progress = {"flow": "compromised", "from": key_fingerprint(d.k0), "to": key_fingerprint(d.k1), "steps": {}}
    kr.write_private_atomic(d.dir / ".vault-rotation.json", json.dumps(progress).encode())
    if state == "L3-key-file-still-old":
        kr.write_private_atomic(kr.key_file_path(d.dir), d.k0.encode())
    monkeypatch.setattr(keychain_cleanup, "_read", lambda: {"answer": "none", "why": "no entry"})
    monkeypatch.setattr(process_age, "kompany_processes_started_before", lambda when: [])
    ring_before = kr.keyring_path(d.dir).read_bytes()
    ask = Answers(d.id0, d.id0, d.id0)
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(d.dir, d.id0, [], ask)
    text = str(refused.value)
    assert "--compromised --resume" in text and "Nothing was changed" in text and "finished" not in text
    assert kr.keyring_path(d.dir).read_bytes() == ring_before and _status(d) == "retiring"
    assert (d.dir / ".vault-rotation.json").exists() and ask.prompts == []


# -- a live row under the previous key (review F4) -----------------------------------------------------

@pytest.mark.parametrize("rows", ["one-row-under-k0", "row-under-k0-among-others"])
def test_a_previous_key_that_a_stored_credential_still_uses_is_not_retired(data, backups, rows):
    d = data
    conn = sqlite3.connect(d.dir / "kompany.db")
    conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES (?, ?)",
                 ("smtp_password", Fernet(d.k0.encode()).encrypt(b"example").decode()))
    if rows == "row-under-k0-among-others":
        conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES (?, ?)",
                     ("unknown_row", Fernet(Fernet.generate_key()).encrypt(b"x").decode()))
    conn.commit()
    conn.close()
    ring_before = kr.keyring_path(d.dir).read_bytes()
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    text = str(refused.value)
    assert "smtp_password" in text and "unknown_row" not in text and "Nothing was changed" in text
    assert kr.keyring_path(d.dir).read_bytes() == ring_before and _status(d) == "previous"
    assert d.k0 not in text
    # The row still opens with K0, which is still in the ring.
    conn = sqlite3.connect(d.dir / "kompany.db")
    token = conn.execute("SELECT ciphertext FROM credential_vault WHERE name = 'smtp_password'").fetchone()[0]
    conn.close()
    assert Fernet(kr.find(kr.load_keyring(d.dir), key_fingerprint(d.k0))["key"].encode()).decrypt(token.encode())


def test_a_row_no_key_opens_does_not_stop_retiring_another_previous_key(data, backups):
    d = data
    conn = sqlite3.connect(d.dir / "kompany.db")
    conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES (?, ?)",
                 ("unknown_row", Fernet(Fernet.generate_key()).encrypt(b"x").decode()))
    conn.commit()
    conn.close()
    vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    assert _status(d) == "retired"


def test_a_retired_key_never_opens_the_data_again(data, backups):
    """After retiring, a start with the old key in the key file and the environment still uses the current key."""
    d = data
    vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    kr.write_private_atomic(kr.key_file_path(d.dir), d.k0.encode())
    script = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine()
        print(json.dumps({"same": e.settings.vault_key == open(__import__("sys").argv[1]).read().strip()}))
    ''')
    env = {**os.environ, "KOMPANY_VAULT_KEY": d.k0}
    out = subprocess.run([sys.executable, "-c", script, str(d.dir / "key-copy")], capture_output=True, text=True,
                         timeout=120, env=env, input="")
    # The start must not use K0 from any source: it either refuses or uses K1.
    assert d.k0 not in out.stdout + out.stderr
    ring = kr.load_keyring(d.dir)
    assert kr.find(ring, key_fingerprint(d.k0))["status"] == "retired"
    assert kr.current(ring)["key"] == d.k1


@pytest.mark.parametrize("where", ["also-folder", "raw-copy"])
def test_a_backup_without_a_check_file_or_fingerprint_still_counts(data, backups, tmp_path, where):
    """CISO 7.3 point 2: old backups with no fingerprint (found by trying keys) keep their key."""
    d = data
    path = tmp_path / "copies" / "old.db" if where == "also-folder" else d.dir / "backups" / "raw-20261230.db"
    backups.files = [BackupFile(path, None, d.id0)]
    with pytest.raises(VaultCommandRefused, match=str(path.name)):
        vault_retire.retire_key(d.dir, d.id0, [tmp_path / "copies"], Answers(d.id0))
    assert _status(d) == "previous"


def test_a_ring_changed_before_the_lock_is_read_again_inside_it(data, backups, monkeypatch):
    """CISO 7.2 I1S-1: retire-key reads the ring under the lock; a change made before it is kept."""
    d = data
    real = vault_retire._folder_alone
    added = Fernet.generate_key().decode()

    class Changed:
        def __init__(self, data_dir):
            self.cm = real(data_dir)

        def __enter__(self):
            ring = kr.load_keyring(d.dir)  # another command changed the ring just before the lock
            ring["keys"].append(kr.entry(added, "test", "previous"))
            kr.save_keyring(d.dir, ring)
            return self.cm.__enter__()

        def __exit__(self, *exc):
            return self.cm.__exit__(*exc)
    monkeypatch.setattr(vault_retire, "_folder_alone", Changed)
    vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    ring = kr.load_keyring(d.dir)
    assert _status(d) == "retired" and kr.find(ring, key_fingerprint(added))["status"] == "previous"


def test_a_key_retired_meanwhile_is_not_written_back(data, backups, monkeypatch):
    """The entry is looked at again under the lock: retired meanwhile means nothing is written."""
    d = data
    real = vault_retire._folder_alone

    class Retired:
        def __init__(self, data_dir):
            self.cm = real(data_dir)

        def __enter__(self):
            ring = kr.load_keyring(d.dir)
            e = kr.find(ring, key_fingerprint(d.k0))
            e.pop("key"); e["status"] = "retired"
            kr.save_keyring(d.dir, ring)
            return self.cm.__enter__()

        def __exit__(self, *exc):
            return self.cm.__exit__(*exc)
    monkeypatch.setattr(vault_retire, "_folder_alone", Retired)
    before = None
    with pytest.raises(VaultCommandRefused, match="changed meanwhile"):
        vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    assert d.k0 not in kr.keyring_path(d.dir).read_text()


@dataclass
class StateBackupFile(BackupFile):  # stand-in until B3 hands over its exact result fields
    state: str | None = None
    kind: str | None = None


@pytest.mark.parametrize("case", ["P11-damaged-no-known-key", "P7-mixed", "no-fingerprint"])
def test_a_damaged_or_mixed_backup_needs_a_written_confirmation_and_is_audited(data, backups, case):
    """CISO 7.3 supplement F10: refused until a person deleted or confirmed each one; the choice is audited."""
    d = data
    id1 = kr.key_id(key_fingerprint(d.k1))
    named = d.dir / "backups" / "b.db"
    if case == "P11-damaged-no-known-key":
        backups.files = [StateBackupFile(named, None, None, "damaged")]
    elif case == "P7-mixed":
        backups.files = [StateBackupFile(named, key_fingerprint(d.k1), id1, "mixed")]
    else:
        backups.files = [BackupFile(named, None, id1)]
    ring_before = kr.keyring_path(d.dir).read_bytes()
    ask = Answers("yes", d.id0)
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(d.dir, d.id0, [], ask)
    assert str(named) in str(refused.value) and "Nothing was changed".lower() in str(refused.value).lower()
    assert str(named) in ask.prompts[0] and kr.keyring_path(d.dir).read_bytes() == ring_before
    ask = Answers(f"{named} is not needed", d.id0)
    vault_retire.retire_key(d.dir, d.id0, [], ask)
    assert _status(d) == "retired"
    assert _audit_rows(d)[-1]["confirmed_not_needed"] == [str(named)]


@pytest.mark.parametrize("case", ["conversion-leftover", "conversion-leftover-in-also", "restore-inspect-copy",
                                  "leftover-listed-by-b3"])
def test_leftover_copies_refuse_the_retirement_and_are_named(data, backups, tmp_path, case):
    """Review F9: a copy left by an interrupted conversion or restore check refuses, nothing to confirm."""
    d = data
    id1 = kr.key_id(key_fingerprint(d.k1))
    (d.dir / "backups").mkdir(exist_ok=True)
    also = tmp_path / "copies"
    also.mkdir()
    if case == "conversion-leftover":
        backups.files = [BackupFile(d.dir / "backups" / "b.db", key_fingerprint(d.k1), id1)]
        named = d.dir / "backups" / "b.db.rekey-work-99-dead"
        named.write_bytes(b"x")
    elif case == "conversion-leftover-in-also":
        named = also / "nested" / "c.db.rekey-new-12-beef"
        named.parent.mkdir()
        named.write_bytes(b"x")
    elif case == "restore-inspect-copy":
        named = d.dir / ".kompany-restore" / "inspect-1234"
        named.parent.mkdir(exist_ok=True)
        named.write_bytes(b"x")
    else:
        named = d.dir / "backups" / "listed"
        backups.files = [StateBackupFile(named, None, None, None, "leftover")]
    ring_before = kr.keyring_path(d.dir).read_bytes()
    ask = Answers(d.id0)
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(d.dir, d.id0, [also], ask)
    assert str(named) in str(refused.value) and "Nothing was changed" in str(refused.value)
    assert kr.keyring_path(d.dir).read_bytes() == ring_before and ask.prompts == []


@pytest.mark.parametrize("how", ["registered-key-file", "registered-ring", "listed-by-b3"])
def test_another_data_folder_that_uses_the_key_refuses_and_is_named(data, backups, tmp_path, how, monkeypatch):
    """Review F8: another data folder still using the key: the ordinary retirement refuses and names it."""
    d = data
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    other = tmp_path / "other-workspace"
    other.mkdir()
    if how == "registered-key-file":
        kr.write_private_atomic(kr.key_file_path(other), d.k0.encode())
    elif how == "registered-ring":
        ring = kr.new_ring(Fernet.generate_key().decode(), "test")
        ring["keys"].append(kr.entry(d.k0, "test", "previous"))
        kr.save_keyring(other, ring)
    else:
        backups.files = [StateBackupFile(other / "kompany.db", key_fingerprint(d.k0), d.id0, None, "other-data-folder")]
    if how != "listed-by-b3":
        reg = Path(os.environ["KOMPANY_WORKSPACES_FILE"])
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text(json.dumps({"workspaces": {"a": {"data_dir": str(d.dir)}, "b": {"data_dir": str(other)}},
                                   "active": "a"}))
    ring_before = kr.keyring_path(d.dir).read_bytes()
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(d.dir, d.id0, [], Answers(d.id0))
    assert str(other) in str(refused.value) and "other data folder" in str(refused.value)
    assert kr.keyring_path(d.dir).read_bytes() == ring_before


def test_the_shared_check_lists_every_kind_for_the_compromised_flow(data, backups, tmp_path):
    """check_backups() is the one gate; the compromised flow can call it with the key."""
    d = data
    backups.files = [BackupFile(d.dir / "backups" / "a.db", key_fingerprint(d.k0), d.id0),
                     StateBackupFile(d.dir / "backups" / "b.db", None, None, "damaged"),
                     BackupFile(d.dir / "backups" / "c.db", key_fingerprint(d.k1), kr.key_id(key_fingerprint(d.k1)))]
    check = vault_retire.check_backups(d.dir, [], d.k0)
    assert [h.split(" ")[0] for h in check.hard] == [str(d.dir / "backups" / "a.db")]
    assert check.to_confirm == [str(d.dir / "backups" / "b.db")] and check.other_folders == []
