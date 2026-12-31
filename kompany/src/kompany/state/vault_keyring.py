"""The key ring: every vault key that was ever live in this data folder.

``<data_dir>/.vault-keyring.json`` (0600, owner only) is the authority;
``.vault-master.key`` is a copy of the ``current`` key that 0.1.40 can read,
and is never deleted. The database records the fingerprint of the key that
encrypts its vault (``company_config.vault_key_fingerprint``): the data
decides which key is right (``core/vault_start.py``).

Each entry is complete: the key, its fingerprint, when it was added, where
it came from, and its status:

``current``   in use (exactly one);
``previous``  replaced in a routine rotation, kept for older backups;
``retiring``  compromised, until the compromised flow has finished;
``retired``   withdrawn: the key itself is deleted, only fingerprint and time stay.

Writing: every key is checked, the file is written to a new temporary file
(0600 from its creation), fsync, read back and compared, ``os.replace``,
fsync of the folder. After a power cut it is either the previous or the new
file. Reading: a file that is not 0600 or not owned by this user, or that
breaks the rules below, is refused with what to do; it is never tightened
or repaired on its own.

Rules: exactly one ``current``; fingerprints unique; ``current``,
``previous`` and ``retiring`` hold a key matching their fingerprint;
``retired`` holds no key. Never in backups, exports, logs or audit rows.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet

from kompany.state.vault_check import key_fingerprint

KEYRING_FILENAME = ".vault-keyring.json"
KEY_FILENAME = ".vault-master.key"
FINGERPRINT_KEY = "vault_key_fingerprint"
STATUSES = ("current", "previous", "retiring", "retired")
VERSION = 1


class KeyringError(RuntimeError):
    """The key ring cannot be used; ``kind``: permissions, corrupt or rules."""

    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind


def key_id(fingerprint: str) -> str:
    """The short name shown to people: the first 8 characters of the fingerprint."""
    return str(fingerprint)[:8]


def is_valid_key(key) -> bool:
    if not isinstance(key, str) or not key:
        return False
    try:
        Fernet(key.encode("utf-8"))
    except (ValueError, TypeError):
        return False
    return True


def now() -> str:
    return datetime.now(UTC).isoformat()


def keyring_path(data_dir: Path) -> Path:
    return Path(data_dir) / KEYRING_FILENAME


def key_file_path(data_dir: Path) -> Path:
    return Path(data_dir) / KEY_FILENAME


def sqlite_uri(path, params: str = "mode=ro") -> str:
    """A read-only SQLite URI for ``path`` with spaces, ``#``, ``?`` or ``%`` in its name escaped."""
    return Path(path).resolve().as_uri() + "?" + params


# -- rules ------------------------------------------------------------------------------

def problems(ring: dict) -> list[str]:
    """Every way ``ring`` breaks the rules (empty when it is sound)."""
    out = []
    if not isinstance(ring, dict) or ring.get("version") != VERSION or not isinstance(ring.get("keys"), list):
        return ["the file does not have the shape of a key ring"]
    seen = set()
    currents = 0
    for i, entry in enumerate(ring["keys"]):
        if not isinstance(entry, dict):
            out.append(f"entry {i} is not an object")
            continue
        status, fp, key = entry.get("status"), entry.get("fingerprint"), entry.get("key")
        if status not in STATUSES:
            out.append(f"entry {i} has an unknown status")
        if not isinstance(fp, str) or len(fp) != 64:
            out.append(f"entry {i} has no full fingerprint")
            continue
        if fp in seen:
            out.append(f"key {key_id(fp)} appears twice")
        seen.add(fp)
        if status == "current":
            currents += 1
        if status == "retired":
            if key:
                out.append(f"key {key_id(fp)} is retired but still holds its key")
        else:
            if not is_valid_key(key):
                out.append(f"key {key_id(fp)} holds no valid key")
            elif key_fingerprint(key) != fp:
                out.append(f"key {key_id(fp)} does not match its fingerprint")
    if currents != 1:
        out.append(f"there must be exactly one current key, there are {currents}")
    saved = ring.get("saved_files", [])
    if not isinstance(saved, list) or not all(isinstance(f, dict) and isinstance(f.get("path"), str)
                                              for f in saved):
        out.append("the list of saved key files has a wrong shape")
    return out


def new_ring(key: str, source: str) -> dict:
    return {"version": VERSION, "keys": [entry(key, source, "current")], "saved_files": []}


def entry(key: str, source: str, status: str) -> dict:
    return {"key": key, "fingerprint": key_fingerprint(key), "created_at": now(), "source": source,
            "status": status}


def find(ring: dict, fingerprint: str) -> dict | None:
    for e in ring["keys"]:
        if e["fingerprint"] == fingerprint:
            return e
    return None


def current(ring: dict) -> dict:
    return next(e for e in ring["keys"] if e["status"] == "current")


def usable(ring: dict) -> list[dict]:
    """Entries that still hold their key (current, previous, retiring)."""
    return [e for e in ring["keys"] if e["status"] != "retired" and e.get("key")]


# -- files ------------------------------------------------------------------------------

def _fsync_folder(folder: Path) -> None:
    try:
        fd = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_private_atomic(path: Path, data: bytes) -> None:
    """New temporary file (0600 from creation), fsync, read back, ``os.replace``, fsync folder."""
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if tmp.read_bytes() != data:
        raise OSError(f"{tmp.name} did not read back as written")
    os.replace(tmp, path)
    _fsync_folder(path.parent)


def check_private(path: Path) -> None:
    st = os.stat(path)
    if stat.S_IMODE(st.st_mode) != 0o600 or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise KeyringError(
            "permissions",
            f"{path} must be readable only by its owner (0600) and owned by this user; it is "
            f"{oct(stat.S_IMODE(st.st_mode))[2:]} and belongs to user {st.st_uid}. Fix it with "
            f"`chmod 600 {path}` (and `chown` if needed); Kompany does not change it on its own")


def load_keyring(data_dir: Path) -> dict | None:
    """The key ring, ``None`` when there is none; raises :class:`KeyringError` when it cannot be used."""
    path = keyring_path(data_dir)
    if not path.exists():
        return None
    check_private(path)
    try:
        ring = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise KeyringError("corrupt", f"the key ring {path} cannot be read ({type(exc).__name__}); run "
                                      "`kompany vault repair`") from exc
    found = problems(ring)
    if found:
        raise KeyringError("rules", f"the key ring {path} breaks its rules ({'; '.join(found)}); run "
                                    "`kompany vault repair`")
    ring.setdefault("saved_files", [])
    return ring


def save_keyring(data_dir: Path, ring: dict) -> None:
    found = problems(ring)
    if found:
        raise KeyringError("rules", "refusing to write a key ring that breaks its rules: " + "; ".join(found))
    write_private_atomic(keyring_path(data_dir), (json.dumps(ring, indent=2) + "\n").encode("utf-8"))


def read_key_file(data_dir: Path) -> str | None:
    """The key file's content (stripped), ``None`` when there is none."""
    path = key_file_path(data_dir)
    try:
        return path.read_text().strip() or ""
    except FileNotFoundError:
        return None


def write_key_file(data_dir: Path, key: str) -> None:
    """Make ``.vault-master.key`` hold ``key``; an invalid old content is kept aside, never lost.

    A usable old key that is in no entry of the key ring on disk is never
    overwritten: :class:`KeyringError` (``kind="key-file"``). Callers use
    :func:`set_key_file`, which puts such a key into the ring first.
    """
    path = key_file_path(data_dir)
    old = read_key_file(data_dir)
    if old and old != key and is_valid_key(old):
        ring = load_keyring(data_dir)
        if ring is None or find(ring, key_fingerprint(old)) is None:
            raise KeyringError("key-file", f"{path} holds a usable key ({key_id(key_fingerprint(old))}) that is not "
                                           "in the key ring; it is not overwritten")
    if old and not is_valid_key(old):
        aside = path.with_name(f"{path.name}.replaced-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%f')}")
        write_private_atomic(aside, old.encode("utf-8"))
    write_private_atomic(path, key.encode("utf-8"))
    if read_key_file(data_dir) != key:
        raise OSError(f"{path.name} did not read back as written")


def set_key_file(data_dir: Path, key: str) -> bool:
    """The only way the key file is changed: a usable old key goes into the ring first, then the file.

    The old key is added as ``previous`` (source ``key file``) unless the ring
    already has its fingerprint (in any status: a retired key is not taken
    back). Needs a key ring on disk. Returns ``True`` when the ring was changed.
    """
    ring = load_keyring(data_dir)
    if ring is None:
        raise KeyringError("rules", "the key file is only changed when a key ring exists")
    old = read_key_file(data_dir)
    added = False
    if old and old != key and is_valid_key(old) and find(ring, key_fingerprint(old)) is None:
        ring["keys"].append(entry(old, "key file", "previous"))
        save_keyring(data_dir, ring)
        added = True
    write_key_file(data_dir, key)
    return added


# -- the database's fingerprint ---------------------------------------------------------

def no_such_table(exc: BaseException) -> bool:
    """Only a missing table means "nothing there yet"; every other database error goes out."""
    return isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc)


def db_fingerprint(conn) -> str | None:
    """The fingerprint recorded in the database (``conn``: sqlite3 connection or Database)."""
    try:
        row = conn.execute("SELECT value FROM company_config WHERE key = ?", (FINGERPRINT_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if no_such_table(exc):
            return None
        raise
    return row[0] if row else None


def write_db_fingerprint(conn, key: str) -> None:
    conn.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (FINGERPRINT_KEY, key_fingerprint(key)),
    )


def vault_rows(conn) -> int:
    try:
        return conn.execute("SELECT count(*) FROM credential_vault").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if no_such_table(exc):
            return 0
        raise
