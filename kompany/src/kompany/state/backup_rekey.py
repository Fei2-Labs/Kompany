"""Local backups under an older vault key (design v10, section 5 step 4, section 9, table E8).

Used by the compromised flow (``core/vault_compromised.py``) to find every local
backup made under the leaked key and to re-encrypt or delete each one, and by
a restore of a backup made under a ``previous`` key (a converted copy; the
original is never changed).

A backup is any SQLite file in the data folder (sub-folders included, also
``backups/raw-*`` and ``backups/corrupt-*``) or in a folder given with
``--also`` that has a ``credential_vault`` table. The live database (by device
and inode, its header is never read), the restore work folder
``.kompany-restore/``, log files (``-wal``, ``-shm``, ``-journal``) and this
module's own temporary files are skipped. Symbolic links are not followed.

Looking at a backup never changes it: a file alone is opened read-only and
immutable; a file with a ``-wal`` or ``-shm`` next to it is first copied with
them into a private folder (0700) and the copy is opened.

Re-encrypting (section 5 step 4): copy to a work file next to the backup
(0600), every row from ``key_from`` to ``key_to`` and the new fingerprint in one
transaction, ``VACUUM INTO`` a clean file (the freed pages of the work file
still hold the old ciphertext), check that file (``integrity_check``, every row
opens with ``key_to`` and holds what it held before, same names). Then
``note({"old_sha256", "new_sha256"})``, replace the original, replace the
sidecar (sha256, size, fingerprint). Both replacements: temporary file, fsync,
``os.replace``, fsync of the folder. A backup with a non-empty ``-wal`` next to
it is refused (see the notes of B3: open question).

Keys are passed as text in memory only; they never go into a file name, an
error, a log line or the ``note`` callback. ``note`` receives sha256 values only.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from cryptography.fernet import Fernet, InvalidToken

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

SQLITE_HEADER = b"SQLite format 3\x00"
LOG_SUFFIXES = ("-wal", "-shm", "-journal")
WORK_MARK = ".rekey-"          # <name>.rekey-work-<pid>-<id>, <name>.rekey-new-<pid>-<id>
RESTORE_DIRNAME = ".kompany-restore"
SKIP_NAMES = {kr.KEYRING_FILENAME, kr.KEY_FILENAME, ".vault-rotation.json", ".kompany.lock",
              ".kompany-restore-pending.json"}


class BackupChanged(RuntimeError):
    """The backup is neither the noted old one nor the noted new one (or it is gone); nothing was changed."""


class BackupRekeyRefused(RuntimeError):
    """The backup cannot be converted (a row does not open, damaged file, a log next to it); nothing was changed."""


@dataclass
class BackupFile:
    path: Path
    fingerprint: str | None   # recorded in the backup (or its sidecar), else of the key that opens every row
    opened_by: str | None     # key id; None = no known key; "no-vault" = nothing stored


# -- small helpers ----------------------------------------------------------------------

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sidecar_of(path: Path) -> Path | None:
    """``backups/<id>.json`` next to ``backups/<id>.db`` when it names this file."""
    side = Path(path).with_suffix(".json")
    if side == Path(path) or not side.is_file():
        return None
    try:
        meta = json.loads(side.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or Path(str(meta.get("path", ""))).name != Path(path).name:
        return None
    return side


def _sidecar_meta(path: Path) -> dict | None:
    side = sidecar_of(path)
    if side is None:
        return None
    return json.loads(side.read_text())


def _has_log(path: Path) -> bool:
    log = Path(str(path) + "-wal")
    return log.exists() and log.stat().st_size > 0


def _fernet(key: str) -> Fernet:
    return Fernet(key.encode("utf-8"))


def _token(value) -> bytes | None:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return None


def _rows(conn) -> list[tuple[str, object]]:
    return [(r[0], r[1]) for r in conn.execute("SELECT name, ciphertext FROM credential_vault ORDER BY name")]


def _digests(rows, key: str) -> dict[str, str] | None:
    """name -> sha256 of the plain value when every row opens with ``key``, else ``None``. No value is kept."""
    f = _fernet(key)
    out = {}
    for name, value in rows:
        token = _token(value)
        try:
            if token is None:
                raise InvalidToken
            out[str(name)] = hashlib.sha256(f.decrypt(token)).hexdigest()
        except (InvalidToken, ValueError, TypeError):
            return None
    return out


def _has_vault(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='credential_vault'").fetchone() \
        is not None


def _fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_synced(tmp: Path, target: Path) -> None:
    _fsync_file(tmp)
    os.replace(tmp, target)
    kr._fsync_folder(target.parent)


def _unlink_quiet(*paths: Path) -> None:
    for p in paths:
        with contextlib.suppress(OSError):
            p.unlink()


def _copy_private(src: Path, dst: Path) -> None:
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(src, "rb") as s, os.fdopen(fd, "wb") as d:
        shutil.copyfileobj(s, d, 1 << 20)
        d.flush()
        os.fsync(d.fileno())


@contextlib.contextmanager
def _opened(path: Path, work_root: Path):
    """A read-only connection that cannot change ``path`` or its log files."""
    path = Path(path)
    logs = [Path(str(path) + s) for s in ("-wal", "-shm") if Path(str(path) + s).exists()]
    if not logs:
        conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        try:
            yield conn
        finally:
            conn.close()
        return
    work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(work_root, 0o700)
    tmp = Path(tempfile.mkdtemp(prefix="inspect-", dir=work_root))
    try:
        copy = tmp / "copy.db"
        _copy_private(path, copy)
        for log in logs:
            _copy_private(log, Path(str(copy) + log.name[len(path.name):]))
        conn = sqlite3.connect(str(copy))
        try:
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# -- finding ----------------------------------------------------------------------------

def _live_identities(data_dir: Path) -> set[tuple[int, int]]:
    out = set()
    for name in ("kompany.db",) + tuple("kompany.db" + s for s in LOG_SUFFIXES):
        with contextlib.suppress(OSError):
            st = os.stat(Path(data_dir) / name)
            out.add((st.st_dev, st.st_ino))
    return out


def _candidates(root: Path, live: set[tuple[int, int]]) -> list[Path]:
    found = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != RESTORE_DIRNAME)
        for name in sorted(files):
            if name in SKIP_NAMES or name.endswith(LOG_SUFFIXES) or WORK_MARK in name or ".tmp-" in name:
                continue
            p = Path(folder) / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) in live or st.st_size < 100:
                continue
            try:
                with open(p, "rb") as fh:
                    if fh.read(16) != SQLITE_HEADER:
                        continue
            except OSError:
                continue
            found.append(p)
    return found


def find_backups(data_dir: Path, also: list[Path] = ()) -> list[BackupFile]:
    """Every local backup with a vault and the key that opens it; reads only.

    Raises :class:`kompany.state.vault_keyring.KeyringError` when the key ring
    cannot be read: without it no backup can be told apart.
    """
    data_dir = Path(data_dir)
    ring = kr.load_keyring(data_dir) or {"keys": []}
    live = _live_identities(data_dir)
    seen: set[tuple[int, int]] = set()
    out = []
    for root in [data_dir, *[Path(a) for a in also]]:
        if not root.is_dir():
            continue
        for path in _candidates(root, live):
            st = os.stat(path)
            if (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            item = _describe(path, ring, data_dir / RESTORE_DIRNAME)
            if item is not None:
                out.append(item)
    return out


def _describe(path: Path, ring: dict, work_root: Path) -> BackupFile | None:
    try:
        with _opened(path, work_root) as conn:
            if not _has_vault(conn):
                return None
            recorded = kr.db_fingerprint(conn)
            rows = _rows(conn)
    except sqlite3.DatabaseError:
        # A damaged SQLite file: it may hold the old key's rows, so it is listed for the owner.
        return BackupFile(path, None, None)
    if not recorded:
        meta = None
        with contextlib.suppress(OSError, ValueError):
            meta = _sidecar_meta(path)
        recorded = (meta or {}).get("vault_key_fingerprint") or None
    if recorded:
        known = kr.find(ring, recorded) if ring["keys"] else None
        return BackupFile(path, recorded, kr.key_id(recorded) if known else None)
    if not rows:
        return BackupFile(path, None, "no-vault")
    for e in kr.usable(ring):
        if _digests(rows, e["key"]) is not None:
            return BackupFile(path, e["fingerprint"], kr.key_id(e["fingerprint"]))
    return BackupFile(path, None, None)


# -- converting -------------------------------------------------------------------------

def _work_names(folder: Path, base: str) -> tuple[Path, Path]:
    tag = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return folder / f"{base}{WORK_MARK}work-{tag}", folder / f"{base}{WORK_MARK}new-{tag}"


def _convert(src: Path, key_from: str, key_to: str, work: Path, out: Path) -> None:
    """Write ``out``: the content of ``src`` with every row under ``key_to``, checked. ``src`` is only read."""
    if not kr.is_valid_key(key_from) or not kr.is_valid_key(key_to):
        raise BackupRekeyRefused("a key given for the conversion is not a valid vault key; nothing was changed")
    _copy_private(src, work)
    conn = sqlite3.connect(str(work), isolation_level=None)
    try:
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupRekeyRefused(f"{src.name} fails its integrity check; nothing was changed")
            if not _has_vault(conn):
                raise BackupRekeyRefused(f"{src.name} has no vault; nothing was changed")
        except sqlite3.DatabaseError as exc:
            raise BackupRekeyRefused(f"{src.name} is not a sound SQLite file; nothing was changed") from exc
        rows = _rows(conn)
        before = _digests(rows, key_from)
        if before is None:
            raise BackupRekeyRefused(f"not every stored credential of {src.name} opens with the key "
                                     f"{kr.key_id(key_fingerprint(key_from))}; nothing was changed")
        f_from, f_to = _fernet(key_from), _fernet(key_to)
        has_config = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_config'"
                                  ).fetchone() is not None
        # The work file is thrown away on any failure (``finally`` below), so no rollback is needed.
        conn.execute("BEGIN IMMEDIATE")
        for name, value in rows:
            conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?",
                         (f_to.encrypt(f_from.decrypt(_token(value))).decode("utf-8"), name))
        if has_config:
            kr.write_db_fingerprint(conn, key_to)
        conn.execute("COMMIT")
        conn.execute("VACUUM INTO ?", (str(out),))
    finally:
        conn.close()
        _unlink_quiet(work, *(Path(str(work) + s) for s in LOG_SUFFIXES))
    os.chmod(out, 0o600)
    _check_converted(out, key_to, before, has_config, src.name)


def _check_converted(out: Path, key_to: str, before: dict[str, str], has_config: bool, name: str) -> None:
    conn = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    try:
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        after = _digests(_rows(conn), key_to) if ok else None
        fp_ok = (not has_config) or kr.db_fingerprint(conn) == key_fingerprint(key_to)
    finally:
        conn.close()
    if not ok or after != before or not fp_ok:
        raise BackupRekeyRefused(f"the converted copy of {name} did not pass its check; nothing was changed")


def _write_sidecar(path: Path, side: Path, new_sha: str, key_to: str) -> None:
    meta = json.loads(side.read_text())
    meta.update({"sha256": new_sha, "size_bytes": Path(path).stat().st_size,
                 "vault_key_fingerprint": key_fingerprint(key_to),
                 "reencrypted_at": datetime.now(UTC).isoformat()})
    kr.write_private_atomic(side, (json.dumps(meta, indent=2) + "\n").encode("utf-8"))


def _sidecar_done(path: Path, new_sha: str) -> bool:
    meta = _sidecar_meta(path)
    return meta is None or meta.get("sha256") == new_sha


def reencrypt_backup(path: Path, key_from: str, key_to: str, note: Callable[[dict], None]) -> dict:
    """Re-encrypt one backup in place; returns ``{"old_sha256", "new_sha256"}``.

    ``note`` is called with the same dict before the original is replaced; when
    it raises, the original stays as it was.
    """
    path = Path(path)
    if not path.is_file():
        raise BackupChanged(f"{path} is not there any more; nothing was changed")
    if _has_log(path):
        raise BackupRekeyRefused(f"{path.name} has a write-ahead log next to it; it is not converted on its own. "
                                 "List it for the owner, or delete it. Nothing was changed")
    side = sidecar_of(path)
    old_sha = sha256_of(path)
    if side is not None:
        recorded = json.loads(side.read_text()).get("sha256")
        if recorded and recorded != old_sha:
            raise BackupRekeyRefused(f"{path.name} does not match the checksum in {side.name}; nothing was changed")
    work, new = _work_names(path.parent, path.name)
    try:
        _convert(path, key_from, key_to, work, new)
        new_sha = sha256_of(new)
        result = {"old_sha256": old_sha, "new_sha256": new_sha}
        note(dict(result))
        if sha256_of(path) != old_sha:
            raise BackupChanged(f"{path.name} changed while it was converted; nothing was changed")
        _replace_synced(new, path)
    finally:
        _unlink_quiet(new, work)
    if side is not None:
        _write_sidecar(path, side, new_sha, key_to)
    return result


def resume_reencrypt(path: Path, noted: dict) -> str:
    """After a cut-off, from the backup's present sha256 (never from a guess):

    old -> ``"again"`` (convert it from the start; left-over work files are removed);
    new, sidecar behind -> sidecar corrected, ``"checksum-only"``;
    new, sidecar right (or none) -> ``"done"``;
    anything else, or gone -> :class:`BackupChanged`, nothing changed.
    """
    path = Path(path)
    old, new = noted.get("old_sha256"), noted.get("new_sha256")
    if not path.is_file():
        raise BackupChanged(f"{path} is not there any more; nothing was changed")
    now = sha256_of(path)
    if now == old:
        for left in path.parent.glob(f"{path.name}{WORK_MARK}*"):
            _unlink_quiet(left)
        return "again"
    if now != new:
        raise BackupChanged(f"{path.name} is neither the backup noted before the conversion nor the converted one; "
                            "someone changed it. Nothing was changed")
    if _sidecar_done(path, new):
        return "done"
    side = sidecar_of(path)
    meta = json.loads(side.read_text())
    fp = _file_fingerprint(path)
    meta.update({"sha256": new, "size_bytes": path.stat().st_size, "reencrypted_at": datetime.now(UTC).isoformat()})
    if fp:
        meta["vault_key_fingerprint"] = fp
    kr.write_private_atomic(side, (json.dumps(meta, indent=2) + "\n").encode("utf-8"))
    return "checksum-only"


def _file_fingerprint(path: Path) -> str | None:
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def delete_backup(path: Path) -> None:
    """Delete one backup, its log files and its sidecar (the caller has asked the person); fsync the folder."""
    path = Path(path)
    side = sidecar_of(path)
    if not path.exists() and side is None:
        return
    _unlink_quiet(path, *(Path(str(path) + s) for s in LOG_SUFFIXES))
    for left in path.parent.glob(f"{path.name}{WORK_MARK}*"):
        _unlink_quiet(left)
    kr._fsync_folder(path.parent)
    if side is not None:
        _unlink_quiet(side)
        kr._fsync_folder(path.parent)


def converted_copy(path: Path, key_from: str, key_to: str, folder: Path) -> Path:
    """A checked copy of the backup under ``key_to`` in ``folder`` (0700); the original is untouched.

    The original's sha256 is compared with its sidecar before and after; any
    failure removes every temporary file (design v10 section 9, decision 6).
    """
    path = Path(path)
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    if not path.is_file():
        raise BackupRekeyRefused(f"{path} is not there; nothing was changed")
    if _has_log(path):
        raise BackupRekeyRefused(f"{path.name} has a write-ahead log next to it; refusing to convert it. "
                                 "Nothing was changed")
    first = sha256_of(path)
    meta = _sidecar_meta(path)
    if meta and meta.get("sha256") and meta["sha256"] != first:
        raise BackupRekeyRefused(f"{path.name} does not match its recorded checksum; nothing was changed")
    work, out = _work_names(folder, path.name)
    finished = False
    try:
        _convert(path, key_from, key_to, work, out)
        if sha256_of(path) != first:
            raise BackupChanged(f"{path.name} changed while it was converted; nothing was changed")
        finished = True
    finally:
        if not finished:
            _unlink_quiet(out, work)
    return out
