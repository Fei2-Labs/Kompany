"""Portable encrypted company bundle: export / import / handoff marker.

A bundle is the full engine state as one passphrase-encrypted file:
the SQLite database (snapshotted live via ``Connection.backup()``),
``config.yaml``, the vault master key, and any ``*.key`` files at the
data_dir root (e.g. a git-crypt key). Importing the bundle on a fresh
machine fully reconstitutes the company.

File format (version 1)::

    KOMPANYBUNDLE1\n
    <one-line JSON header: version, kdf, iterations, salt, created_at, files>\n
    <Fernet token of a gzipped tar archive of the files>

Secrets never leave the machine in plaintext: the tar payload is
encrypted with a Fernet key derived from the passphrase (PBKDF2-HMAC-
SHA256). The header is metadata only.

The ``--handoff`` flow additionally writes ``<data_dir>/.exported.json``
— a tombstone telling this machine's engine/daemon that the company
moved elsewhere, so two machines never tick the same company.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
from datetime import UTC, datetime
from glob import escape as glob_escape
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from kompany.state import import_state as ist
from kompany.state import vault_keyring as kr
from kompany.state.import_state import ImportStopped
from kompany.state.vault_check import check_vault, key_fingerprint, refusal_text

MAGIC = b"KOMPANYBUNDLE1\n"
KDF_ITERATIONS = 600_000
EXPORTED_MARKER = ".exported.json"
HANDOFF_GUIDANCE = (
    "This copy is paused for handoff. On the destination device, import the exported "
    "company with `kompany import <bundle>` and open CEO chat there. If the handoff "
    "was cancelled, keep other copies stopped and import into a fresh workspace "
    "on this device instead. Send your message again in the imported company."
)
DB_FILENAME = "kompany.db"
SECRET_FILENAMES = {".vault-master.key"}
EXPORT_WORK_DIRNAME = ".kompany-export"
EXPORT_RUN_PREFIX = "run-"


class ExportRefused(ValueError):
    """The snapshot and the vault key do not fit together; no bundle was made."""


class BundlePassphraseError(ValueError):
    """Wrong passphrase (or corrupted bundle payload)."""


def derive_key(passphrase: str, salt: bytes, iterations: int = KDF_ITERATIONS) -> bytes:
    """Derive a Fernet key from a passphrase via PBKDF2-HMAC-SHA256."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


def _bundle_files(data_dir: Path) -> list[Path]:
    """Config + other ``*.key`` files at the data_dir root.

    The database and the vault key are handled separately: a bundle holds only the vault key its
    own database uses. A ``*.key`` file that holds any key of the key ring is left out.
    """
    ring_fingerprints = {e["fingerprint"] for e in (_ring(data_dir) or {"keys": []})["keys"]}
    files: list[Path] = []
    config = data_dir / "config.yaml"
    if config.is_file():
        files.append(config)
    for path in sorted(data_dir.iterdir()):
        if not path.is_file():
            continue
        if path.name in SECRET_FILENAMES or path.suffix != ".key":
            continue
        if ring_fingerprints:
            try:
                text = path.read_text().strip()
            except (OSError, ValueError):
                text = ""
            if text and key_fingerprint(text) in ring_fingerprints:
                continue
        files.append(path)
    return files


def _ring(data_dir: Path) -> dict | None:
    try:
        return kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise ExportRefused(f"{exc}. No bundle was made") from exc


def _key_of_snapshot(data_dir: Path, snapshot: Path) -> str | None:
    """The one key that belongs into the bundle: named by the snapshot's own fingerprint, proved by
    opening every stored credential of the snapshot. Raises :class:`ExportRefused`."""
    ring = _ring(data_dir)
    if snapshot.stat().st_size == 0:   # no database yet
        return kr.current(ring)["key"] if ring else kr.read_key_file(data_dir)
    conn = sqlite3.connect(str(snapshot))
    try:
        fingerprint = kr.db_fingerprint(conn)
        has_vault = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = "
                                 "'credential_vault'").fetchone()
        if ring is not None:
            entry = kr.find(ring, fingerprint) if fingerprint else kr.current(ring)
            if entry is None or not entry.get("key"):
                raise ExportRefused(f"the database uses vault key {kr.key_id(fingerprint)}, which the key ring does "
                                    "not hold; run `kompany vault status`. No bundle was made")
            if entry["status"] == "retiring":
                raise ExportRefused("the database still uses the compromised vault key; finish `kompany vault "
                                    "rotate-key --compromised --resume` first. No bundle was made")
            key = entry["key"]
        else:
            key = kr.read_key_file(data_dir) or os.environ.get("KOMPANY_VAULT_KEY", "").strip() or None
            if fingerprint and (not key or key_fingerprint(key) != fingerprint):
                raise ExportRefused(f"the database uses vault key {kr.key_id(fingerprint)}, but the key ring is "
                                    "missing; run `kompany vault repair`. No bundle was made")
        if has_vault:
            check = check_vault(conn, key)
            if not check.opens:
                raise ExportRefused(f"{len(check.not_opening)} of {check.rows} stored credentials do not open with "
                                    f"the vault key of this database ({', '.join(sorted(check.not_opening))}); see "
                                    "`kompany doctor`. No bundle was made")
        return key
    finally:
        conn.close()


EXTENSIONS_DIR = "extensions"


def _extension_members(data_dir: Path) -> list[tuple[str, Path]]:
    """Customer-evolution layer (07-24): every file under ``extensions/``
    travels with the company, independent of vendor release state."""
    root = data_dir / EXTENSIONS_DIR
    if not root.is_dir():
        return []
    return [(f"{EXTENSIONS_DIR}/{p.relative_to(root).as_posix()}", p)
            for p in sorted(root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts]


def _safe_extension_member(name: str) -> Path | None:
    """``extensions/<rel>`` with no traversal → relative Path; else None."""
    if not name.startswith(EXTENSIONS_DIR + "/"):
        return None
    rel = Path(name)
    if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
        return None
    return rel


def _snapshot_db(data_dir: Path, target: Path) -> None:
    """Snapshot the live database (WAL-safe) to ``target``."""
    db_path = data_dir / DB_FILENAME
    if not db_path.exists():
        target.touch()
        return
    src = sqlite3.connect(str(db_path))
    try:
        dest = sqlite3.connect(str(target))
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _clean_old_export_runs(base: Path) -> None:
    """Remove run folders of killed exports (their process is gone); never touch a live one."""
    for left in sorted(base.iterdir()):
        if left.is_symlink() or not left.is_dir() or not left.name.startswith(EXPORT_RUN_PREFIX):
            continue
        parts = left.name.split("-")
        if len(parts) < 3 or not parts[1].isdigit():
            continue
        pid = int(parts[1])
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
            continue   # still running: another export
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        shutil.rmtree(left, ignore_errors=True)


def _export_work_base(data_dir: Path) -> Path:
    """The private 0700 folder inside the data folder that holds this export's snapshot."""
    base = data_dir / EXPORT_WORK_DIRNAME
    if base.is_symlink():
        raise ExportRefused(f"{base} is a symbolic link; refusing to use it. No bundle was made")
    try:
        base.mkdir(mode=0o700)
    except FileExistsError:
        if base.is_symlink() or not base.is_dir():
            raise ExportRefused(f"{base} is not a private folder; refusing to use it. No bundle was made") from None
    os.chmod(base, 0o700)
    return base


def create_bundle(
    data_dir: Path,
    passphrase: str,
    out_path: Path | None = None,
) -> dict:
    """Export the full engine state to a passphrase-encrypted bundle file.

    The bundle holds the one vault key its database uses, as ``.vault-master.key`` (0.1.40 reads
    it too), never the key ring. It is written to ``<name>.partial-<pid>`` (0600), read back and
    checked, and only then gets its name (E1). The header names the key by its fingerprint.

    Returns metadata: ``{path, size_bytes, files, created_at, vault_key_fingerprint}``.
    """
    if not passphrase:
        raise ValueError("A non-empty passphrase is required")
    data_dir = Path(data_dir).expanduser()
    created_at = datetime.now(UTC)
    if out_path is None:
        ts = created_at.strftime("%Y%m%dT%H%M%S")
        out_path = Path.cwd() / f"kompany-export-{ts}.kmp"
    out_path = Path(out_path).expanduser()

    base = _export_work_base(data_dir)
    _clean_old_export_runs(base)
    work = base / f"{EXPORT_RUN_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"
    work.mkdir(mode=0o700)
    try:
        snapshot = work / DB_FILENAME
        _snapshot_db(data_dir, snapshot)
        vault_key = _key_of_snapshot(data_dir, snapshot)
        members: list[tuple[str, Path | bytes]] = [(DB_FILENAME, snapshot)]
        if vault_key:
            members.append((kr.KEY_FILENAME, vault_key.encode("utf-8")))   # memory only, never a file
        members += [(p.name, p) for p in _bundle_files(data_dir)]
        members += [(name, path) for name, path in _extension_members(data_dir)]

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, source in members:
                if isinstance(source, bytes):
                    info = tarfile.TarInfo(name)
                    info.size = len(source)
                    info.mode = 0o600
                    tar.addfile(info, io.BytesIO(source))
                else:
                    tar.add(str(source), arcname=name)
        payload = buf.getvalue()
    finally:
        shutil.rmtree(work, ignore_errors=True)
        with contextlib.suppress(OSError):
            base.rmdir()   # only while empty: another export may still use it

    salt = os.urandom(16)
    token = Fernet(derive_key(passphrase, salt)).encrypt(payload)
    header = {
        "version": 1,
        "kdf": "pbkdf2-sha256",
        "iterations": KDF_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "created_at": created_at.isoformat(),
        "files": [name for name, _ in members],
    }
    if vault_key and kr.is_valid_key(vault_key):
        header["vault_key_fingerprint"] = key_fingerprint(vault_key)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _write_checked(out_path, MAGIC + json.dumps(header).encode("utf-8") + b"\n" + token)
    return {
        "path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "files": header["files"],
        "created_at": header["created_at"],
        "vault_key_fingerprint": header.get("vault_key_fingerprint"),
    }


def _write_checked(out_path: Path, data: bytes) -> None:
    """``out_path`` appears only complete: partial file (0600), fsync, read back, replace, fsync folder."""
    for left in out_path.parent.glob(f"{glob_escape(out_path.name)}.partial-*"):
        left.unlink(missing_ok=True)   # of an export that was cut off
    partial = out_path.with_name(f"{out_path.name}.partial-{os.getpid()}")
    try:
        fd = os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if hashlib.sha256(partial.read_bytes()).digest() != hashlib.sha256(data).digest():
            raise OSError(f"{partial.name} did not read back as written; no bundle was made")
        os.replace(partial, out_path)
        kr._fsync_folder(out_path.parent)
    finally:
        partial.unlink(missing_ok=True)


def read_bundle_header(bundle_path: Path) -> dict:
    """Return the plaintext metadata header of a bundle file."""
    with open(Path(bundle_path).expanduser(), "rb") as f:
        if f.read(len(MAGIC)) != MAGIC:
            raise ValueError(f"Not a Kompany bundle: {bundle_path}")
        return json.loads(f.readline().decode("utf-8"))


def import_bundle(
    bundle_path: Path,
    passphrase: str,
    data_dir: Path,
    force: bool = False,
    check_keys: bool = True,
) -> dict:
    """Reconstitute the company state from a bundle into ``data_dir``.

    Refuses to overwrite an existing database unless ``force``. Wrong
    passphrase raises :class:`BundlePassphraseError`. Clears any
    exported tombstone so the imported company is live here.

    Completely or not at all (``state/import_state.py``). The bundle's key must open every stored
    credential of its database. A folder without stored credentials and backups takes the bundle's key
    as ``current`` (its own becomes ``previous``). A folder with data keeps its own key: the bundle's
    database is converted to it in a copy, the bundle's key is kept as ``previous``. A key that is
    ``retiring`` or ``retired`` here is refused.
    """
    bundle_path = Path(bundle_path).expanduser()
    data_dir = Path(data_dir).expanduser()
    db_path = data_dir / DB_FILENAME
    if db_path.exists() and not force:
        raise FileExistsError(
            f"A company database already exists at {db_path}. "
            "Re-run with --force to overwrite it."
        )

    with open(bundle_path, "rb") as f:
        if f.read(len(MAGIC)) != MAGIC:
            raise ValueError(f"Not a Kompany bundle: {bundle_path}")
        header = json.loads(f.readline().decode("utf-8"))
        token = f.read()

    salt = base64.b64decode(header["salt"])
    iterations = int(header.get("iterations", KDF_ITERATIONS))
    try:
        payload = Fernet(derive_key(passphrase, salt, iterations)).decrypt(token)
    except InvalidToken as exc:
        raise BundlePassphraseError(
            "Could not decrypt bundle: wrong passphrase or corrupted file"
        ) from exc

    if not check_keys:  # a merge reads the bundle into its own scratch folder
        _make_target(data_dir)
        written = _write_members(payload, data_dir, db_path)
    else:
        written = _import_whole(payload, data_dir, force)
    return {
        "data_dir": str(data_dir),
        "files": written,
        "bundle_created_at": header.get("created_at"),
        "imported_at": datetime.now(UTC).isoformat(),
    }


# -- an import, completely or not at all (design v10 section 9) ------------------------------

def _payload_members(payload: bytes) -> dict[str, bytes]:
    """The members an import accepts: files at the top, and ``extensions/`` without a way out."""
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if not member.isfile() or "\\" in name:
                continue
            top = name in (DB_FILENAME, "config.yaml") or (name.endswith(".key") and "/" not in name)
            if _safe_extension_member(name) is None and not top:
                continue
            out[name] = tar.extractfile(member).read()
    return out


def _scratch(data_dir: Path) -> Path:
    """A private folder (0700) beside the target, on its disk and never in it or in /tmp (I3R2-1);
    what a killed import left there is removed first."""
    import shutil
    import time

    parent = data_dir.parent
    while not parent.exists():
        parent = parent.parent
    for left in parent.glob(".kompany-import-check-*"):
        try:
            if time.time() - left.lstat().st_mtime > 3600 and left.is_dir() and not left.is_symlink():
                shutil.rmtree(left, ignore_errors=True)
        except OSError:
            pass
    return Path(tempfile.mkdtemp(prefix=".kompany-import-check-", dir=str(parent)))


def _key_of_bundle(db: Path, bundle_key: str | None, ring: dict | None) -> str | None:
    """The key that opens every stored credential of the bundle (``None``: nothing stored, no key)."""
    conn = sqlite3.connect(str(db))
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BundleKeyMismatch("the database in this bundle does not pass its check. Nothing was changed")
        fingerprint = kr.db_fingerprint(conn)
        has_vault = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = "
                                 "'credential_vault'").fetchone()
        valid = bundle_key if bundle_key and kr.is_valid_key(bundle_key) else None
        env = os.environ.get("KOMPANY_VAULT_KEY", "").strip()
        others = [e["key"] for e in kr.usable(ring)] if ring else []
        candidates = [valid] if valid else [k for k in (env, *others) if k and kr.is_valid_key(k)]
        first = None
        for key in candidates:
            if not has_vault:
                return key
            check = check_vault(conn, key, fingerprint)
            if check.opens:
                return key
            first = first or check
        if first is None:
            if not has_vault:
                return None
            first = check_vault(conn, None, fingerprint)
            if first.opens:   # nothing stored, no fingerprint
                return None
        raise BundleKeyMismatch(
            refusal_text(first, what="this bundle", audited=False)
            .replace("To restore it, stop Kompany, put the vault key that was live when it was made in place, "
                     "start Kompany and try again",
                     "Set KOMPANY_VAULT_KEY to the vault key the company used when the bundle was made, or "
                     "export it again on a machine where its key is stored in the key file, then import again"))
    except sqlite3.DatabaseError as exc:
        raise BundleKeyMismatch(f"the database in this bundle cannot be read ({exc}). Nothing was changed") from exc
    finally:
        conn.close()


def _import_whole(payload: bytes, data_dir: Path, force: bool = False) -> list[str]:
    import shutil

    members = _payload_members(payload)
    db_bytes = members.pop(DB_FILENAME, None)
    raw_key = members.pop(kr.KEY_FILENAME, None)
    bundle_key = raw_key.decode("utf-8", "replace").strip() if raw_key else None
    work = _scratch(data_dir)
    try:
        if db_bytes is not None:
            fd = os.open(str(work / "bundle.db"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(db_bytes)
        return _import_checked(work, members, raw_key, bundle_key, db_bytes is not None, data_dir, force)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _refusal_tail(previous_put_back: bool) -> str:
    return ("the previous broken import was put back; this run did not start" if previous_put_back
            else "Nothing was changed")


def _refuse_unfinished(data_dir: Path, previous_put_back: bool = False) -> None:
    tail = _refusal_tail(previous_put_back)
    if (data_dir / ist.RESTORE_MARK).exists():
        raise ImportRefused(f"a restore was cut off and is not checked yet; start Kompany once. {tail}")
    progress = ist.read_progress(data_dir)
    if progress is not None and progress.get("flow") != "import":
        raise ImportRefused("a vault key rotation has not finished; see `kompany vault status` and finish it "
                            f"first. {tail}")


def _import_checked(work: Path, members: dict[str, bytes], raw_key: bytes | None, bundle_key: str | None,
                    has_db: bool, data_dir: Path, force: bool = False) -> list[str]:
    import uuid

    from kompany.core.data_folder import data_folder

    db_path = data_dir / DB_FILENAME
    _refuse_unfinished(data_dir)
    ring = _import_ring(data_dir)
    key = _key_of_bundle(work / "bundle.db", bundle_key, ring) if has_db else (
        bundle_key if bundle_key and kr.is_valid_key(bundle_key) else None)
    has_live = db_path.exists() and db_path.stat().st_size > 0
    if has_live and not has_db:
        raise ImportRefused("this bundle holds no database. Nothing was changed")
    if key and ring is not None:
        known = kr.find(ring, key_fingerprint(key))
        if known is not None and known["status"] in ("retiring", "retired"):
            raise BundleKeyMismatch(f"this bundle was made under vault key {kr.key_id(known['fingerprint'])}, which "
                                    f"is {known['status']} in this folder; an import does not bring it back. Nothing "
                                    "was changed")
    if has_live and ring is None and _folder_has_vault_data(data_dir):
        raise ImportRefused("this folder has data but no key ring yet; start Kompany once (it sets the ring up), "
                            "stop it and import again. Nothing was changed")
    import_id = uuid.uuid4().hex

    made = _make_target(data_dir)
    lock = data_folder(data_dir)
    was_held = lock._held
    finished = False
    try:
        with lock.exclusive():
            has_live = db_path.exists() and db_path.stat().st_size > 0
            _refuse_other_programs(data_dir, lock, needed=has_live)
            settled = ist.settle(data_dir, starting=False)   # an import that was cut off is undone first
            put_back = bool(settled and "did not happen" in settled)
            _refuse_unfinished(data_dir, previous_put_back=put_back)
            has_live = db_path.exists() and db_path.stat().st_size > 0
            if has_live and not force:
                raise FileExistsError(f"A company database already exists at {db_path}. "
                                      "Re-run with --force to overwrite it.")
            if has_live and not has_db:
                raise ImportRefused(f"this bundle holds no database. {_refusal_tail(put_back)}")
            ring = _import_ring(data_dir)                 # decided from the state after settle, under the lock
            if key and ring is not None:
                known = kr.find(ring, key_fingerprint(key))
                if known is not None and known["status"] in ("retiring", "retired"):
                    raise BundleKeyMismatch(f"this bundle was made under vault key {kr.key_id(known['fingerprint'])}, "
                                            f"which is {known['status']} in this folder; an import does not bring it "
                                            f"back. {_refusal_tail(put_back)}")
            keeps_own = ring is not None and _folder_has_vault_data(data_dir)
            live_key = kr.current(ring)["key"] if keeps_own else key
            if has_db:
                _prepare_database(work, key, live_key, import_id)
            keyring_files, key_file = _key_files(data_dir, ring, key, live_key, raw_key)
            files = list(keyring_files) + list(members.items())
            deferred = [key_file] if key_file else []
            backup = f"import-{import_id[:12]}" if has_live else None   # noted before it is made
            try:
                ist.begin(data_dir, import_id, files, target="data" if has_live else "empty",
                          backup=backup, deferred=deferred)
                if has_live:
                    _register_as_backup(work, data_dir, backup, live_key)
                elif has_db:
                    _place_database(work / "ready.db", db_path)
                    if key_file:
                        _place_key_file(data_dir, key_file)
                elif key_file:
                    _place_key_file(data_dir, key_file)
            except Exception:
                ist.settle(data_dir, starting=False)
                raise
        if has_live:
            _restore_into_live(data_dir, backup)
            if key_file:                                   # design order: database last, then the key file
                _place_key_file(data_dir, key_file)
        with lock.exclusive():
            if has_db:
                ist.settle(data_dir, starting=False)
            else:
                ist.finish_without_database(data_dir)
        finished = True
    finally:
        if not finished:
            _remove_made(made)
        if made and not finished or not was_held:
            lock.release()
    names = ([DB_FILENAME] if has_db else []) + list(members)
    return names + ([kr.KEY_FILENAME] if raw_key else [])


def _import_ring(data_dir: Path) -> dict | None:
    try:
        return kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise ImportRefused(f"{exc}. Nothing was changed") from exc


def _refuse_other_programs(data_dir: Path, lock, *, needed: bool) -> None:
    from kompany.state import db_guard
    from kompany.state.exclusive_check import FolderInUse, processes_using

    if lock.lock_problem and needed:
        raise ImportRefused(f"the data folder cannot be locked ({lock.lock_problem}); an import over existing data "
                            "needs the lock. Nothing was changed")
    if not needed:
        return
    report = processes_using(db_guard.database_paths(data_dir / DB_FILENAME) + [data_dir / ".kompany.lock"])
    if report.status == "found":
        raise FolderInUse(f"stop every Kompany program that uses this folder first ({report.describe()}). Nothing "
                          "was changed", report.names())


def _prepare_database(work: Path, key: str | None, live_key: str | None, import_id: str) -> None:
    """``ready.db``: the bundle's database under the key the folder uses afterwards, with this import's number."""
    from kompany.state.backup_rekey import BackupRekeyRefused, converted_copy

    source, ready = work / "bundle.db", work / "ready.db"
    if key and live_key and key != live_key and _table(source, "credential_vault"):
        try:
            os.replace(converted_copy(source, key, live_key, work), ready)
        except BackupRekeyRefused as exc:
            raise BundleKeyMismatch(str(exc)) from exc
    else:
        os.replace(source, ready)
    conn = sqlite3.connect(str(ready))
    try:
        conn.execute(ist.CONFIG_TABLE)
        if live_key:
            kr.write_db_fingerprint(conn, live_key)
        conn.execute("INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (ist.IMPORT_ID_KEY, import_id))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _table(db: Path, name: str) -> bool:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
                            ).fetchone() is not None
    finally:
        conn.close()


def _key_files(data_dir: Path, ring: dict | None, key: str | None, live_key: str | None,
               raw_key: bytes | None) -> tuple[list[tuple[str, bytes]], tuple[str, bytes] | None]:
    """The key ring file first and the key file last (nothing when the bundle brings no usable key)."""
    if key is None:
        return [], ((kr.KEY_FILENAME, raw_key) if raw_key and ring is None else None)
    if ring is None:
        ring = kr.new_ring(key, "bundle")
        own = kr.read_key_file(data_dir)                 # a folder of 0.1.40: its key is not lost
        if own and own != key and kr.is_valid_key(own):
            ring["keys"].append(kr.entry(own, "key file", "previous"))
    elif kr.current(ring)["key"] != live_key:            # empty folder or a new machine: the bundle's key is live
        kr.current(ring)["status"] = "previous"
        known = kr.find(ring, key_fingerprint(key))
        if known is None:
            ring["keys"].append(kr.entry(key, "bundle", "current"))
        else:
            known["status"] = "current"
    elif kr.find(ring, key_fingerprint(key)) is None:    # the folder keeps its own; the bundle's opens its backups
        ring["keys"].append(kr.entry(key, "bundle", "previous"))
    found = kr.problems(ring)
    if found:
        raise ImportRefused("the key ring would break its rules: " + "; ".join(found) + ". Nothing was changed")
    return ([(kr.KEYRING_FILENAME, (json.dumps(ring, indent=2) + "\n").encode("utf-8"))],
            (kr.KEY_FILENAME, str(kr.current(ring)["key"]).encode("utf-8")))


def _place_key_file(data_dir: Path, entry: tuple[str, bytes]) -> None:
    """Write the key file after the database: the last file of an import (design v10 section 9)."""
    name, content = entry
    kr.write_private_atomic(data_dir / name, content)


def _place_database(ready: Path, db_path: Path) -> None:
    """Into a folder without a database: temporary file, fsync, replace. The appearance is the boundary."""
    tmp = db_path.with_name(db_path.name + ".importing")
    tmp.unlink(missing_ok=True)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(ready.read_bytes())
        fh.flush()
        os.fsync(fh.fileno())
    for suffix in ("-wal", "-shm"):                      # logs without a database (or of an empty one)
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
    os.replace(tmp, db_path)
    kr._fsync_folder(db_path.parent)


def _register_as_backup(work: Path, data_dir: Path, name: str, live_key: str | None) -> None:
    """The prepared database as a backup of this folder, so that the restore writes it into the live one."""
    folder = data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    content = (work / "ready.db").read_bytes()
    kr.write_private_atomic(folder / f"{name}.db", content)
    meta = {"id": name, "label": "import", "kind": "import", "path": str(folder / f"{name}.db"),
            "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
            "created_at": datetime.now(UTC).isoformat()}
    if live_key:
        meta["vault_key_fingerprint"] = key_fingerprint(live_key)
    kr.write_private_atomic(folder / f"{name}.json", json.dumps(meta, indent=2).encode("utf-8"))


def _restore_into_live(data_dir: Path, backup: str) -> None:
    """The command-line restore writes the prepared database: automatic backup, mark, one commit, check."""
    from kompany.core.data_folder import data_folder
    from kompany.core.restore_cli import restore_from_command_line

    try:
        result = restore_from_command_line(data_dir, backup)
    except Exception as exc:
        if (data_dir / ist.RESTORE_MARK).exists():
            raise ImportStopped(f"the import stopped while the database was written ({type(exc).__name__}: {exc}). "
                                "Start Kompany once: it checks the database, then finishes the import or puts "
                                "everything back") from exc
        with data_folder(data_dir).exclusive():
            ist.settle(data_dir, starting=False)
        raise ImportRefused(f"the import did not happen: {exc}. The files are as they were before") from exc
    if (data_dir / ist.RESTORE_MARK).exists():
        raise ImportStopped("the database of the import was written, but its check did not pass "
                            f"({result.get('after_restore_error')}); the next start of Kompany checks it again")


def _make_target(data_dir: Path) -> list[Path]:
    """Create the target (0700) and missing parents; return the folders this run made, outermost first."""
    from kompany.core.data_folder import create_data_folder

    missing = []
    p = Path(data_dir)
    while not p.exists() and p != p.parent:
        missing.append(p)
        p = p.parent
    create_data_folder(data_dir)
    return list(reversed(missing))


def _remove_made(made: list[Path]) -> None:
    """After a failure: remove the folders this run made (the target with what was written into it, then
    the parents it made, innermost first, only while empty). A folder that existed before is never touched."""
    import shutil

    if not made:
        return
    shutil.rmtree(made[-1], ignore_errors=True)
    for folder in reversed(made[:-1]):
        try:
            folder.rmdir()
        except OSError:
            break


def _write_members(payload: bytes, data_dir: Path, db_path: Path) -> list[str]:
    # Stale WAL/SHM from a previous db must not shadow the imported snapshot.
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.exists():
            sidecar.unlink()

    written: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            ext_rel = _safe_extension_member(name) if member.isfile() else None
            if ext_rel is None and (not member.isfile() or "/" in name or "\\" in name or name.startswith(".")):
                if name not in SECRET_FILENAMES:
                    continue
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            if ext_rel is not None:
                target = data_dir / ext_rel
                target.parent.mkdir(parents=True, exist_ok=True)
            else:
                target = data_dir / Path(name).name
            secret = target.suffix == ".key" or target.name in SECRET_FILENAMES
            fd = os.open(
                str(target),
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600 if secret else 0o644,
            )
            try:
                os.write(fd, extracted.read())
            finally:
                os.close(fd)
            written.append(str(ext_rel) if ext_rel is not None else target.name)

    return written


class BundleKeyMismatch(ValueError):
    """The bundle's stored credentials would not open, or its key is not accepted here."""


class ImportRefused(ValueError):
    """The import was refused or undone; the folder is as it was before."""


def _readonly_uri(path: Path, *, immutable: bool = False) -> str:
    """A SQLite read-only URI that survives ``#``, ``?`` and ``%`` in the path."""
    uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro" + ("&immutable=1" if immutable else "")


def _folder_has_vault_data(data_dir: Path) -> bool:
    import sqlite3

    if any((data_dir / "backups").glob("*.db")):
        return True
    db = data_dir / DB_FILENAME
    if not db.exists():
        return False
    try:
        wal = db.with_name(db.name + "-wal")
        conn = sqlite3.connect(_readonly_uri(db, immutable=not (wal.exists() and wal.stat().st_size)), uri=True)
        try:
            return conn.execute("SELECT count(*) FROM credential_vault").fetchone()[0] > 0
        finally:
            conn.close()
    except sqlite3.Error:
        return True  # cannot tell: treat as data that must not be lost


def exported_marker_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / EXPORTED_MARKER


def write_exported_marker(data_dir: Path, bundle_path: str) -> dict:
    """Tombstone this data_dir: the company was handed off elsewhere."""
    meta = {
        "exported_at": datetime.now(UTC).isoformat(),
        "bundle_path": bundle_path,
    }
    exported_marker_path(data_dir).write_text(json.dumps(meta, indent=2))
    return meta


def read_exported_marker(data_dir: Path) -> dict | None:
    """Return the tombstone metadata, or None when this data_dir is live."""
    path = exported_marker_path(data_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {"exported_at": None, "bundle_path": None}
