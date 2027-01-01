"""Export and remote backup with a key ring (design v10 section 9, table E1 and E2). Invented keys only."""

from __future__ import annotations

import io
import json
import os
import tarfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.state import export_bundle as eb
from kompany.state import remote_backup as rb
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint
from tests.test_backup_rekey import SECRETS, _key, _make_db, folder  # noqa: F401
from tests.test_remote_backup import _mock_s3_client, _valid_cfg_dict

PASS = "test-passphrase"


def _members(bundle: Path) -> dict[str, bytes]:
    raw = bundle.read_bytes()[len(eb.MAGIC):]
    header, token = raw.split(b"\n", 1)
    import base64

    key = eb.derive_key(PASS, base64.b64decode(json.loads(header)["salt"]))
    with tarfile.open(fileobj=io.BytesIO(Fernet(key).decrypt(token)), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


def test_a_bundle_holds_only_the_key_of_its_database_and_never_the_ring(folder, tmp_path):  # noqa: F811
    data, k0, k1 = folder
    (data / ".vault-master.key").write_text(k0)          # behind the ring (the state of a cut-off rotation, R5)
    (data / "saved-copy.key").write_text(k0 + "\n")      # a copy of a ring key somebody left there
    (data / "git-crypt.key").write_bytes(b"\x00GITCRYPT\xff")
    meta = eb.create_bundle(data, PASS, tmp_path / "a.kmp")
    members = _members(tmp_path / "a.kmp")
    assert members[".vault-master.key"].decode() == k1
    assert set(members) == {"kompany.db", ".vault-master.key", "git-crypt.key"}
    assert not any(k0.encode() in content for content in members.values())
    header = eb.read_bundle_header(tmp_path / "a.kmp")
    assert header["vault_key_fingerprint"] == meta["vault_key_fingerprint"] == key_fingerprint(k1)
    assert k1 not in json.dumps(header) and k1 not in json.dumps(meta)
    assert (tmp_path / "a.kmp").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("case", ["row-under-another-key", "key-not-in-the-ring", "compromised-key", "ring-unreadable",
                                  "ring-missing"])
def test_no_bundle_when_the_key_does_not_fit_the_database(folder, tmp_path, case):  # noqa: F811
    import sqlite3

    data, k0, k1 = folder
    ring = kr.load_keyring(data)
    conn = sqlite3.connect(str(data / "kompany.db"))
    if case == "row-under-another-key":
        conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'stripe'",
                     (Fernet(k0.encode()).encrypt(b"x").decode(),))
    if case == "key-not-in-the-ring":
        kr.write_db_fingerprint(conn, _key())
    conn.commit()
    conn.close()
    if case == "compromised-key":
        kr.find(ring, key_fingerprint(k1))["status"] = "retiring"
        kr.find(ring, key_fingerprint(k0))["status"] = "current"
        kr.save_keyring(data, ring)
    if case == "ring-unreadable":
        kr.keyring_path(data).write_text("{")
    if case == "ring-missing":
        kr.keyring_path(data).unlink()
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(eb.ExportRefused) as err:
        eb.create_bundle(data, PASS, out / "a.kmp")
    assert "No bundle was made" in str(err.value) and list(out.iterdir()) == []
    assert k0 not in str(err.value) and k1 not in str(err.value)
    client = _mock_s3_client()
    with pytest.raises(rb.RemoteBackupError):
        rb.upload_bundle(rb.RemoteBackupConfig.from_dict(_valid_cfg_dict()), data, client=client)
    assert client._store == {} and not list(data.glob("_remote_backup-*"))


@pytest.mark.parametrize("how", ["disk-full", "killed"])
def test_cut_off_E1_no_bundle_under_the_real_name(folder, tmp_path, monkeypatch, how):  # noqa: F811
    data, _k0, _k1 = folder
    out = tmp_path / "out"
    out.mkdir()
    if how == "disk-full":
        monkeypatch.setattr(eb.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            eb.create_bundle(data, PASS, out / "a.kmp")
        monkeypatch.undo()
        assert list(out.iterdir()) == []
    else:
        pid = os.fork()                                   # a real stop in the middle of the write
        if pid == 0:
            eb.os.replace = lambda *a: os._exit(9)
            try:
                eb.create_bundle(data, PASS, out / "a.kmp")
            finally:
                os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
        assert [p.name for p in out.iterdir()] == [f"a.kmp.partial-{pid}"]
    eb.create_bundle(data, PASS, out / "a.kmp")
    assert [p.name for p in out.iterdir()] == ["a.kmp"]
    assert "kompany.db" in _members(out / "a.kmp")


@pytest.mark.parametrize("stored", ["nothing", "half"])
def test_cut_off_E2_an_incomplete_upload_is_no_backup(folder, stored):  # noqa: F811
    data, _k0, _k1 = folder
    client = _mock_s3_client()
    cfg = rb.RemoteBackupConfig.from_dict(_valid_cfg_dict(retain=1))
    good = rb.upload_bundle(cfg, data, client=client)
    real_put = client.put_object.side_effect

    def cut(Bucket, Key, Body, **kw):
        if stored == "half":
            real_put(Bucket=Bucket, Key=Key, Body=Body[: len(Body) // 2])

    client.put_object.side_effect = cut
    with pytest.raises(rb.RemoteBackupError, match="not complete"):
        rb.upload_bundle(cfg, data, client=client)
    assert list(client._store) == [good["key"]]           # nothing half, and the old one was not pruned
    client.put_object.side_effect = real_put
    assert rb.upload_bundle(cfg, data, client=client)["pruned"] == 1


@pytest.mark.parametrize("name", ["data #2", "data?x", "data%23"])
def test_step5_read_only_uris_escape_hash_question_and_percent(tmp_path, name):
    import sqlite3

    from kompany.state import import_state as ist

    data = tmp_path / name
    data.mkdir()
    db = data / "kompany.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES ('a', 'b')")
    conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO company_config (key, value) VALUES ('import_id', 'number-1')")
    conn.commit()
    conn.close()
    assert eb._folder_has_vault_data(data) is True
    assert ist.number_in_database(data) == "number-1"
    empty = tmp_path / (name + "-empty")
    empty.mkdir()
    conn = sqlite3.connect(str(empty / "kompany.db"))
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.commit()
    conn.close()
    assert eb._folder_has_vault_data(empty) is False


def test_s5_1_export_keeps_no_plaintext_key_in_tmp_and_snapshot_is_private(folder, tmp_path, monkeypatch):
    """A killed export leaves no key or database in the system temp folder; the snapshot stays in data/.kompany-export."""
    import signal
    import tarfile

    data, _k0, k1 = folder
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(tmpdir))
    out = tmp_path / "b.kmp"
    pid = os.fork()
    if pid == 0:
        try:
            eb.tempfile.tempdir = None
            real_addfile = tarfile.TarFile.addfile

            def addfile(self, info, fileobj=None):
                real_addfile(self, info, fileobj)
                if info.name == ".vault-master.key":
                    os.kill(os.getpid(), signal.SIGKILL)

            tarfile.TarFile.addfile = addfile
            eb.create_bundle(data, PASS, out)
        except BaseException:
            os._exit(97)
        os._exit(98)
    _pid, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    assert list(tmpdir.iterdir()) == []
    assert not out.exists()
    work = data / eb.EXPORT_WORK_DIRNAME
    assert work.exists() and oct(work.stat().st_mode & 0o777) == "0o700"
    for p in work.rglob("*"):
        if p.is_file():
            assert k1.encode() not in p.read_bytes()
    result = eb.create_bundle(data, PASS, out)
    assert out.exists() and result["vault_key_fingerprint"] == key_fingerprint(k1)
    assert not work.exists()


def test_s5_7_two_exports_at_once_give_two_valid_bundles(folder, tmp_path):
    import sqlite3

    data, _k0, k1 = folder
    outs = [tmp_path / "a.kmp", tmp_path / "b.kmp"]
    r, w = os.pipe()
    pids = []
    for out in outs:
        pid = os.fork()
        if pid == 0:
            try:
                os.close(w)
                os.read(r, 1)
                eb.create_bundle(data, PASS, out)
            except BaseException:
                os._exit(97)
            os._exit(0)
        pids.append(pid)
    os.close(r)
    os.write(w, b"xx")
    os.close(w)
    for pid in pids:
        _pid, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    for out in outs:
        members = _members(out)
        assert "kompany.db" in members and ".vault-master.key" in members
        db = tmp_path / (out.stem + ".db")
        db.write_bytes(members["kompany.db"])
        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT count(*) FROM credential_vault").fetchone()[0] > 0
            assert kr.db_fingerprint(conn) == key_fingerprint(k1)
        finally:
            conn.close()
    assert not (data / eb.EXPORT_WORK_DIRNAME).exists()


def test_s5_7_a_symlinked_export_work_folder_is_refused(folder, tmp_path):
    data, _k0, _k1 = folder
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"keep")
    os.chmod(target, 0o755)
    (data / eb.EXPORT_WORK_DIRNAME).symlink_to(target, target_is_directory=True)
    out = tmp_path / "b.kmp"
    with pytest.raises(eb.ExportRefused):
        eb.create_bundle(data, PASS, out)
    assert not out.exists()
    assert (target / "keep.txt").read_bytes() == b"keep"
    assert list(target.iterdir()) == [target / "keep.txt"]
    assert oct(target.stat().st_mode & 0o777) == "0o755"
