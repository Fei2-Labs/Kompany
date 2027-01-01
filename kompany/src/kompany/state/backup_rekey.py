"""Local backups under an older vault key (design v10, section 5 step 4, section 9, table E8).

Used by the compromised flow (``core/vault_compromised.py``) to find every local
backup made under the leaked key and to re-encrypt or delete each one, and by
a restore of a backup made under a ``previous`` key (a converted copy; the
original is never changed).

A backup is any SQLite file in the data folder (sub-folders included, also
``backups/raw-*`` and ``backups/corrupt-*``) or in a folder given with
``--also`` that has a ``credential_vault`` table. The restore work folder
``.kompany-restore/``, the login scan's ``.login-scan/`` (copies that a killed program
left in either are removed first), log files (``-wal``, ``-shm``, ``-journal``) and ``*.tmp-*``
files are skipped; symbolic links are not followed.

A live database is never listed, opened, converted or deleted (review F8): the
database files of this folder and of every registered workspace (device and
inode), and a ``kompany.db`` next to the files of a data folder. A file that may
be live (a ``kompany.db`` outside ``backups/``, a ``-shm`` beside it, a lock held
by another process) is listed as ``maybe-live`` for a person, without opening it.

The key of a backup is proved by decrypting every row (CISO 7.3, B3-1); a
recorded fingerprint (in the backup or its sidecar) is only a hint. Rows under
more than one key are ``mixed``; see :class:`BackupFile` for every result.
Work files of a killed re-encryption (``<name>.rekey-*``) are listed as
``leftover`` and removed by the next re-encryption, resume or delete (review F9).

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
``os.replace``, fsync of the folder. A backup with a non-empty ``-wal`` or
``-journal`` next to it is refused and reported (``logs_beside``): a person decides.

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
from glob import escape as glob_escape
from dataclasses import dataclass, field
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
SCAN_DIRNAME = ".login-scan"            # private copies of a login scan (config/workspaces.py)
SCAN_PREFIX = "kompany-login-scan-"    # the only names a scan makes inside .login-scan
SKIP_NAMES = {kr.KEYRING_FILENAME, kr.KEY_FILENAME, ".vault-rotation.json", ".kompany.lock",
              ".kompany-restore-pending.json"}


class BackupChanged(RuntimeError):
    """The backup is neither the noted old one nor the noted new one (or it is gone); nothing was changed."""


class BackupRekeyRefused(RuntimeError):
    """The backup cannot be converted (a row does not open, damaged file, a log next to it); nothing was changed."""


@dataclass
class BackupFile:
    """One backup as found. Only ``fingerprint``/``opened_by`` are proved; ``recorded`` is a hint (B3-1)."""

    path: Path
    fingerprint: str | None   # of the key that opened every row (proved); empty vault: the recorded one
    opened_by: str | None     # key id; None = no known key (listed for a person); "no-vault" = nothing stored
    recorded: str | None = None          # fingerprint written in the backup or its sidecar; None = no fingerprint
    recorded_in: str | None = None       # "database" | "sidecar" | None
    problem: str | None = None           # None | "no-known-key" | "mixed" | "retired-key" | "damaged" | "unseen"
    #   "no-known-key": no key in the ring opens a row;  "mixed": rows under more than one key (see keys_in_rows);
    #   "retired-key": recorded under a retired key, nothing opens;  "damaged": SQLite cannot read it;
    #   "unseen": the folder or file could not be read (not listed as "no backup");
    #   "maybe-live": it may be a live database (never opened, never changed: a person looks);
    #   "other-data-folder": the main database of another data folder (never opened: run the flow there);
    #   "leftover": a work file of a cut-off re-encryption (see leftover_of; removed by reencrypt/resume/delete)
    logs_beside: list[str] = field(default_factory=list)   # non-empty -wal / -journal next to it: a person decides
    rows: int = 0
    keys_in_rows: list[str] = field(default_factory=list)  # key ids that open at least one row
    leftover_of: Path | None = None
    why: str | None = None               # for "maybe-live": the reason, for a person

    @property
    def kind(self) -> str:
        """For B2 (vault_retire): ``backup`` | ``leftover`` | ``other-data-folder``."""
        if self.problem in ("leftover", "other-data-folder"):
            return self.problem
        return "backup"

    @property
    def state(self) -> str:
        """For B2 (vault_retire): ``ok`` | ``no-known-key`` | ``damaged`` | ``mixed`` | ``no-fingerprint`` | ``unknown``.

        ``unknown``: not opened (``maybe-live``, ``other-data-folder``). ``no-fingerprint``: the key was proved by
        trying, nothing is recorded in the file or a sidecar (CISO 7.3 (b) 2).
        """
        if self.problem in ("maybe-live", "other-data-folder", "unseen"):
            return "unknown"
        if self.problem in ("no-known-key", "retired-key"):
            return "no-known-key"
        if self.problem in ("damaged", "mixed"):
            return self.problem
        if self.opened_by is None:
            return "no-known-key"
        if self.opened_by != "no-vault" and self.recorded is None:
            return "no-fingerprint"
        return "ok"

    @property
    def needs_person(self) -> bool:
        """True when the flow cannot decide on its own: no proved key, a log beside it, or it may be live."""
        return (self.opened_by is None and self.problem != "leftover") or bool(self.logs_beside) \
            or self.problem in ("maybe-live", "other-data-folder", "unseen")

    def may_need(self, key_id: str) -> bool:
        """For retiring a key: True unless it is proved that no row of this file needs ``key_id``."""
        if self.opened_by == "no-vault":
            return False
        if self.opened_by is not None and self.problem != "leftover":
            return self.opened_by == key_id or bool(self.logs_beside)
        if self.problem in ("mixed", "leftover") and self.keys_in_rows and self.rows:
            return key_id in self.keys_in_rows or self.problem == "mixed"
        return True   # not known: damaged, no known key, retired key, maybe live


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


def _logs_beside(path: Path) -> list[str]:
    """Names of a non-empty ``-wal`` or ``-journal`` next to ``path`` (old ciphertext may be in them)."""
    out = []
    for suffix in ("-wal", "-journal"):
        log = Path(str(path) + suffix)
        with contextlib.suppress(OSError):
            if log.stat().st_size > 0:
                out.append(log.name)
    return out


def _has_log(path: Path) -> bool:
    return bool(_logs_beside(path))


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


def _readonly_uri(path: Path, *, immutable: bool = False) -> str:
    """A SQLite read-only URI that survives ``#``, ``?`` and ``%`` in the path."""
    uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro" + ("&immutable=1" if immutable else "")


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
    logs = [Path(str(path) + s) for s in ("-wal", "-shm", "-journal") if Path(str(path) + s).exists()]
    if not logs:
        conn = sqlite3.connect(_readonly_uri(path, immutable=True), uri=True)
        try:
            yield conn
        finally:
            conn.close()
        return
    work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(work_root, 0o700)
    tmp = Path(tempfile.mkdtemp(prefix=f"inspect-{os.getpid()}-", dir=work_root))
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


def _looks_like_backup(path: Path, root: Path) -> bool:
    """A file name that may hold a backup even when its header cannot be read."""
    return (path.suffix in (".db", ".sqlite", ".sqlite3") or WORK_MARK in path.name
            or sidecar_of(path) is not None or _inside_backups(path, root))


def _backup_like_link(path: Path, root: Path) -> bool:
    """A symlink whose name or place may hide backups (a broken ``backups/`` link counts)."""
    name = path.name.lower()
    return (name in ("backups", RESTORE_DIRNAME, SCAN_DIRNAME) or "backup" in name
            or _looks_like_backup(path, root))


def _candidates(root: Path, live: set[tuple[int, int]]
                ) -> tuple[list[tuple[Path, bool]], list[tuple[Path, str]], list[tuple[Path, str]]]:
    """Files to inspect, unreadable names, and ``.kompany-restore`` / ``.login-scan`` folders met on the way."""
    found: list[tuple[Path, bool]] = []
    unseen: list[tuple[Path, str]] = []
    special: list[tuple[Path, str]] = []

    def onerror(exc) -> None:
        where = Path(str(getattr(exc, "filename", "") or root))
        unseen.append((where, f"the folder could not be read ({type(exc).__name__})"))

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
        for name in sorted(dirs):
            p = Path(folder) / name
            if name in (RESTORE_DIRNAME, SCAN_DIRNAME):
                if p.is_symlink():
                    unseen.append((p, "it is a symbolic link; not followed (not seen)"))
                else:
                    special.append((p, "restore" if name == RESTORE_DIRNAME else "scan"))
                continue
            if p.is_symlink() and _backup_like_link(p, root):
                unseen.append((p, "it is a symbolic link; not followed (not seen)"))
        dirs[:] = sorted(d for d in dirs if d not in (RESTORE_DIRNAME, SCAN_DIRNAME))
        for name in sorted(files):
            if name in SKIP_NAMES or name.endswith(LOG_SUFFIXES) or ".tmp-" in name:
                continue
            p = Path(folder) / name
            expected = (WORK_MARK in name or sidecar_of(p) is not None
                        or (p.suffix == ".db" and _inside_backups(p, root)))
            try:
                st = os.lstat(p)
            except OSError as exc:
                if _looks_like_backup(p, root):
                    unseen.append((p, f"the file could not be read ({type(exc).__name__})"))
                continue
            if stat.S_ISLNK(st.st_mode):
                if _backup_like_link(p, root):
                    unseen.append((p, "it is a symbolic link; not followed (not seen)"))
                continue
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) in live:
                continue
            try:
                with open(p, "rb") as fh:
                    head = fh.read(16)
            except OSError as exc:
                if _looks_like_backup(p, root):
                    unseen.append((p, f"the file could not be read ({type(exc).__name__})"))
                continue
            if head == SQLITE_HEADER:
                found.append((p, True))
            elif expected:
                found.append((p, False))   # sidecar-backed or backups/*.db with a bad/short header: damaged
    return found, unseen, special


def find_backups(data_dir: Path, also: list[Path] = ()) -> list[BackupFile]:
    """Every local backup with a vault and the key that opens it; reads only.

    Raises :class:`kompany.state.vault_keyring.KeyringError` when the key ring
    cannot be read: without it no backup can be told apart.
    """
    data_dir = Path(data_dir)
    ring = kr.load_keyring(data_dir) or {"keys": []}
    own = _live_identities(data_dir)
    live = own | _registered_live_identities()
    seen: set[tuple[int, int]] = set()
    out: list[BackupFile] = []
    # A bundle check folder left beside the target by a killed import (S5-4).
    for left in sorted(data_dir.parent.glob(".kompany-import-check-*")):
        if left.is_dir():
            out.append(BackupFile(left, None, None, problem="leftover",
                                  why="a bundle check folder left by an interrupted import"))
    roots = [data_dir, *[Path(a) for a in also]]
    for index, root in enumerate(roots):
        if not root.is_dir():
            out.append(BackupFile(root, None, None, problem="unseen",
                                  why="the folder is not there or cannot be read"))
            continue
        scanned_backups = data_dir if index == 0 else None   # also roots may hold a live folder under backups/
        candidates, unseen, special = _candidates(root, own)
        # Every .login-scan and .kompany-restore met in the walk is cleaned; copies still in use are named.
        clean = index == 0   # only this data folder's own leftovers are removed; --also ones are only listed
        for where, kind in special:
            if kind == "restore":
                out += [BackupFile(p, None, None, problem="leftover", why="a copy of a restore check")
                        for p in _remove_stale_inspect_copies(where, clean=clean)]
            else:
                out += [BackupFile(p, None, None, problem="leftover", why="a private copy of a login scan")
                        for p in _remove_stale_scan_copies(where, clean=clean)]
        for path, why in unseen:
            out.append(BackupFile(path, None, None, problem="unseen", why=why))
        for path, header_ok in candidates:
            try:
                st = os.stat(path)
            except OSError as exc:
                out.append(BackupFile(path, None, None, problem="unseen",
                                      why=f"the file could not be read ({type(exc).__name__})"))
                continue
            if (st.st_dev, st.st_ino) in seen:
                continue
            seen.add((st.st_dev, st.st_ino))
            if (st.st_dev, st.st_ino) in own:
                continue   # this folder's own live database
            if WORK_MARK in path.name:   # a work file of a cut-off conversion: never a live database
                item = (_describe(path, ring, data_dir / RESTORE_DIRNAME) if header_ok
                        else BackupFile(path, None, None, problem="damaged", logs_beside=_logs_beside(path)))
                if item is not None:
                    item.problem = "leftover"
                    item.leftover_of = path.with_name(path.name.split(WORK_MARK, 1)[0])
                    out.append(item)
                continue
            why = live_reason(path, live, data_dir=scanned_backups)
            if why is not None:   # never opened, converted or deleted; listed apart for a person
                if why.startswith("doubt: "):
                    out.append(BackupFile(path, None, None, problem="maybe-live", why=why[len("doubt: "):]))
                else:
                    out.append(BackupFile(path, None, None, problem="other-data-folder",
                                          why=f"another data folder ({why}); run the flow there on its own"))
                continue
            if not header_ok:
                out.append(BackupFile(path, None, None, problem="damaged", logs_beside=_logs_beside(path)))
                continue
            item = _describe(path, ring, data_dir / RESTORE_DIRNAME)
            if item is not None:
                out.append(item)
    return out


def _remove_stale_inspect_copies(work_root: Path, *, clean: bool = True) -> list[Path]:
    """Inspection copies left by a killed program (``inspect-<pid>-*`` of a pid that no longer runs, or of the
    old form without a pid) are removed only when ``clean``; others are listed. Returns the copies that stay."""
    if not work_root.is_dir():
        return []
    entries = sorted(work_root.glob("inspect-*"))
    if not clean:
        return entries
    stays, removed = [], False
    for left in entries:
        if left.is_symlink():
            stays.append(left)
            continue
        if not left.is_dir():
            with contextlib.suppress(OSError):
                left.unlink()
                removed = True
            continue
        part = left.name.split("-")[1] if left.name.count("-") >= 2 else ""
        if part.isdigit():
            pid = int(part)
            if pid == os.getpid():
                stays.append(left)
                continue
            try:
                os.kill(pid, 0)
                stays.append(left)
                continue   # still running: its own copy
            except ProcessLookupError:
                pass
            except PermissionError:
                stays.append(left)
                continue
        shutil.rmtree(left, ignore_errors=True)
        removed = True
        if left.exists():
            stays.append(left)
    if removed:
        kr._fsync_folder(work_root)
    return stays


def _remove_stale_scan_copies(root: Path, *, clean: bool = True) -> list[Path]:
    """Copies of another workspace's database that a killed login scan left (CISO 7.7, point 7).

    A running scan holds an exclusive ``flock`` on ``lock`` in its folder: such a copy stays. A folder
    without a lock file stays too while it is younger than an hour (a scan of this moment). Only names a
    scan itself makes (``kompany-login-scan-*``) are removed; anything else in ``.login-scan`` is only
    listed, never deleted. With ``clean=False`` (an ``--also`` folder) nothing is deleted, all entries
    are listed. Returns the copies that stay.
    """
    import fcntl
    import time

    if not root.is_dir():
        return []
    if not clean:
        return sorted(root.iterdir())
    stay, removed = [], False
    for left in sorted(root.iterdir()):
        if left.is_symlink() or not left.name.startswith(SCAN_PREFIX):
            stay.append(left)
            continue
        if not left.is_dir():
            with contextlib.suppress(OSError):
                if time.time() - left.stat().st_mtime > 3600:
                    left.unlink()
                    removed = True
                else:
                    stay.append(left)
            continue
        fd = None
        try:
            fd = os.open(str(left / "lock"), os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            with contextlib.suppress(OSError):
                if time.time() - left.stat().st_mtime <= 3600:
                    stay.append(left)
                    continue
        except OSError:
            stay.append(left)
            if fd is not None:
                os.close(fd)
            continue
        shutil.rmtree(left, ignore_errors=True)
        removed = True
        if fd is not None:
            os.close(fd)
        if left.exists():
            stay.append(left)
    if removed:
        kr._fsync_folder(root)
    return stay


# -- live databases are never touched (review F8) ----------------------------------------

DATA_FOLDER_FILES = (".kompany.lock", kr.KEY_FILENAME, kr.KEYRING_FILENAME, ".vault-rotation.json",
                     "config.yaml", ".kompany-restore-pending.json")


def _inside_backups(path: Path, data_dir: Path | None = None) -> bool:
    """True when ``path`` lies under the ``backups/`` folder of its scanned data folder.

    Never judged by any directory named ``backups`` in the absolute path: a live data
    folder may itself live under one (e.g. ``/mnt/backups/company/kompany.db``).
    """
    path = Path(os.path.abspath(path))
    if data_dir is not None:
        root = Path(os.path.abspath(data_dir))
        try:
            rel = path.relative_to(root)
        except ValueError:
            return False
        return len(rel.parts) > 1 and rel.parts[0] == "backups"
    for ancestor in (path.parent, *path.parent.parents):
        if any((ancestor / name).exists() for name in DATA_FOLDER_FILES):
            try:
                rel = path.relative_to(ancestor)
            except ValueError:
                return False
            return len(rel.parts) > 1 and rel.parts[0] == "backups"
    if path.name == "kompany.db":
        return False   # without a known data folder, a file named kompany.db is judged live
    return any(part.name == "backups" for part in path.parents)


def _other_folder(folder: Path) -> Path:
    """A registered folder's own data folder from its ``config.yaml``, ignoring this process's override."""
    config = Path(folder) / "config.yaml"
    try:
        import yaml

        data = yaml.safe_load(config.read_text()) if config.is_file() else None
    except Exception:  # noqa: BLE001 - an unreadable config: the folder itself
        data = None
    if isinstance(data, dict) and data.get("data_dir"):
        return Path(str(data["data_dir"])).expanduser()
    return Path(folder)


def _registered_live_identities() -> set[tuple[int, int]]:
    """Device and inode of the database files of every registered workspace (its own folder and the
    folder its own config.yaml names, never this process's ``KOMPANY_DATA_DIR`` override)."""
    out: set[tuple[int, int]] = set()
    try:
        from kompany.config.workspaces import load_registry

        entries = list(load_registry()["workspaces"].values())
    except Exception:  # noqa: BLE001 - no list: the other rules still hold
        return out
    folders = []
    for entry in entries:
        try:
            folder = Path(str(entry["data_dir"])).expanduser()
        except Exception:  # noqa: BLE001
            continue
        folders.append(folder)
        try:
            folders.append(_other_folder(folder))
        except Exception:  # noqa: BLE001 - its own folder is still known
            pass
    for folder in folders:
        out |= _live_identities(folder)
    return out


def _in_copy_folder(path: Path) -> bool:
    """``backups/raw-*/`` or ``backups/corrupt-*/``: copies made before a restore, not live."""
    parent = path.parent
    return parent.parent.name == "backups" and parent.name.startswith(("raw-", "corrupt-"))


def _locked_by_someone(path: Path) -> bool | None:
    """Does another process hold a lock on ``path`` (whole file)? ``None``: cannot tell. Never takes a lock."""
    import fcntl
    import struct
    import sys

    if not sys.platform.startswith("linux"):
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return None
    try:
        probe = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
        answer = fcntl.fcntl(fd, fcntl.F_GETLK, probe)
        return struct.unpack("hhqqi4x", answer)[0] != fcntl.F_UNLCK
    except OSError:
        return None
    finally:
        os.close(fd)


def live_reason(path: Path, live: set[tuple[int, int]] | None = None, *,
                data_dir: Path | None = None) -> str | None:
    """Why ``path`` is (or may be) a live database; ``None`` when it is a backup.

    Sure: a registered workspace's database (by device and inode), or a file next to data folder files.
    ``"doubt: …"``: named like a live database outside the scanned folder's ``backups/``, a ``-shm``
    beside a file that is not a known backup or leftover, or a lock held.
    """
    path = Path(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if path.name.endswith(suffix):   # a log file: judged by its database
            base = path.with_name(path.name[:-len(suffix)])
            return live_reason(base, live, data_dir=data_dir) if base.exists() else (
                "doubt: a log file without its database" if base.name == "kompany.db" else None)
    if live is None:
        live = _registered_live_identities()
    try:
        st = os.stat(path)
    except OSError:
        return None
    if (st.st_dev, st.st_ino) in live:
        return "the database of a registered workspace"
    if _in_copy_folder(path):
        return None
    in_backups = _inside_backups(path, data_dir)
    beside = [n for n in DATA_FOLDER_FILES if (path.parent / n).exists()]
    if beside and path.name == "kompany.db":
        return f"it lies next to the files of a data folder ({', '.join(beside)})"
    known_copy = in_backups or WORK_MARK in path.name or sidecar_of(path) is not None
    shm = Path(str(path) + "-shm")
    wal = Path(str(path) + "-wal")
    if not known_copy and shm.exists() and not wal.exists():
        return "doubt: a -shm file beside it: a program may have it open"
    for p in (path, Path(str(path) + "-wal")):
        if p.exists():
            held = _locked_by_someone(p)
            if held:
                return f"doubt: a program holds a lock on {p.name}"
    if path.name == "kompany.db" and not in_backups:
        return "doubt: it is named like a live database and is not in a backups folder"
    return None


def _refuse_live(path: Path) -> None:
    why = live_reason(path)
    if why is not None:
        raise BackupRekeyRefused(f"{path} may be a live database ({why.removeprefix('doubt: ')}); it is never "
                                 "converted or deleted here. A person must look at it. Nothing was changed")


def _describe(path: Path, ring: dict, work_root: Path) -> BackupFile | None:
    """Tell the key by decrypting every row; a recorded fingerprint is only a hint (CISO 7.3, B3-1)."""
    logs = _logs_beside(path)
    if Path(work_root).is_symlink() and any(Path(str(path) + s).exists() for s in LOG_SUFFIXES):
        return BackupFile(path, None, None, problem="unseen", logs_beside=logs,
                          why="the .kompany-restore folder is a symbolic link; it is not entered (not seen)")
    try:
        with _opened(path, work_root) as conn:
            if not _has_vault(conn):
                return None
            recorded = kr.db_fingerprint(conn)
            rows = _rows(conn)
    except sqlite3.DatabaseError:
        # A damaged SQLite file: it may hold the old key's rows, so it is listed for a person.
        return BackupFile(path, None, None, problem="damaged", logs_beside=logs)
    recorded_in = "database" if recorded else None
    if not recorded:
        meta = None
        with contextlib.suppress(OSError, ValueError):
            meta = _sidecar_meta(path)
        recorded = (meta or {}).get("vault_key_fingerprint") or None
        recorded_in = "sidecar" if recorded else None
    known = kr.find(ring, recorded) if recorded else None
    base = {"recorded": recorded, "recorded_in": recorded_in, "logs_beside": logs, "rows": len(rows)}
    if not rows:
        if recorded:   # nothing to decrypt: the fingerprint is all there is
            return BackupFile(path, recorded, kr.key_id(recorded) if known else None,
                              problem=None if known else "no-known-key", **base)
        return BackupFile(path, None, "no-vault", **base)
    usable = kr.usable(ring)
    if known is not None and known.get("key"):   # the hint first, then every other key
        usable = [known] + [e for e in usable if e["fingerprint"] != known["fingerprint"]]
    for e in usable:
        if _digests(rows, e["key"]) is not None:
            return BackupFile(path, e["fingerprint"], kr.key_id(e["fingerprint"]),
                              keys_in_rows=[kr.key_id(e["fingerprint"])], **base)
    in_rows = [e for e in usable if any(_opens_one(e["key"], value) for _, value in rows)]
    base["keys_in_rows"] = [kr.key_id(e["fingerprint"]) for e in in_rows]
    opened_somehow = [any(_opens_one(e["key"], value) for e in in_rows) for _, value in rows]
    if usable and all(opened_somehow):
        problem = "mixed"
    elif known is not None and known["status"] == "retired":
        problem = "retired-key"
    elif usable and any(opened_somehow):
        problem = "mixed"
    else:
        problem = "no-known-key"
    return BackupFile(path, None, None, problem=problem, **base)


def _opens_one(key: str, value) -> bool:
    token = _token(value)
    if token is None:
        return False
    try:
        _fernet(key).decrypt(token)
    except (InvalidToken, ValueError, TypeError):
        return False
    return True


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
    conn = sqlite3.connect(_readonly_uri(out), uri=True)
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
    _refuse_live(path)
    _remove_leftovers(path)   # work files of an earlier, killed run of this backup (L6a)
    if _has_log(path):
        raise BackupRekeyRefused(f"{path.name} has a non-empty log file next to it (-wal or -journal; old ciphertext may be in it); it is not converted on its own. "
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
    noted = noted or {}
    old, new = noted.get("old_sha256"), noted.get("new_sha256")
    if not path.is_file():
        raise BackupChanged(f"{path} is not there any more; nothing was changed")
    now = sha256_of(path)
    if not old and not new:
        # L6a: cut off before the note. The original is only replaced after the note, so it was not
        # replaced; only its sidecar can tell whether someone else changed it.
        recorded = (_sidecar_meta(path) or {}).get("sha256")
        if recorded and recorded != now:
            raise BackupChanged(f"{path.name} does not match the checksum in its sidecar; nothing was changed")
        _remove_leftovers(path)
        return "again"
    if now == old:
        _remove_leftovers(path)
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


def _remove_leftovers(path: Path) -> None:
    """Remove the work files of an earlier, cut-off re-encryption of ``path`` (they hold the old key's rows)."""
    removed = False
    for left in path.parent.glob(f"{glob_escape(path.name)}{WORK_MARK}*"):
        for p in (left, *(Path(str(left) + s) for s in LOG_SUFFIXES)):
            if p.exists():
                _unlink_quiet(p)
                removed = True
    if removed:
        kr._fsync_folder(path.parent)


def _file_fingerprint(path: Path) -> str | None:
    conn = sqlite3.connect(_readonly_uri(path, immutable=True), uri=True)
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
    _refuse_live(path)
    _unlink_quiet(path, *(Path(str(path) + s) for s in LOG_SUFFIXES))
    _remove_leftovers(path)
    kr._fsync_folder(path.parent)
    if side is not None:
        _unlink_quiet(side)
        kr._fsync_folder(path.parent)
    if path.exists() or path.is_symlink() or (side is not None and side.exists()):
        raise BackupRekeyRefused(f"{path} is still there after deleting; it was not recorded as deleted")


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
    _refuse_live(path)
    if _has_log(path):
        raise BackupRekeyRefused(f"{path.name} has a non-empty log file next to it (-wal or -journal); refusing to convert it. "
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
