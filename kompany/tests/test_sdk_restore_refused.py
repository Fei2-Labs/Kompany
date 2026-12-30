"""From 0.1.41 the Python SDK does not restore a backup (design v10, CISO 6.6 addition six, point 2).

The SDK runs the engine inside someone else's program, so the checks a restore
depends on cannot be guaranteed there. The call raises at once and touches no
file: no copy, no restore mark, no lock.
"""

from __future__ import annotations

import fcntl
import hashlib
import os

import pytest
from cryptography.fernet import Fernet

DB_FILES = ("kompany.db", "kompany.db-wal", "kompany.db-shm")


@pytest.fixture
def sdk_with_backup(tmp_path, monkeypatch):
    from kompany.interfaces.sdk import Kompany

    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    sdk = Kompany()
    sdk._engine.initialize_company("Example Co", 50.0)
    backup = sdk.create_backup(label="example")
    sdk._engine.db.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES ('example_after', 'x', datetime('now'))"
    )
    sdk._engine.db.commit()
    yield sdk, backup, sdk._engine.settings.data_dir
    sdk._engine.db.close()


def _hashes(data_dir):
    return {
        name: hashlib.sha256((data_dir / name).read_bytes()).hexdigest() if (data_dir / name).exists() else None
        for name in DB_FILES
    }


def _listing(data_dir):
    return sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*"))


def test_the_sdk_restore_error_names_the_command_and_says_to_stop_every_program(sdk_with_backup):
    from kompany.core.restore_cli import RestoreRefused

    sdk, backup, _data_dir = sdk_with_backup
    with pytest.raises(RestoreRefused) as refused:
        sdk.restore_backup(backup["id"])
    text = str(refused.value)
    assert "kompany restore <backup id>" in text
    assert "stop all Kompany programs first" in text


def test_the_sdk_restore_leaves_the_database_files_byte_for_byte(sdk_with_backup):
    from kompany.core.restore_cli import RestoreRefused

    sdk, backup, data_dir = sdk_with_backup
    before, files_before = _hashes(data_dir), _listing(data_dir)
    assert before["kompany.db"] is not None
    with pytest.raises(RestoreRefused):
        sdk.restore_backup(backup["id"])
    assert _hashes(data_dir) == before
    assert _listing(data_dir) == files_before  # no raw copy, no safety backup, no restore copy


def test_the_sdk_restore_writes_no_mark_and_takes_no_lock(sdk_with_backup, monkeypatch):
    from kompany.core import data_folder
    from kompany.core.restore_cli import RestoreRefused
    from kompany.state import exclusive_check

    sdk, backup, data_dir = sdk_with_backup
    calls = []
    real_exclusive = data_folder.DataFolder.exclusive

    def exclusive(self):
        calls.append("folder lock")
        return real_exclusive(self)

    def hold_exclusive(*args, **kwargs):
        calls.append("database lock")
        raise AssertionError("the SDK must not lock the database")

    monkeypatch.setattr(data_folder.DataFolder, "exclusive", exclusive)
    monkeypatch.setattr(exclusive_check, "hold_exclusive", hold_exclusive)
    with pytest.raises(RestoreRefused):
        sdk.restore_backup(backup["id"])
    assert calls == []
    assert not (data_dir / ".kompany-restore-pending.json").exists()
    assert not (data_dir / ".kompany-restore").exists()
    # Another program can still take its shared folder lock at once.
    fd = os.open(data_dir / ".kompany.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
