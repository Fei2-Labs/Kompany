"""Retiring a key with the real search for backups (CISO 7.3 supplement, points 3, 4 and 7).

``core/vault_retire`` and ``state/backup_rekey`` together, no stand-in. The compromised flow's own
step is not on this branch; the shared check it calls (``check_backups``, ``confirm_unneeded``) is
used here with a ``retiring`` key. Invented keys only.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core import vault_retire
from kompany.core.vault_admin import VaultCommandRefused
from kompany.state import backup_rekey as br
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint
from tests.test_backup_rekey import _backup, _make_db
from tests.test_vault_retire import Answers, _audit_rows, _mark_retiring, _status, data  # noqa: F401


def _awkward(d, case: str) -> Path:
    if case == "mixed":                       # P7: fingerprint K1, one row under K0
        db = _backup(d.dir, "awkward", d.k1)
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'stripe'",
                     (Fernet(d.k0.encode()).encrypt(b"value").decode(),))
        conn.commit()
        conn.close()
        return db
    db = _backup(d.dir, "awkward", d.k1)      # P11: damaged
    raw = bytearray(db.read_bytes())
    raw[100:4096] = b"\xff" * (4096 - 100)
    db.write_bytes(bytes(raw))
    return db


@pytest.mark.parametrize("case", ["mixed", "damaged"])
def test_an_ordinary_retirement_waits_for_a_person_and_audits_the_answer(data, case):  # noqa: F811
    db = _awkward(data, case)
    before = db.read_bytes()
    with pytest.raises(VaultCommandRefused):
        vault_retire.retire_key(data.dir, data.id0, [], Answers("yes", data.id0))
    assert _status(data) == "previous" and db.read_bytes() == before
    vault_retire.retire_key(data.dir, data.id0, [], Answers(f"{db} is not needed", data.id0))
    assert _status(data) == "retired" and db.read_bytes() == before
    assert str(db) in json.dumps(_audit_rows(data))


@pytest.mark.parametrize("case", ["mixed", "damaged"])
def test_the_compromised_check_waits_for_a_person(data, case):  # noqa: F811
    db = _awkward(data, case)
    _mark_retiring(data)
    check = vault_retire.check_backups(data.dir, [], data.k0)
    assert check.to_confirm == [str(db)]
    with pytest.raises(VaultCommandRefused):
        vault_retire.confirm_unneeded(check.to_confirm, Answers("yes"))
    assert vault_retire.confirm_unneeded(check.to_confirm, Answers(f"{db} is not needed")) == [str(db)]


def test_a_work_file_of_a_killed_conversion_refuses_until_it_is_removed(data):  # noqa: F811
    db = _backup(data.dir, "a", data.k1)
    left = db.with_name(f"a.db{br.WORK_MARK}work-99-dead")
    _make_db(left, data.k0)
    with pytest.raises(VaultCommandRefused) as err:
        vault_retire.retire_key(data.dir, data.id0, [], Answers(data.id0))
    assert left.name in str(err.value) and _status(data) == "previous"
    assert br.resume_reencrypt(db, {}) == "again"
    vault_retire.retire_key(data.dir, data.id0, [], Answers(data.id0))
    assert _status(data) == "retired"


def test_another_data_folder_refuses_the_ordinary_retirement(data, tmp_path):  # noqa: F811
    other = _make_db(tmp_path / "workspaces" / "b" / "kompany.db", data.k0)
    (other.parent / ".vault-master.key").write_text(data.k0)
    before = other.read_bytes()
    with pytest.raises(VaultCommandRefused) as err:
        vault_retire.retire_key(data.dir, data.id0, [tmp_path / "workspaces"], Answers(data.id0))
    assert "other data folder" in str(err.value) and str(other.parent) in str(err.value)
    assert _status(data) == "previous" and other.read_bytes() == before


def test_a_killed_login_scan_s_copy_is_gone_before_a_key_is_retired(data):  # noqa: F811
    left = _make_db(data.dir / ".login-scan" / "kompany-login-scan-dead" / "kompany.db", data.k0)
    (left.parent / "lock").write_bytes(b"")
    vault_retire.retire_key(data.dir, data.id0, [], Answers(data.id0))
    assert _status(data) == "retired" and not left.parent.exists()
    ring = kr.load_keyring(data.dir)
    assert "key" not in kr.find(ring, key_fingerprint(data.k0))

def test_b3_7_symlinked_scan_target_is_untouched_and_retirement_stops(data, tmp_path):  # noqa: F811
    import os
    import time

    target = tmp_path / "elsewhere"
    target.mkdir()
    old_dir = target / "old-folder"
    old_dir.mkdir()
    (old_dir / "keep.txt").write_bytes(b"keep")
    old_file = target / "old.txt"
    old_file.write_bytes(b"keep file")
    old = time.time() - 7200
    os.utime(old_dir, (old, old))
    os.utime(old_file, (old, old))
    before = {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    (data.dir / ".login-scan").symlink_to(target, target_is_directory=True)
    ask = Answers(data.id0)
    with pytest.raises(VaultCommandRefused) as refused:
        vault_retire.retire_key(data.dir, data.id0, [], ask)
    assert str(data.dir / ".login-scan") in str(refused.value)
    assert ask.prompts and "symbolic link" in ask.prompts[0]
    assert "mount" in ask.prompts[0].lower() and "permissions" in ask.prompts[0].lower()
    assert old_dir.exists() and old_file.exists()
    assert {p: p.read_bytes() for p in target.rglob("*") if p.is_file()} == before
    assert _status(data) == "previous"


def test_b3_8_confirmation_carries_why_for_a_missing_folder(data, tmp_path):  # noqa: F811
    missing = tmp_path / "unmounted" / "copies"
    check = vault_retire.check_backups(data.dir, [missing], data.k0)
    assert str(missing) in check.to_confirm
    prompts = []

    def ask(question):
        prompts.append(question)
        return f"{missing} is not needed"

    vault_retire.confirm_unneeded(check.to_confirm, ask, check.reasons)
    assert "not there" in prompts[-1] and "mount" in prompts[-1].lower()
    assert "permissions" in prompts[-1].lower()

