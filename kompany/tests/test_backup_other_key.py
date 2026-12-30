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
        engine.restore_backup(backup["id"], actor=Actor(CLI))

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
        engine.restore_backup(backup["id"], actor=Actor(CLI))


def test_an_old_sidecar_without_fingerprint_falls_back_to_the_decrypt_test(engine):
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="old-sidecar")
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    meta.pop("vault_key_fingerprint")
    sidecar.write_text(json.dumps(meta))
    # Same key: goes through.
    engine.restore_backup(backup["id"], actor=Actor(CLI))
    assert engine.credentials.get("telegram_bot_token") == SECRET
    # Another key: the rows decide (after a restart, as a new process would be).
    from kompany.core.restart_needed import _reset_for_tests

    _reset_for_tests()
    _switch_live_key(engine)
    with pytest.raises(BackupUnderOtherKey):
        engine.restore_backup(backup["id"], actor=Actor(CLI))


def test_an_old_sidecar_and_an_empty_vault_have_nothing_to_lose(engine):
    backup = engine.create_backup(label="old-and-empty")
    sidecar = Path(backup["path"]).with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    meta.pop("vault_key_fingerprint")
    sidecar.write_text(json.dumps(meta))
    _switch_live_key(engine)
    engine.restore_backup(backup["id"], actor=Actor(CLI))


def test_a_backup_under_the_live_key_restores(engine):
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    backup = engine.create_backup(label="same-key")
    engine.set_credential("telegram_bot_token", "example-later", actor=Actor(CLI))
    result = engine.restore_backup(backup["id"], actor=Actor(CLI))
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
