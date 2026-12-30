"""Local backups under an older vault key (design v10, section 5 step 4, section 9, table L6a to L7c, E8).

Invented keys only; no keychain, no real data folder. Every database here is
made by hand with the two tables that matter.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.state import backup_rekey as br
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

SECRETS = {"github-token": "value-one", "smtp-password": "value-two", "stripe": "value-three"}


def _key() -> str:
    return Fernet.generate_key().decode()


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _make_db(path: Path, key: str | None, rows: dict[str, str] | None = None, *, fingerprint: bool = True,
             wal: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO notes (body) VALUES ('kept')")
    f = Fernet(key.encode()) if key else None
    for name, value in (SECRETS if rows is None else rows).items():
        conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES (?, ?)",
                     (name, f.encrypt(value.encode()).decode()))
    if key and fingerprint:
        kr.write_db_fingerprint(conn, key)
    conn.commit()
    if not wal:
        conn.close()
    else:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO notes (body) VALUES ('only in the log')")
        conn.commit()
        # leave the log behind: copy the three files while the connection is open
        return conn  # type: ignore[return-value]
    return path


def _backup(data: Path, name: str, key: str | None, *, fingerprint: bool = True, sidecar_fp: bool = True,
            rows: dict[str, str] | None = None) -> Path:
    db = _make_db(data / "backups" / f"{name}.db", key, rows, fingerprint=fingerprint)
    meta = {"id": name, "path": str(db), "sha256": _sha(db), "size_bytes": db.stat().st_size}
    if key and sidecar_fp:
        meta["vault_key_fingerprint"] = key_fingerprint(key)
    (data / "backups" / f"{name}.json").write_text(json.dumps(meta))
    return db


def _values(path: Path, key: str) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        f = Fernet(key.encode())
        return {n: f.decrypt(c.encode()).decode() for n, c in conn.execute("SELECT name, ciphertext FROM credential_vault")}
    finally:
        conn.close()


def _file_fp(path: Path) -> str | None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def _all_files(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): _sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def folder(tmp_path):
    """A data folder: K0 previous (leaked), K1 current; a live database under K1."""
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    k0, k1 = _key(), _key()
    ring = kr.new_ring(k0, "test")
    kr.current(ring)["status"] = "previous"
    ring["keys"].append(kr.entry(k1, "test", "current"))
    kr.save_keyring(data, ring)
    _make_db(data / "kompany.db", k1)
    return data, k0, k1


# -- finding -----------------------------------------------------------------------------

def test_find_backups_tells_each_backup_by_fingerprint_or_by_trying_the_keys(folder, tmp_path):
    data, k0, k1 = folder
    by_sidecar = _backup(data, "a", k0, fingerprint=False)
    in_db = _backup(data, "b", k1, sidecar_fp=False)
    old = _backup(data, "c", k0, fingerprint=False, sidecar_fp=False)   # before 0.1.41: tried with the keys
    unknown = _backup(data, "d", _key())
    unknown_old = _backup(data, "e", _key(), fingerprint=False, sidecar_fp=False)
    empty = _backup(data, "f", None, rows={})
    nested = _make_db(data / "backups" / "deep" / "x" / "copy.sqlite", k0)
    other = tmp_path / "elsewhere"
    outside = _make_db(other / "mine.db", k0, fingerprint=False)

    found = {b.path: b for b in br.find_backups(data, also=[other])}

    assert found[by_sidecar].opened_by == kr.key_id(key_fingerprint(k0))
    assert found[in_db].opened_by == kr.key_id(key_fingerprint(k1))
    assert found[old].opened_by == kr.key_id(key_fingerprint(k0))
    assert found[old].fingerprint == key_fingerprint(k0)
    assert found[unknown].opened_by is None and found[unknown].fingerprint is not None
    assert found[unknown_old].opened_by is None and found[unknown_old].fingerprint is None
    assert found[empty].opened_by == "no-vault"
    assert found[nested].opened_by == kr.key_id(key_fingerprint(k0))
    assert found[outside].opened_by == kr.key_id(key_fingerprint(k0))


def test_find_backups_skips_the_live_database_the_work_folder_and_files_without_a_vault(folder):
    data, k0, _ = folder
    work = _make_db(data / ".kompany-restore" / "copy.db", k0)
    (data / "notes.txt").write_text("SQLite format 3 is not at the start")
    plain = sqlite3.connect(str(data / "other.db"))
    plain.execute("CREATE TABLE t (x)")
    plain.execute("INSERT INTO t VALUES (1)")
    plain.commit()
    plain.close()
    leftover = _make_db(data / "backups" / f"z.db{br.WORK_MARK}work-1-abc", k0)

    paths = {b.path for b in br.find_backups(data)}

    assert data / "kompany.db" not in paths
    assert work not in paths and leftover not in paths
    assert data / "other.db" not in paths and data / "notes.txt" not in paths


def test_find_backups_changes_no_byte_also_of_a_copy_with_its_log(folder):
    data, k0, _ = folder
    _backup(data, "a", k0)
    raw = data / "backups" / "raw-20261231T000000"
    conn = _make_db(raw / "kompany.db", k0, wal=True)
    try:
        assert (raw / "kompany.db-wal").stat().st_size > 0
        before = _all_files(data)
        found = {b.path: b for b in br.find_backups(data)}
        after = _all_files(data)
    finally:
        conn.close()
    assert before == after
    assert found[raw / "kompany.db"].opened_by == kr.key_id(key_fingerprint(k0))
    assert not any((data / ".kompany-restore").iterdir())


def test_a_damaged_sqlite_file_is_listed_with_no_known_key(folder):
    data, k0, _ = folder
    db = _backup(data, "a", k0)
    raw = bytearray(db.read_bytes())
    raw[100:4096] = b"\xff" * (4096 - 100)
    db.write_bytes(bytes(raw))
    found = {b.path: b for b in br.find_backups(data)}
    assert found[db].opened_by is None


def test_find_backups_refuses_without_a_readable_ring(folder):
    data, k0, _ = folder
    _backup(data, "a", k0)
    os.chmod(kr.keyring_path(data), 0o644)
    with pytest.raises(kr.KeyringError):
        br.find_backups(data)


# -- re-encrypting -----------------------------------------------------------------------

def test_reencrypt_backup_moves_every_row_to_the_new_key_and_notes_before_replacing(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    old_sha = _sha(db)
    old_tokens = [c for (c,) in sqlite3.connect(str(db)).execute("SELECT ciphertext FROM credential_vault")]
    seen = []

    def note(d):
        assert _sha(db) == old_sha          # called before the original is replaced
        seen.append(d)

    result = br.reencrypt_backup(db, k0, k1, note)

    assert seen == [result] and result["old_sha256"] == old_sha and result["new_sha256"] == _sha(db)
    assert set(result) == {"old_sha256", "new_sha256"}
    assert _values(db, k1) == SECRETS
    assert _file_fp(db) == key_fingerprint(k1)
    meta = json.loads((data / "backups" / "a.json").read_text())
    assert meta["sha256"] == _sha(db) and meta["vault_key_fingerprint"] == key_fingerprint(k1)
    assert meta["size_bytes"] == db.stat().st_size
    raw = db.read_bytes()
    assert not any(t.encode() in raw for t in old_tokens)      # VACUUM INTO: no old ciphertext left
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    assert sorted(p.name for p in db.parent.iterdir()) == ["a.db", "a.json"]
    assert sqlite3.connect(str(db)).execute("SELECT body FROM notes").fetchall() == [("kept",)]


def test_reencrypt_backup_without_sidecar_or_fingerprint_table(folder, tmp_path):
    data, k0, k1 = folder
    other = tmp_path / "elsewhere"
    db = _make_db(other / "mine.db", k0, fingerprint=False)
    br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert _values(db, k1) == SECRETS


@pytest.mark.parametrize("damage", ["wrong-key", "one-row-damaged", "wrong-checksum", "log-next-to-it"])
def test_reencrypt_backup_refuses_and_changes_nothing(folder, damage):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    if damage == "one-row-damaged":
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE credential_vault SET ciphertext = 'broken' WHERE name = 'stripe'")
        conn.commit()
        conn.close()
        meta = json.loads((data / "backups" / "a.json").read_text())
        meta["sha256"] = _sha(db)
        (data / "backups" / "a.json").write_text(json.dumps(meta))
    if damage == "wrong-checksum":
        meta = json.loads((data / "backups" / "a.json").read_text())
        meta["sha256"] = "0" * 64
        (data / "backups" / "a.json").write_text(json.dumps(meta))
    if damage == "log-next-to-it":
        (data / "backups" / "a.db-wal").write_bytes(b"x" * 64)
    before = _all_files(data)
    noted = []
    with pytest.raises(br.BackupRekeyRefused) as err:
        br.reencrypt_backup(db, _key() if damage == "wrong-key" else k0, k1, noted.append)
    assert _all_files(data) == before and noted == []
    for k in (k0, k1):
        assert k not in str(err.value)


def test_a_failing_note_or_replace_leaves_the_original_and_no_work_file(folder, monkeypatch):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    before = _all_files(data)

    def refuse(d):
        raise OSError("disk full")

    with pytest.raises(OSError):
        br.reencrypt_backup(db, k0, k1, refuse)
    assert _all_files(data) == before

    real_replace = os.replace

    def failing_replace(a, b):
        if Path(b) == db:
            raise OSError("disk full")
        return real_replace(a, b)

    monkeypatch.setattr(br.os, "replace", failing_replace)
    with pytest.raises(OSError):
        br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert _all_files(data) == before


def test_no_key_appears_in_the_note_or_on_disk_names(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    notes = []
    br.reencrypt_backup(db, k0, k1, notes.append)
    text = json.dumps(notes) + json.dumps(_all_files(data)) + (data / "backups" / "a.json").read_text()
    assert k0 not in text and k1 not in text


# -- after a cut-off (L6a to L7c) --------------------------------------------------------

def _cut_after_note(db: Path, k0: str, k1: str, monkeypatch) -> dict:
    noted = {}

    def note(d):
        noted.update(d)
        raise KeyboardInterrupt  # the program is stopped after the note

    with pytest.raises(KeyboardInterrupt):
        br.reencrypt_backup(db, k0, k1, note)
    return noted


def test_cut_off_L6a_half_written_work_file_starts_again(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    left = db.with_name(f"a.db{br.WORK_MARK}new-99-dead")
    left.write_bytes(b"half")
    assert br.resume_reencrypt(db, {"old_sha256": _sha(db), "new_sha256": "1" * 64}) == "again"
    assert not left.exists()


def test_cut_off_L6b_noted_but_not_replaced_starts_again(folder, monkeypatch):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    noted = _cut_after_note(db, k0, k1, monkeypatch)
    assert _sha(db) == noted["old_sha256"]
    assert br.resume_reencrypt(db, noted) == "again"
    result = br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert _values(db, k1) == SECRETS and result["old_sha256"] == noted["old_sha256"]


def test_cut_off_L7a_and_L7b_replaced_then_only_the_sidecar(folder, monkeypatch):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    side = data / "backups" / "a.json"
    old_meta = side.read_text()
    noted = {}
    br.reencrypt_backup(db, k0, k1, noted.update)
    side.write_text(old_meta)                      # the sidecar was not replaced yet
    assert br.resume_reencrypt(db, noted) == "checksum-only"
    meta = json.loads(side.read_text())
    assert meta["sha256"] == noted["new_sha256"] == _sha(db)
    assert meta["vault_key_fingerprint"] == key_fingerprint(k1)
    assert br.resume_reencrypt(db, noted) == "done"
    assert br.resume_reencrypt(db, noted) == "done"


@pytest.mark.parametrize("how", ["changed", "gone"])
def test_cut_off_L7c_a_changed_or_missing_backup_stops(folder, how):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    noted = {"old_sha256": "1" * 64, "new_sha256": "2" * 64}
    if how == "gone":
        db.unlink()
    before = _all_files(data)
    with pytest.raises(br.BackupChanged):
        br.resume_reencrypt(db, noted)
    assert _all_files(data) == before


# -- deleting ----------------------------------------------------------------------------

def test_delete_backup_removes_the_file_its_sidecar_and_its_logs(folder):
    data, k0, _ = folder
    db = _backup(data, "a", k0)
    keep = _backup(data, "b", k0)
    Path(str(db) + "-wal").write_bytes(b"")
    br.delete_backup(db)
    assert sorted(p.name for p in (data / "backups").iterdir()) == ["b.db", "b.json"]
    assert keep.exists()
    br.delete_backup(db)  # twice: nothing to do


# -- a converted copy for a restore (E8, decision 6) -------------------------------------

def test_converted_copy_leaves_the_original_and_opens_with_the_current_key(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    before = _all_files(data / "backups")
    work = data / ".kompany-restore"
    out = br.converted_copy(db, k0, k1, work)
    assert _all_files(data / "backups") == before
    assert out.parent == work and stat.S_IMODE(work.stat().st_mode) == 0o700
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert _values(out, k1) == SECRETS and _file_fp(out) == key_fingerprint(k1)
    assert [p.name for p in work.iterdir()] == [out.name]
    assert os.stat(out).st_dev == os.stat(db).st_dev


@pytest.mark.parametrize("damage", ["wrong-key", "wrong-checksum"])
def test_converted_copy_refused_leaves_no_temporary_copy(folder, damage):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    if damage == "wrong-checksum":
        meta = json.loads((data / "backups" / "a.json").read_text())
        meta["sha256"] = "0" * 64
        (data / "backups" / "a.json").write_text(json.dumps(meta))
    before = _all_files(data / "backups")
    work = data / ".kompany-restore"
    with pytest.raises(br.BackupRekeyRefused) as err:
        br.converted_copy(db, _key() if damage == "wrong-key" else k0, k1, work)
    assert list(work.iterdir()) == []
    assert _all_files(data / "backups") == before
    assert k0 not in str(err.value) and k1 not in str(err.value)


def test_a_check_that_fails_after_the_conversion_leaves_no_copy(folder, monkeypatch):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    work = data / ".kompany-restore"
    monkeypatch.setattr(br, "_digests", lambda rows, key, real=br._digests: (
        real(rows, key) if key == k0 else {"other": "x"}))
    with pytest.raises(br.BackupRekeyRefused):
        br.converted_copy(db, k0, k1, work)
    assert list(work.iterdir()) == []
