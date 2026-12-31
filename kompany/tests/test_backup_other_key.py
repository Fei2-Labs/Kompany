"""A backup made under another vault key is recognised before anything changes.

The restore decrypts the snapshot's vault rows with the live key; a snapshot
without rows is compared by the key fingerprint in its sidecar. A mismatch is
refused in plain words and the live database, the backup list and the
running engine stay as they were.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core.approval_identity import CLI, Actor
from kompany.core.engine import KompanyEngine
from kompany.state import vault_keyring as kr
from kompany.state.backup import BackupUnderOtherKey
from kompany.state.credentials import CredentialVaultStore
from kompany.state.vault_check import key_fingerprint
from tests.approval_cards import audit_rows

SECRET = "example-secret-0123456789"


@pytest.fixture
def key_a():
    return Fernet.generate_key().decode()


@pytest.fixture
def engine(tmp_path, monkeypatch, key_a):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key_a)
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    yield e
    e.db.close()


def _switch_live_key(engine) -> str:
    """Re-encrypt the live vault under a new key, as a finished rotation leaves it."""
    key_b = Fernet.generate_key().decode()
    engine.credentials.rotate_key(key_b)
    engine.settings.vault_key = key_b
    engine.credentials = CredentialVaultStore(engine.db, key_b)
    # A finished rotation also leaves the new key in the database's fingerprint, the ring and the key file.
    data_dir = Path(os.environ["KOMPANY_DATA_DIR"])
    kr.write_db_fingerprint(engine.db, key_b)
    engine.db.commit()
    ring = kr.load_keyring(data_dir)
    kr.current(ring)["status"] = "previous"
    ring["keys"].append(kr.entry(key_b, "generated", "current"))
    kr.save_keyring(data_dir, ring)
    kr.write_key_file(data_dir, key_b)
    return key_b


def _dump() -> list[str]:
    conn = sqlite3.connect(str(Path(os.environ["KOMPANY_DATA_DIR"]) / "kompany.db"))
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def test_the_sidecar_records_the_key_fingerprint_never_the_key(engine, key_a):
    backup = engine.create_backup(label="example")
    sidecar = Path(backup["path"]).with_suffix(".json").read_text()
    assert json.loads(sidecar)["vault_key_fingerprint"] == key_fingerprint(key_a)
    assert key_a not in sidecar


def test_a_backup_under_another_key_is_refused_and_nothing_changes(engine, key_a):
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="under-key-a")
    key_b = _switch_live_key(engine)
    engine.set_credential("openai_api_key", "example-live-value")
    before = _dump()
    backups_before = [b["id"] for b in engine.list_backups()]

    with pytest.raises(BackupUnderOtherKey) as refused:
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))

    assert "made under another vault key" in str(refused.value)
    assert "Your data was not changed. The refusal was noted in the audit log." in str(refused.value)
    after = _dump()
    # Only the refusal's audit row was added.
    assert [line for line in after if "backup.restore_refused" not in line and "'audit_log'" not in line] == [
        line for line in before if "'audit_log'" not in line
    ]
    assert [b["id"] for b in engine.list_backups()] == backups_before  # no automatic backup either
    assert engine.credentials.get("openai_api_key") == "example-live-value"
    rows = audit_rows(engine, "backup.restore_refused")
    assert rows and rows[-1]["entrance"] == CLI and rows[-1]["reason"] == "made under another vault key"
    text = json.dumps(rows)
    assert key_a not in text and key_b not in text and SECRET not in text
    assert engine._data_folder().restoring_thread is None


def test_a_snapshot_without_vault_rows_is_judged_by_the_sidecar_fingerprint(engine):
    backup = engine.create_backup(label="empty-vault-under-key-a")
    _switch_live_key(engine)
    with pytest.raises(BackupUnderOtherKey):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))


def test_an_old_sidecar_without_fingerprint_falls_back_to_the_decrypt_test(engine):
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="old-sidecar")
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    meta.pop("vault_key_fingerprint")
    sidecar.write_text(json.dumps(meta))
    # Same key: goes through.
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert engine.credentials.get("telegram_bot_token") == SECRET
    # Another key: the rows decide (after a restart, as a new process would be).
    from kompany.core.restart_needed import _reset_for_tests

    _reset_for_tests()
    _switch_live_key(engine)
    with pytest.raises(BackupUnderOtherKey):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))


def test_an_old_sidecar_and_an_empty_vault_have_nothing_to_lose(engine):
    backup = engine.create_backup(label="old-and-empty")
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    meta.pop("vault_key_fingerprint")
    sidecar.write_text(json.dumps(meta))
    _switch_live_key(engine)
    engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))


def test_a_backup_under_the_live_key_restores(engine):
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="same-key")
    engine.set_credential("telegram_bot_token", "example-later", actor=Actor(CLI))
    result = engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert result["restart_required"] is True
    assert engine.credentials.get("telegram_bot_token") == SECRET


def test_the_command_line_says_it_in_plain_words(engine, monkeypatch):
    import subprocess
    import sys

    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="under-key-a")
    _switch_live_key(engine)
    live_key = engine.settings.vault_key
    engine.db.close()
    engine._data_folder().release()  # the command runs as its own program, Kompany stopped
    env = dict(os.environ, KOMPANY_VAULT_KEY=live_key)
    out = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", "restore", backup["id"]],
                         capture_output=True, text=True, timeout=300, env=env)
    assert out.returncode == 1
    assert "made under another vault key" in " ".join(out.stdout.split())


# --- second round: import, refusals, damaged and mixed rows ----------------------------

def _bundle_from_env_only_key(tmp_path, key):
    """A bundle of 0.1.40 made where the key came only from the environment: no key file inside."""
    from kompany.state.credentials import CredentialVaultStore
    from kompany.state.database import Database

    src = tmp_path / "source-data"
    db = Database(src)
    CredentialVaultStore(db, key).set("openai_api_key", "example-source-value")
    db.close()
    from tests.test_export_bundle_target import raw_bundle

    return raw_bundle(tmp_path / "bundle.kmp", {"kompany.db": (src / "kompany.db").read_bytes()},
                      "example-passphrase")


def test_an_import_whose_key_would_not_open_the_stored_credentials_writes_nothing(engine, tmp_path, monkeypatch):
    from kompany.state.export_bundle import BundleKeyMismatch, import_bundle

    other_key = Fernet.generate_key().decode()
    bundle = _bundle_from_env_only_key(tmp_path, other_key)
    data = Path(os.environ["KOMPANY_DATA_DIR"])
    before = sorted(p.name for p in data.iterdir())
    db_before = _dump()
    with pytest.raises(BundleKeyMismatch) as refused:
        import_bundle(bundle, "example-passphrase", data, force=True)
    assert "Nothing was changed" in str(refused.value) and "KOMPANY_VAULT_KEY" in str(refused.value)
    assert sorted(p.name for p in data.iterdir()) == before
    assert _dump() == db_before


def test_an_import_into_a_folder_with_data_keeps_the_folders_own_key(tmp_path, monkeypatch):
    from kompany.state import vault_keys
    from kompany.state.export_bundle import create_bundle, import_bundle

    monkeypatch.setattr(vault_keys, "_load_keyring", lambda: None)
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    source = tmp_path / "source"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(source))
    e = KompanyEngine()  # key file generated
    e.credentials.set("openai_api_key", "example-source-value")
    e.db.close()
    bundle = tmp_path / "with-key.kmp"
    create_bundle(source, "example-passphrase", bundle)
    target = tmp_path / "target"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(target))
    t = KompanyEngine()  # another key file
    t.credentials.set("anthropic_api_key", "example-target-value")
    t.db.close()
    own_key = (target / ".vault-master.key").read_text()
    import_bundle(bundle, "example-passphrase", target, force=True)
    # The bundle's database is converted to the folder's key; the bundle's key is kept for older backups.
    assert (target / ".vault-master.key").read_text() == own_key
    ring = kr.load_keyring(target)
    assert kr.current(ring)["key"] == own_key
    assert [e["key"] for e in ring["keys"] if e["status"] == "previous"] == [
        (source / ".vault-master.key").read_text().strip()]
    conn = sqlite3.connect(str(target / "kompany.db"))
    try:
        rows = dict(conn.execute("SELECT name, ciphertext FROM credential_vault").fetchall())
    finally:
        conn.close()
    assert Fernet(own_key.encode()).decrypt(rows["openai_api_key"].encode()) == b"example-source-value"


def test_an_import_into_an_empty_new_folder_takes_the_bundles_key(tmp_path, monkeypatch):
    from kompany.state import vault_keys
    from kompany.state.export_bundle import create_bundle, import_bundle

    monkeypatch.setattr(vault_keys, "_load_keyring", lambda: None)
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    source = tmp_path / "source"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(source))
    e = KompanyEngine()
    e.credentials.set("openai_api_key", "example-source-value")
    e.db.close()
    bundle = tmp_path / "with-key.kmp"
    create_bundle(source, "example-passphrase", bundle)
    target = tmp_path / "new-computer"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(target))
    KompanyEngine().db.close()  # the engine started once: its own key, empty vault, no backups
    import_bundle(bundle, "example-passphrase", target, force=True)
    assert (target / ".vault-master.key").read_text().strip() == (source / ".vault-master.key").read_text().strip()


def _add_rows(path, rows):
    import sqlite3

    conn = sqlite3.connect(str(path))
    conn.executemany("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES (?, ?, 'x')", rows)
    conn.commit()
    conn.close()


@pytest.mark.parametrize("bad", ["other-key", "damaged-text", "blob", "number"])  # NULL: the schema forbids it
def test_a_backup_with_some_rows_that_do_not_open_is_named_damaged_or_mixed(engine, bad):
    from kompany.state.backup import BackupVaultDamaged

    engine.set_credential("openai_api_key", "example-good")
    backup = engine.create_backup(label="mixed")
    value = {"other-key": Fernet(Fernet.generate_key()).encrypt(b"x").decode(), "damaged-text": "gAAAA-damaged",
             "blob": b"\x00\x01binary", "number": 42}[bad]
    import sqlite3

    conn = sqlite3.connect(backup["path"])
    conn.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('smtp_password', ?, 'x')",
                 (value,))
    conn.commit()
    conn.close()
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    from kompany.state.backup import _sha256

    meta["sha256"] = _sha256(Path(backup["path"]))
    sidecar.write_text(json.dumps(meta))
    with pytest.raises(BackupVaultDamaged) as refused:
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    text = str(refused.value)
    assert "damaged or mixed" in text and "smtp_password" in text and "not simply made under another key" in text
    assert "example-good" not in text


def test_an_empty_vault_with_another_fingerprint_has_its_own_text(engine):
    backup = engine.create_backup(label="empty-under-key-a")
    _switch_live_key(engine)
    with pytest.raises(BackupUnderOtherKey) as refused:
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert "has no stored credentials, but it records the fingerprint of another vault key" in str(refused.value)


def test_a_refused_restore_leaves_leftovers_of_an_earlier_restore_alone(engine):
    engine.set_credential("openai_api_key", SECRET)
    backup = engine.create_backup(label="under-key-a")
    _switch_live_key(engine)
    work = Path(os.environ["KOMPANY_DATA_DIR"]) / ".kompany-restore"
    work.mkdir(mode=0o700, exist_ok=True)
    leftover = work / "kompany.db.restore-earlier-leftover"
    leftover.write_bytes(b"left over by a cut-off restore")
    with pytest.raises(BackupUnderOtherKey):
        engine._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    assert leftover.exists()
