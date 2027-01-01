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
    conn = sqlite3.connect(br._readonly_uri(path), uri=True)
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
    assert found[unknown].opened_by is None and found[unknown].fingerprint is None
    assert found[unknown].recorded is not None and found[unknown].problem == "no-known-key"
    assert found[old].recorded is None and found[old].recorded_in is None      # "no fingerprint"
    assert found[old].state == "no-fingerprint" and found[by_sidecar].state == "ok"
    assert found[unknown].state == "no-known-key" and found[empty].state == "ok"
    assert found[by_sidecar].recorded_in == "sidecar" and found[in_db].recorded_in == "database"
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

    paths = {b.path for b in br.find_backups(data)}

    assert data / "kompany.db" not in paths
    assert work not in paths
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
    assert found[db].opened_by is None and found[db].problem == "damaged" and found[db].needs_person


def test_find_backups_refuses_without_a_readable_ring(folder):
    data, k0, _ = folder
    _backup(data, "a", k0)
    os.chmod(kr.keyring_path(data), 0o644)
    with pytest.raises(kr.KeyringError):
        br.find_backups(data)


def _set_fingerprint(db: Path, key: str) -> None:
    conn = sqlite3.connect(str(db))
    kr.write_db_fingerprint(conn, key)
    conn.commit()
    conn.close()


@pytest.mark.parametrize("where", ["database", "sidecar"])
def test_a_recorded_fingerprint_is_only_a_hint_the_rows_decide(folder, where):
    """B3-1: fingerprint of key A, rows under key B: the backup belongs to B, never to A."""
    data, k0, k1 = folder
    if where == "database":
        db = _backup(data, "a", k0, sidecar_fp=False)     # rows and fingerprint under K0 ...
        _set_fingerprint(db, k1)                           # ... the database now claims K1
    else:
        db = _backup(data, "a", k0, fingerprint=False, sidecar_fp=False)
        meta = json.loads((data / "backups" / "a.json").read_text())
        meta["vault_key_fingerprint"] = key_fingerprint(k1)
        (data / "backups" / "a.json").write_text(json.dumps(meta))
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.opened_by == kr.key_id(key_fingerprint(k0))
    assert found.fingerprint == key_fingerprint(k0)
    assert found.recorded == key_fingerprint(k1) and found.recorded_in == where


def test_a_false_fingerprint_with_rows_under_an_unknown_key_is_listed_for_a_person(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", _key(), sidecar_fp=False)
    _set_fingerprint(db, k1)
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.opened_by is None and found.problem == "no-known-key" and found.needs_person


def test_mixed_rows_are_listed_for_a_person(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'stripe'",
                 (Fernet(k1.encode()).encrypt(b"value-three").decode(),))
    conn.commit()
    conn.close()
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.opened_by is None and found.fingerprint is None
    assert found.problem == "mixed" and found.needs_person and found.rows == 3


def test_a_retired_key_by_fingerprint_is_listed_for_a_person(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    ring = kr.load_keyring(data)
    old = kr.find(ring, key_fingerprint(k0))
    old["status"], old["key"] = "retired", None
    kr.save_keyring(data, ring)
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.opened_by is None and found.problem == "retired-key"


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_a_log_beside_a_backup_is_reported_and_blocks_conversion(folder, suffix):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    Path(str(db) + suffix).write_bytes(b"")          # empty: no matter
    assert {b.path: b for b in br.find_backups(data)}[db].logs_beside == []
    Path(str(db) + suffix).unlink()
    if suffix == "-journal":
        Path(str(db) + suffix).write_bytes(b"\x00" * 512)   # not a hot journal (no header): SQLite ignores it
    else:
        Path(str(db) + suffix).write_bytes(b"x" * 64)
    before = _all_files(data)
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.logs_beside == [f"a.db{suffix}"] and found.needs_person
    assert found.opened_by == kr.key_id(key_fingerprint(k0))
    assert _all_files(data) == before
    with pytest.raises(br.BackupRekeyRefused):
        br.reencrypt_backup(db, k0, k1, lambda d: None)
    with pytest.raises(br.BackupRekeyRefused):
        br.converted_copy(db, k0, k1, data / ".kompany-restore")
    assert _all_files(data) == before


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


def test_cut_off_L6a_killed_before_the_note_starts_again_and_cleans_up(folder):
    """F9: a kill during the conversion leaves a full work copy under the old key and no note at all."""
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    left = db.with_name(f"a.db{br.WORK_MARK}work-99-dead")
    left.write_bytes(db.read_bytes())
    half = db.with_name(f"a.db{br.WORK_MARK}new-99-dead")
    half.write_bytes(b"half")
    found = {b.path: b for b in br.find_backups(data)}
    assert found[left].problem == "leftover" and found[left].leftover_of == db and found[left].kind == "leftover"
    assert found[left].opened_by == kr.key_id(key_fingerprint(k0))
    assert found[left].may_need(kr.key_id(key_fingerprint(k0)))
    assert br.resume_reencrypt(db, {}) == "again"
    assert not left.exists() and not half.exists()


def test_a_new_reencryption_removes_work_files_of_a_killed_one(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    left = db.with_name(f"a.db{br.WORK_MARK}work-99-dead")
    left.write_bytes(db.read_bytes())
    br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert sorted(p.name for p in db.parent.iterdir()) == ["a.db", "a.json"]
    assert not any(b.opened_by == kr.key_id(key_fingerprint(k0)) for b in br.find_backups(data))


def test_resume_without_a_note_refuses_a_backup_that_no_longer_matches_its_sidecar(folder):
    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    meta = json.loads((data / "backups" / "a.json").read_text())
    meta["sha256"] = "0" * 64
    (data / "backups" / "a.json").write_text(json.dumps(meta))
    with pytest.raises(br.BackupChanged):
        br.resume_reencrypt(db, {})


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


# -- live databases (review F8) ------------------------------------------------------------

def _workspace(folder: Path, key: str) -> Path:
    db = _make_db(folder / "kompany.db", key)
    (folder / ".vault-master.key").write_text(key)
    return db


def test_another_workspace_s_live_database_is_never_listed(folder, tmp_path):
    data, k0, _ = folder
    parent = tmp_path / "workspaces"
    other = _workspace(parent / "b", k0)
    before = _all_files(parent)
    found = {b.path: b for b in br.find_backups(data, also=[parent, data.parent])}
    assert data / "kompany.db" not in found                       # this folder's own live database
    assert found[other].kind == "other-data-folder" and found[other].state == "unknown"
    assert found[other].opened_by is None and "run the flow there" in found[other].why
    assert _all_files(parent) == before
    with pytest.raises(br.BackupRekeyRefused):
        br.reencrypt_backup(other, k0, _key(), lambda d: None)
    with pytest.raises(br.BackupRekeyRefused):
        br.delete_backup(other)
    with pytest.raises(br.BackupRekeyRefused):
        br.converted_copy(other, k0, _key(), data / ".kompany-restore")
    assert _all_files(parent) == before


def test_a_registered_workspace_is_recognised_without_its_folder_files(folder, tmp_path):
    from kompany.config.workspaces import register

    data, k0, _ = folder
    bare = tmp_path / "bare-ws"
    db = _make_db(bare / "kompany.db", k0)
    register("bare", bare)
    before = _all_files(bare)
    found = {b.path: b for b in br.find_backups(data, also=[tmp_path / "bare-ws"])}
    assert found[db].kind == "other-data-folder"
    with pytest.raises(br.BackupRekeyRefused):
        br.delete_backup(db)
    with pytest.raises(br.BackupRekeyRefused):
        br.reencrypt_backup(db, k0, _key(), lambda d: None)
    assert _all_files(bare) == before


def test_the_logs_of_another_data_folder_s_database_are_refused_too(folder, tmp_path):
    data, k0, _ = folder
    other = _workspace(tmp_path / "workspaces" / "b", k0)
    wal = Path(str(other) + "-wal")
    wal.write_bytes(b"x" * 64)
    with pytest.raises(br.BackupRekeyRefused):
        br.delete_backup(wal)
    assert wal.exists() and other.exists()


def test_stale_inspection_copies_are_removed_by_the_next_search(folder):
    data, k0, _ = folder
    work = data / ".kompany-restore"
    work.mkdir(mode=0o700)
    stale = work / "inspect-999999999-abc"          # a pid that does not run
    stale.mkdir()
    (stale / "copy.db").write_bytes(b"old key rows")
    old_form = work / "inspect-xyz"
    old_form.mkdir()
    mine = work / f"inspect-{os.getpid()}-busy"
    mine.mkdir()
    br.find_backups(data)
    assert not stale.exists() and not old_form.exists() and mine.exists()


def test_a_database_that_may_be_live_is_named_for_a_person_and_never_touched(folder, tmp_path):
    data, k0, k1 = folder
    loose = _make_db(tmp_path / "loose" / "kompany.db", k0)            # named like a live one, no backups/
    shm = _make_db(tmp_path / "shm" / "copy.db", k0)
    Path(str(shm) + "-shm").write_bytes(b"")
    before = _all_files(tmp_path / "loose") | _all_files(tmp_path / "shm")
    found = {b.path: b for b in br.find_backups(data, also=[tmp_path / "loose", tmp_path / "shm"])}
    for p in (loose, shm):
        assert found[p].problem == "maybe-live" and found[p].needs_person and found[p].why
        assert found[p].may_need(kr.key_id(key_fingerprint(k0)))
        with pytest.raises(br.BackupRekeyRefused):
            br.reencrypt_backup(p, k0, k1, lambda d: None)
    assert (_all_files(tmp_path / "loose") | _all_files(tmp_path / "shm")) == before


def test_a_database_locked_by_another_process_is_named_for_a_person(folder, tmp_path):
    import subprocess
    import sys
    import time

    data, k0, k1 = folder
    db = _make_db(tmp_path / "held" / "copy.db", k0)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(db)!r}, os.O_RDWR)\n"
        "fcntl.lockf(fd, fcntl.LOCK_SH, 1, 0x40000000 + 2)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n")], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        found = {b.path: b for b in br.find_backups(data, also=[tmp_path / "held"])}
        assert found[db].problem == "maybe-live"
        with pytest.raises(br.BackupRekeyRefused):
            br.delete_backup(db)
        assert db.exists()
    finally:
        holder.kill()
        holder.wait()


# -- results for retiring a key (review F10) ------------------------------------------------

def test_mixed_and_unknown_backups_are_told_apart_for_retiring(folder):
    data, k0, k1 = folder
    id0, id1 = kr.key_id(key_fingerprint(k0)), kr.key_id(key_fingerprint(k1))
    mixed = _backup(data, "mixed", k1)                     # fingerprint K1, one row under K0 (CISO 6.3 point 7)
    conn = sqlite3.connect(str(mixed))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'stripe'",
                 (Fernet(k0.encode()).encrypt(b"value-three").decode(),))
    conn.commit()
    conn.close()
    damaged = _backup(data, "damaged", k1)
    raw = bytearray(damaged.read_bytes())
    raw[100:4096] = b"\xff" * (4096 - 100)
    damaged.write_bytes(bytes(raw))
    sound = _backup(data, "sound", k1)
    found = {b.path: b for b in br.find_backups(data)}
    assert found[mixed].opened_by is None and found[mixed].problem == "mixed" and found[mixed].state == "mixed"
    assert sorted(found[mixed].keys_in_rows) == sorted([id0, id1])
    assert found[mixed].may_need(id0) and found[mixed].may_need(id1)
    assert found[damaged].problem == "damaged" and found[damaged].state == "damaged" and found[damaged].may_need(id0)
    assert found[sound].opened_by == id1 and not found[sound].may_need(id0) and found[sound].may_need(id1)


def test_copies_of_a_killed_login_scan_are_removed_and_never_listed_as_backups(folder):
    import fcntl

    data, k0, _ = folder
    scan = data / ".login-scan"
    killed = _make_db(scan / "kompany-login-scan-dead" / "kompany.db", k0)
    (killed.parent / "lock").write_bytes(b"")
    running = _make_db(scan / "kompany-login-scan-busy" / "kompany.db", k0)
    (running.parent / "lock").write_bytes(b"")
    fd = os.open(str(running.parent / "lock"), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        found = {b.path: b for b in br.find_backups(data)}
        assert not killed.parent.exists() and running.exists()
        assert killed not in found and running not in found
        assert found[running.parent].kind == "leftover"        # still there: a key is not retired over it
    finally:
        os.close(fd)
    assert not any(".login-scan" in str(b.path) for b in br.find_backups(data))
    assert not running.parent.exists()


# -- review findings: backups path in a live folder's own path, -shm of a backup, --also redirects -----------

def test_a_live_folder_under_a_directory_called_backups_is_still_maybe_live(folder, tmp_path):
    data, k0, k1 = folder
    live = _make_db(tmp_path / "mnt" / "backups" / "company" / "kompany.db", k0)
    before = _all_files(tmp_path / "mnt")
    found = {b.path: b for b in br.find_backups(data, also=[live.parent])}
    assert found[live].problem == "maybe-live" and found[live].kind == "backup"
    assert "not in a backups folder" in found[live].why
    for call in (lambda: br.reencrypt_backup(live, k0, k1, lambda d: None),
                 lambda: br.delete_backup(live),
                 lambda: br.converted_copy(live, k0, k1, data / ".kompany-restore")):
        with pytest.raises(br.BackupRekeyRefused):
            call()
    assert _all_files(tmp_path / "mnt") == before


def test_a_backup_under_a_data_folder_whose_own_path_says_backups_is_a_backup(folder, tmp_path):
    data, k0, k1 = folder
    root = tmp_path / "mnt" / "backups" / "company"
    root.mkdir(parents=True, mode=0o700)
    kr.save_keyring(root, kr.load_keyring(data))
    db = _backup(root, "a", k0)
    found = {b.path: b for b in br.find_backups(root)}
    assert found[db].opened_by == kr.key_id(key_fingerprint(k0)) and found[db].problem is None
    br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert _values(db, k1) == SECRETS


def test_a_shm_beside_a_backup_is_its_own_log_and_delete_removes_it_with_wal(folder):
    data, k0, _ = folder
    db = _backup(data, "a", k0)
    Path(str(db) + "-wal").write_bytes(b"x" * 64)
    Path(str(db) + "-shm").write_bytes(b"y" * 64)
    found = {b.path: b for b in br.find_backups(data)}[db]
    assert found.problem is None and found.opened_by == kr.key_id(key_fingerprint(k0))
    br.delete_backup(db)
    assert sorted(p.name for p in (data / "backups").iterdir()) == []


def test_a_leftover_with_shm_is_classified_as_leftover_and_its_key_is_tried(folder):
    data, k0, _ = folder
    db = _backup(data, "a", k0)
    leftover = db.with_name("a.db.rekey-work-42-abcd")
    leftover.write_bytes(db.read_bytes())
    Path(str(leftover) + "-shm").write_bytes(b"z" * 64)
    Path(str(leftover) + "-wal").write_bytes(b"w" * 64)
    found = {b.path: b for b in br.find_backups(data)}
    item = found[leftover]
    assert item.kind == "leftover" and item.problem == "leftover"
    assert item.opened_by == kr.key_id(key_fingerprint(k0)) and item.state != "unknown"
    assert item.leftover_of == db


def test_a_registered_workspace_is_followed_through_its_own_config_even_with_the_env_override(folder, tmp_path,
                                                                                                 monkeypatch):
    from kompany.config.workspaces import register

    data, k0, _ = folder
    registered = tmp_path / "registered"
    registered.mkdir()
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    db = _make_db(redirected / "kompany.db", k0)
    (registered / "config.yaml").write_text(f"data_dir: {redirected}\n")
    register("b", registered)
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(data))
    found = {b.path: b for b in br.find_backups(data, also=[redirected])}
    assert found[db].kind == "other-data-folder"


# -- review recheck on 65368a8: --also roots, damaged/short/missing, .rekey-* short, login-scan, URI escaping ------

def _sidecar_for(db: Path) -> None:
    meta = {"id": db.stem, "path": str(db), "sha256": _sha(db), "size_bytes": db.stat().st_size}
    db.with_suffix(".json").write_text(json.dumps(meta))


def test_an_also_root_holding_a_live_folder_under_backups_is_not_opened(folder, tmp_path):
    data, k0, k1 = folder
    parent = tmp_path / "parent"
    live = _make_db(parent / "backups" / "company" / "kompany.db", k0)
    before = _all_files(parent)
    found = {b.path: b for b in br.find_backups(data, also=[parent])}
    item = found[live]
    assert item.problem == "maybe-live" and item.opened_by is None
    assert item.kind == "backup" and item.state == "unknown" and item.needs_person
    for call in (lambda: br.reencrypt_backup(live, k0, k1, lambda d: None),
                 lambda: br.delete_backup(live),
                 lambda: br.converted_copy(live, k0, k1, data / ".kompany-restore")):
        with pytest.raises(br.BackupRekeyRefused):
            call()
    assert _all_files(parent) == before


def test_a_backup_in_an_also_root_with_wal_and_shm_is_a_backup_and_deleted_with_its_logs(folder, tmp_path):
    data, k0, _ = folder
    usb = tmp_path / "usb"
    usb.mkdir()
    db = _make_db(usb / "old.db", k0)
    Path(str(db) + "-wal").write_bytes(b"x" * 64)
    Path(str(db) + "-shm").write_bytes(b"y" * 64)
    found = {b.path: b for b in br.find_backups(data, also=[usb])}
    item = found[db]
    assert item.problem is None and item.opened_by == kr.key_id(key_fingerprint(k0))
    assert item.logs_beside == ["old.db-wal"]
    br.delete_backup(db)
    assert sorted(p.name for p in usb.iterdir()) == []


def test_damaged_short_and_missing_backups_are_listed_for_a_person(folder, tmp_path):
    from kompany.core import vault_retire

    data, k0, _ = folder
    ext = tmp_path / "ext"
    ext.mkdir()
    bad = ext / "a.db"
    bad.write_bytes(b"\x00" * 16 + b"x" * 200)
    _sidecar_for(bad)
    short = ext / "short.db"
    short.write_bytes(b"short")
    _sidecar_for(short)
    missing = tmp_path / "not-mounted"
    found = {b.path: b for b in br.find_backups(data, also=[ext, missing])}
    assert found[bad].problem == "damaged" and found[bad].state == "damaged" and found[bad].needs_person
    assert found[short].problem == "damaged" and found[short].state == "damaged"
    assert found[missing].problem == "unseen" and found[missing].state == "unknown" and found[missing].needs_person
    check = vault_retire.check_backups(data, [ext, missing], k0)
    assert str(bad) in check.to_confirm and str(short) in check.to_confirm and str(missing) in check.to_confirm


def test_an_unreadable_backup_file_is_listed_as_unseen(folder, tmp_path):
    data, k0, _ = folder
    ext = tmp_path / "ext"
    ext.mkdir()
    db = _make_db(ext / "u.db", k0)
    db.chmod(0)
    try:
        found = {b.path: b for b in br.find_backups(data, also=[ext])}
        assert found[db].problem == "unseen" and found[db].state == "unknown"
    finally:
        db.chmod(0o600)


def test_a_half_written_rekey_new_file_under_100_bytes_is_listed(folder):
    data, _k0, _ = folder
    (data / "backups").mkdir(exist_ok=True)
    left = data / "backups" / "a.db.rekey-new-9-dead"
    left.write_bytes(b"half")
    found = {b.path: b for b in br.find_backups(data)}
    assert found[left].kind == "leftover" and found[left].problem == "leftover"


def test_scan_copies_under_another_root_and_direct_files_are_listed_not_deleted(folder, tmp_path):
    import time

    data, _k0, _ = folder
    other = tmp_path / "other"
    scan = other / ".login-scan"
    scan.mkdir(parents=True)
    dead = scan / "kompany-login-scan-dead"
    dead.mkdir()
    (dead / "kompany.db").write_bytes(b"old copy")
    old = time.time() - 7200
    os.utime(dead, (old, old))
    old_file = scan / "old-direct.db"
    old_file.write_bytes(b"old direct")
    os.utime(old_file, (old, old))
    fresh_file = scan / "fresh-direct.db"
    fresh_file.write_bytes(b"fresh")
    found = {b.path: b for b in br.find_backups(data, also=[other])}
    assert dead.exists() and old_file.exists()
    for p in (dead, old_file, fresh_file):
        assert found[p].kind == "leftover"


@pytest.mark.parametrize("bad_name", ["q?.db", "p#1.db", "p%23.db"])
def test_backup_paths_with_hash_question_and_percent_open_and_convert(folder, tmp_path, bad_name):
    data, k0, k1 = folder
    ext = tmp_path / "backup #2"
    db = _make_db(ext / bad_name, k0)
    _sidecar_for(db)
    found = {b.path: b for b in br.find_backups(data, also=[ext])}
    assert found[db].opened_by == kr.key_id(key_fingerprint(k0))
    br.reencrypt_backup(db, k0, k1, lambda d: None)
    assert _values(db, k1) == SECRETS
    assert br._file_fingerprint(db) == key_fingerprint(k1)


def test_a_backups_symlink_directory_is_listed_as_unseen(folder, tmp_path):
    from kompany.core import vault_retire

    _data, k0, _ = folder
    other = tmp_path / "data2"
    other.mkdir(mode=0o700)
    target = tmp_path / "other-disk"
    target.mkdir()
    _make_db(target / "bk.db", k0)
    (other / "backups").symlink_to(target, target_is_directory=True)
    found = br.find_backups(other)
    items = [b for b in found if b.path == other / "backups"]
    assert items and items[0].problem == "unseen" and items[0].state == "unknown"
    assert not any(b.path == target / "bk.db" for b in found)
    check = vault_retire.check_backups(other, [], k0)
    assert str(other / "backups") in check.to_confirm


def test_a_missing_also_folder_appears_once_in_check_backups(folder, tmp_path):
    from kompany.core import vault_retire

    data, k0, _ = folder
    missing = tmp_path / "unmounted" / "copies"
    found = {b.path: b for b in br.find_backups(data, also=[missing])}
    assert found[missing].problem == "unseen"
    check = vault_retire.check_backups(data, [missing], k0)
    hits = [x for x in check.to_confirm + check.other_folders + check.hard if str(missing) in x]
    assert len(hits) == 1


def test_nested_login_scan_and_restore_under_an_also_root_are_listed_not_deleted(folder, tmp_path):
    import time

    from kompany.core import vault_retire

    data, k0, _ = folder
    parent = tmp_path / "parent"
    scan = parent / "ws-b" / ".login-scan"
    scan.mkdir(parents=True)
    dead = scan / "kompany-login-scan-dead"
    dead.mkdir()
    (dead / "kompany.db").write_bytes(b"old copy")
    old = time.time() - 7200
    os.utime(dead, (old, old))
    restore = parent / "ws-c" / ".kompany-restore"
    restore.mkdir(parents=True)
    stale = restore / "inspect-999999999-abc"
    stale.mkdir()
    (stale / "copy.db").write_bytes(b"old")
    os.utime(stale, (old, old))
    live = restore / f"inspect-{os.getpid()}-busy"
    live.mkdir()
    found = {b.path: b for b in br.find_backups(data, also=[parent])}
    assert dead.exists() and stale.exists() and live.exists()
    for p in (dead, stale, live):
        assert found[p].kind == "leftover"
    check = vault_retire.check_backups(data, [parent], k0)
    for p in (dead, stale, live):
        assert str(p) in " ".join(check.hard)


# -- symlink edges (review: broken backups/, symlinked scan/restore folders, non-backup links) -----------------

def test_a_broken_backups_symlink_is_listed_as_unseen(folder, tmp_path):
    from kompany.core import vault_retire

    _data, k0, _ = folder
    data2 = tmp_path / "data2"
    data2.mkdir(mode=0o700)
    (data2 / "backups").symlink_to(tmp_path / "not-mounted", target_is_directory=True)
    found = br.find_backups(data2)
    items = [b for b in found if b.path == data2 / "backups"]
    assert items and items[0].problem == "unseen" and items[0].state == "unknown"
    check = vault_retire.check_backups(data2, [], k0)
    assert str(data2 / "backups") in check.to_confirm


def test_a_symlinked_login_scan_and_restore_are_listed_as_unseen_and_targets_untouched(folder, tmp_path):
    import time

    _data, k0, _ = folder
    data2 = tmp_path / "data2"
    data2.mkdir(mode=0o700)
    scan_target = tmp_path / "scan-target"
    dead = scan_target / "kompany-login-scan-dead"
    dead.mkdir(parents=True)
    (dead / "kompany.db").write_bytes(b"old copy")
    old = time.time() - 7200
    os.utime(dead, (old, old))
    fresh = scan_target / "kompany-login-scan-fresh"
    fresh.mkdir()
    (fresh / "kompany.db").write_bytes(b"fresh copy")
    old_file = scan_target / "old-file.txt"
    old_file.write_bytes(b"keep me")
    os.utime(old_file, (old, old))
    (data2 / ".login-scan").symlink_to(scan_target, target_is_directory=True)
    restore_target = tmp_path / "restore-target"
    stale = restore_target / "inspect-999999999-abc"
    stale.mkdir(parents=True)
    (stale / "copy.db").write_bytes(b"old")
    os.utime(stale, (old, old))
    (data2 / ".kompany-restore").symlink_to(restore_target, target_is_directory=True)
    before = {p: p.read_bytes() for p in list(scan_target.rglob("*")) + list(restore_target.rglob("*"))
              if p.is_file()}
    found = {b.path: b for b in br.find_backups(data2)}
    for link in (data2 / ".login-scan", data2 / ".kompany-restore"):
        assert found[link].problem == "unseen" and found[link].state == "unknown"
    assert {p: p.read_bytes() for p in list(scan_target.rglob("*")) + list(restore_target.rglob("*"))
            if p.is_file()} == before
    assert dead.exists() and fresh.exists() and old_file.exists() and stale.exists()


def test_a_non_backup_symlinked_directory_is_not_listed_as_unseen(folder, tmp_path):
    _data, k0, _ = folder
    data2 = tmp_path / "data2"
    data2.mkdir(mode=0o700)
    target = tmp_path / "extras-target"
    target.mkdir()
    (target / "note.txt").write_text("not a backup")
    (data2 / "extras").symlink_to(target, target_is_directory=True)
    found = br.find_backups(data2)
    assert [b for b in found if b.path == data2 / "extras"] == []


# -- real SIGKILL at the four conversion moments (CISO 7.3) ---------------------------------

@pytest.mark.parametrize("stage", ["after-work", "after-clean", "after-note", "after-replace"])
def test_real_sigkill_at_the_four_conversion_moments(folder, tmp_path, stage):
    import signal

    data, k0, k1 = folder
    db = _backup(data, "a", k0)
    old_sha = _sha(db)
    noted_path = tmp_path / "noted.json"
    pid = os.fork()
    if pid == 0:
        try:
            def write_note(d):
                noted_path.write_text(json.dumps(d))

            if stage == "after-work":
                real = br._copy_private

                def copy(src, dst):
                    real(src, dst)
                    os.kill(os.getpid(), signal.SIGKILL)

                br._copy_private = copy
            elif stage == "after-clean":
                real = br._convert

                def convert(*a, **kw):
                    real(*a, **kw)
                    os.kill(os.getpid(), signal.SIGKILL)

                br._convert = convert
            elif stage == "after-note":
                br._replace_synced = lambda *a, **kw: os.kill(os.getpid(), signal.SIGKILL)
            else:
                br._write_sidecar = lambda *a, **kw: os.kill(os.getpid(), signal.SIGKILL)
            br.reencrypt_backup(db, k0, k1, write_note)
        except BaseException:
            os._exit(97)
        os._exit(98)
    _pid, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    side = db.with_suffix(".json")
    leftovers = [p for p in db.parent.iterdir() if br.WORK_MARK in p.name]
    found = {b.path: b for b in br.find_backups(data)}
    for p in leftovers:
        assert found[p].kind == "leftover"
    if stage == "after-replace":
        assert _values(db, k1) == SECRETS and _sha(db) != old_sha
        assert json.loads(side.read_text())["sha256"] == old_sha and not leftovers
        noted = json.loads(noted_path.read_text())
        assert br.resume_reencrypt(db, noted) == "checksum-only"
        assert json.loads(side.read_text())["sha256"] == _sha(db)
        assert br.resume_reencrypt(db, noted) == "done"
    else:
        assert _values(db, k0) == SECRETS and _sha(db) == old_sha
        assert json.loads(side.read_text())["sha256"] == old_sha
        if stage in ("after-work", "after-clean"):
            assert leftovers
        noted = json.loads(noted_path.read_text()) if noted_path.exists() else {}
        assert br.resume_reencrypt(db, noted) == "again"
        assert not any(p.exists() for p in leftovers)
        br.reencrypt_backup(db, k0, k1, lambda d: None)
        assert _values(db, k1) == SECRETS and json.loads(side.read_text())["sha256"] == _sha(db)
    assert sorted(p.name for p in db.parent.iterdir()) == ["a.db", "a.json"]


# -- B3-7: foreign names in .login-scan, --also leftovers, symlinks not entered -------------------------------

def test_b3_7_login_scan_keeps_foreign_names_and_lists_them(folder):
    import time

    data, _k0, _ = folder
    scan = data / ".login-scan"
    scan.mkdir()
    foreign_dir = scan / "some-old-folder"
    foreign_dir.mkdir()
    (foreign_dir / "keep.txt").write_bytes(b"keep")
    foreign_file = scan / "old-note.txt"
    foreign_file.write_bytes(b"keep too")
    old = time.time() - 7200
    os.utime(foreign_dir, (old, old))
    os.utime(foreign_file, (old, old))
    found = {b.path: b for b in br.find_backups(data)}
    assert foreign_dir.exists() and (foreign_dir / "keep.txt").read_bytes() == b"keep"
    assert foreign_file.exists() and foreign_file.read_bytes() == b"keep too"
    assert found[foreign_dir].kind == "leftover" and found[foreign_file].kind == "leftover"


def test_b3_7_also_leftovers_are_listed_not_deleted(folder, tmp_path):
    import time

    data, _k0, _ = folder
    other = tmp_path / "copies"
    scan = other / ".login-scan"
    scan.mkdir(parents=True)
    dead = scan / "kompany-login-scan-dead"
    dead.mkdir()
    (dead / "kompany.db").write_bytes(b"keep")
    old_file = scan / "kompany-login-scan-old-file"
    old_file.write_bytes(b"keep file")
    restore = other / ".kompany-restore"
    restore.mkdir()
    inspect = restore / "inspect-999999999-abc"
    inspect.mkdir()
    (inspect / "copy.db").write_bytes(b"keep inspect")
    old = time.time() - 7200
    for p in (dead, old_file, inspect):
        os.utime(p, (old, old))
    before = {p: p.read_bytes() for p in other.rglob("*") if p.is_file()}
    found = {b.path: b for b in br.find_backups(data, also=[other])}
    assert dead.exists() and old_file.exists() and inspect.exists()
    assert {p: p.read_bytes() for p in other.rglob("*") if p.is_file()} == before
    for p in (dead, old_file, inspect):
        assert found[p].kind == "leftover"


def test_b3_10_symlinked_restore_folder_is_not_used_for_a_backup_with_logs(folder, tmp_path):
    data, k0, _ = folder
    data2 = tmp_path / "data2"
    data2.mkdir(mode=0o700)
    kr.save_keyring(data2, kr.load_keyring(data))
    db = _backup(data2, "a", k0)
    Path(str(db) + "-wal").write_bytes(b"x" * 64)
    target = tmp_path / "restore-target"
    target.mkdir()
    (target / "sentinel.txt").write_bytes(b"keep")
    os.chmod(target, 0o755)
    (data2 / ".kompany-restore").symlink_to(target, target_is_directory=True)
    before = {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    found = {b.path: b for b in br.find_backups(data2)}
    assert found[db].problem == "unseen" and found[db].state == "unknown"
    assert oct(target.stat().st_mode & 0o777) == "0o755"
    assert {p: p.read_bytes() for p in target.rglob("*") if p.is_file()} == before


def test_s5_4_an_import_check_folder_beside_the_data_folder_is_a_leftover(folder, tmp_path):
    from kompany.core import vault_retire

    data, k0, _ = folder
    left = data.parent / ".kompany-import-check-1234"
    left.mkdir()
    (left / "kompany.db").write_bytes(b"bundle database")
    found = {b.path: b for b in br.find_backups(data)}
    assert found[left].kind == "leftover" and found[left].problem == "leftover"
    check = vault_retire.check_backups(data, [], k0)
    assert str(left) in " ".join(check.hard)
