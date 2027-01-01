"""I3R2-1: a refused or failed import, or remote restore, leaves the target as it was.

A target that did not exist is not there afterwards, nor are the parents this
run made; a folder that existed is never removed. The checks work in a private
folder outside the target, and the downloaded remote bundle waits there too.
Invented keys only.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.state import export_bundle as eb
from kompany.state.export_bundle import BundleKeyMismatch, BundlePassphraseError, create_bundle, import_bundle

PASS = "an invented passphrase"


def _key() -> str:
    return Fernet.generate_key().decode()


def _source(tmp_path: Path, key: str) -> Path:
    src = tmp_path / "src"
    src.mkdir(parents=True)
    conn = sqlite3.connect(str(src / "kompany.db"))
    conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, "
                 "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO credential_vault (name, ciphertext) VALUES (?, ?)",
                 ("github-token", Fernet(key.encode()).encrypt(b"invented").decode()))
    conn.commit()
    conn.close()
    (src / "config.yaml").write_text("company_name: TestCo\n")
    (src / ".vault-master.key").write_text(key)
    return src


def raw_bundle(path: Path, members: dict[str, bytes], passphrase: str = PASS) -> Path:
    """A bundle written by hand, as an older version or a damaged source could have made it."""
    import base64
    import io
    import json
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    salt = os.urandom(16)
    header = {"version": 1, "iterations": eb.KDF_ITERATIONS, "salt": base64.b64encode(salt).decode(),
              "created_at": "2026-12-30T00:00:00+00:00", "files": list(members)}
    path.write_bytes(eb.MAGIC + json.dumps(header).encode() + b"\n"
                     + Fernet(eb.derive_key(passphrase, salt)).encrypt(buf.getvalue()))
    return path


def _mismatched(tmp_path: Path, path: Path, passphrase: str = PASS) -> Path:
    """The key in the bundle does not open the bundle's stored credentials."""
    src = _source(tmp_path, _key())
    return raw_bundle(path, {"kompany.db": (src / "kompany.db").read_bytes(), "config.yaml": b"company_name: X\n",
                             ".vault-master.key": _key().encode()}, passphrase)


def _listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _leftovers(prefix: str) -> list[str]:
    return [n for n in os.listdir(tempfile.gettempdir()) if n.startswith(prefix)]


@pytest.fixture
def mismatched_bundle(tmp_path):
    return _mismatched(tmp_path, tmp_path / "company.kmp")


def test_a_refused_import_does_not_create_the_target_or_its_parents(tmp_path, mismatched_bundle):
    before = _listing(tmp_path)
    target = tmp_path / "new" / "deeper" / "company"
    with pytest.raises(BundleKeyMismatch) as err:
        import_bundle(mismatched_bundle, PASS, target, force=True)
    assert "Nothing was changed" in str(err.value)
    assert not (tmp_path / "new").exists()
    assert _listing(tmp_path) == before
    assert _leftovers("kompany-import-check-") == []


def test_a_refused_import_leaves_an_existing_folder_and_its_content(tmp_path, mismatched_bundle):
    target = tmp_path / "existing"
    target.mkdir()
    (target / "notes.txt").write_text("kept")
    before = _listing(tmp_path)
    with pytest.raises(BundleKeyMismatch):
        import_bundle(mismatched_bundle, PASS, target, force=True)
    assert _listing(tmp_path) == before
    assert (target / "notes.txt").read_text() == "kept"


def test_a_wrong_passphrase_does_not_create_the_target(tmp_path):
    bundle = tmp_path / "company.kmp"
    create_bundle(_source(tmp_path, _key()), PASS, bundle)
    with pytest.raises(BundlePassphraseError):
        import_bundle(bundle, "wrong", tmp_path / "new" / "company")
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("stop", [OSError, KeyboardInterrupt])
def test_an_import_stopped_in_the_middle_removes_what_this_run_made(tmp_path, monkeypatch, stop):
    key = _key()
    bundle = tmp_path / "company.kmp"
    create_bundle(_source(tmp_path, key), PASS, bundle)
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    before = _listing(tmp_path)
    real_open = os.open

    def failing_open(path, *a, **kw):
        if Path(str(path)).name.startswith("config.yaml") and "new" in str(path):
            raise stop("stopped")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(eb.os, "open", failing_open)
    with pytest.raises(stop):
        import_bundle(bundle, PASS, tmp_path / "new" / "company")
    monkeypatch.setattr(eb.os, "open", real_open)
    assert not (tmp_path / "new").exists()
    assert _listing(tmp_path) == before


def test_an_import_stopped_in_an_existing_folder_never_removes_it(tmp_path, monkeypatch):
    key = _key()
    bundle = tmp_path / "company.kmp"
    create_bundle(_source(tmp_path, key), PASS, bundle)
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    target = tmp_path / "existing"
    target.mkdir()
    (target / "notes.txt").write_text("kept")
    real_open = os.open

    def failing_open(path, *a, **kw):
        if Path(str(path)).name.startswith("config.yaml") and "existing" in str(path):
            raise OSError("disk full")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(eb.os, "open", failing_open)
    with pytest.raises(OSError):
        import_bundle(bundle, PASS, target)
    monkeypatch.setattr(eb.os, "open", real_open)
    assert target.is_dir() and (target / "notes.txt").read_text() == "kept"


def test_a_successful_import_into_a_new_folder_still_works(tmp_path, monkeypatch):
    key = _key()
    bundle = tmp_path / "company.kmp"
    create_bundle(_source(tmp_path, key), PASS, bundle)
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    target = tmp_path / "new" / "company"
    import_bundle(bundle, PASS, target)
    assert (target / "kompany.db").exists() and (target / "config.yaml").exists()
    assert oct(target.stat().st_mode & 0o777) == "0o700"


def test_a_refused_remote_restore_leaves_no_target_and_no_downloaded_bundle(tmp_path, monkeypatch):
    from tests.test_remote_backup import _mock_s3_client, _valid_cfg_dict

    from kompany.state.remote_backup import RemoteBackupConfig, RemoteBackupError, restore_from_remote, upload_bundle

    cfg = RemoteBackupConfig.from_dict(_valid_cfg_dict())
    client = _mock_s3_client()
    good = upload_bundle(cfg, _source(tmp_path / "s", _key()), client=client)
    client._store[good["key"]] = _mismatched(tmp_path, tmp_path / "bad.kmp", cfg.passphrase).read_bytes()
    before = _listing(tmp_path)
    with pytest.raises(RemoteBackupError):
        restore_from_remote(cfg, tmp_path / "new" / "company", client=client)
    assert not (tmp_path / "new").exists()
    assert _listing(tmp_path) == before
    assert _leftovers("kompany-remote-restore-") == []


@pytest.mark.parametrize("case", ["no-config", "incomplete-config", "wrong-passphrase", "other-key", "no-bundle",
                                  "database-there"])
def test_the_remote_restore_command_changes_nothing_when_it_refuses(tmp_path, monkeypatch, case):
    """F11: the command read its settings through an engine, which filled the target first."""
    import yaml
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app
    from kompany.state import remote_backup as rb
    from tests.test_remote_backup import _mock_s3_client, _valid_cfg_dict

    client = _mock_s3_client()
    monkeypatch.setattr(rb, "_s3_client", lambda cfg: client)
    key = _key()
    if case != "no-bundle":
        rb.upload_bundle(rb.RemoteBackupConfig.from_dict(_valid_cfg_dict()), _source(tmp_path, key), client=client)
    remote = _valid_cfg_dict()
    if case == "other-key":
        bad = _mismatched(tmp_path / "bad", tmp_path / "bad.kmp", remote["passphrase"]).read_bytes()
        client._store.update({name: bad for name in client._store})
    if case == "incomplete-config":
        remote.pop("bucket")
    if case == "wrong-passphrase":
        remote["passphrase"] = "another invented passphrase"
    target = Path(os.environ["KOMPANY_DATA_DIR"])
    target.mkdir()
    (target / "config.yaml").write_text(yaml.safe_dump({} if case == "no-config" else {"remote_backup": remote}))
    if case == "database-there":
        (target / "kompany.db").write_bytes(b"present")
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    before = {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}
    args = ["remote-restore"] + ([] if case == "database-there" else ["--force"])

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.output   # no traceback
    assert result.output.strip()
    assert {p: p.read_bytes() for p in target.rglob("*") if p.is_file()} == before
    assert _listing(target) == sorted(p.name for p in before)


def test_the_remote_restore_command_restores_beside_the_config_file(tmp_path, monkeypatch):
    import yaml
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app
    from kompany.state import remote_backup as rb
    from tests.test_remote_backup import _mock_s3_client, _valid_cfg_dict

    client = _mock_s3_client()
    monkeypatch.setattr(rb, "_s3_client", lambda cfg: client)
    key = _key()
    rb.upload_bundle(rb.RemoteBackupConfig.from_dict(_valid_cfg_dict()), _source(tmp_path, key), client=client)
    target = Path(os.environ["KOMPANY_DATA_DIR"])
    target.mkdir()
    (target / "config.yaml").write_text(yaml.safe_dump({"remote_backup": _valid_cfg_dict()}))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    result = CliRunner().invoke(app, ["remote-restore"])   # no --force: there is no database yet
    assert result.exit_code == 0, result.output
    assert (target / "kompany.db").exists()
