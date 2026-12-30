"""Rotate the vault key together with the key stored on this machine.

The engine reads its vault key at start from ``KOMPANY_VAULT_KEY``, then
``<data_dir>/.vault-master.key``, then the system keychain
(:mod:`kompany.state.vault_keys`). Rotating the key re-encrypts the vault
rows in the database and must change the stored key in the same step, in an
order where a failure or a crash at any point leaves a key on disk that opens
the vault.

Files next to the key file while a rotation is under way:

``.vault-master.key.new``
    The new key, written (0600, fsync) before the database changes.
``.vault-master.key.old``
    A copy of the current key, written before anything else changes, so the
    old key survives even when it lived only in the keychain.
``.vault-master.key.previous``
    The key before the last finished rotation; kept for backups that were
    made under it, and safe to delete when they are no longer needed.
``.vault-master.key.lock``
    ``flock`` target that orders rotations and engine starts across
    processes.

Order of a rotation (all under the lock):

1. write ``.old`` (current key) and ``.new`` (new key);
2. if the keychain holds the current key, write the new key there and read it
   back; on failure put the old key back and stop;
3. re-encrypt the vault, store the new key's fingerprint and the audit row in
   one database transaction;
4. ``os.replace`` ``.new`` over the key file, ``.old`` over ``.previous``.

A failure before step 3 commits undoes steps 1 and 2. A failure in step 4
re-encrypts the vault back to the old key. A crash at any point leaves
``.new`` behind; the next start calls :func:`finish_unfinished_rotation`,
which looks at which key opens the database and either finishes the rotation
or undoes it, before the key is read.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import stat
from pathlib import Path
from typing import Iterator

from cryptography.fernet import Fernet, InvalidToken

from kompany.state.vault_keys import (
    VAULT_KEY_FILENAME,
    get_vault_key_from_keychain,
    set_vault_key_in_keychain,
)

log = logging.getLogger(__name__)

FINGERPRINT_CONFIG_KEY = "vault_key_fingerprint"
_FINGERPRINT_TEXT = b"kompany vault key fingerprint v1"

NEW_SUFFIX = ".new"
OLD_SUFFIX = ".old"
PREVIOUS_SUFFIX = ".previous"
LOCK_SUFFIX = ".lock"

#: Every file name this module may leave in the data folder, besides the key.
KEY_SIDE_FILENAMES = frozenset(
    VAULT_KEY_FILENAME + suffix for suffix in (NEW_SUFFIX, OLD_SUFFIX, PREVIOUS_SUFFIX, LOCK_SUFFIX)
)


class KeyPaths:
    """The key file and its side files in one data folder."""

    def __init__(self, data_dir: Path | str):
        folder = Path(data_dir).expanduser()
        self.folder = folder
        self.key = folder / VAULT_KEY_FILENAME
        self.new = folder / (VAULT_KEY_FILENAME + NEW_SUFFIX)
        self.old = folder / (VAULT_KEY_FILENAME + OLD_SUFFIX)
        self.previous = folder / (VAULT_KEY_FILENAME + PREVIOUS_SUFFIX)
        self.lock = folder / (VAULT_KEY_FILENAME + LOCK_SUFFIX)


def key_fingerprint(vault_key: str) -> str:
    """HMAC of a fixed text with the key: tells keys apart, never reveals one."""
    return hmac.new(vault_key.encode("utf-8"), _FINGERPRINT_TEXT, hashlib.sha256).hexdigest()


def is_valid_key(vault_key: str | None) -> bool:
    if not vault_key:
        return False
    try:
        Fernet(vault_key.encode("utf-8"))
    except Exception:  # noqa: BLE001 — any parse failure means not a key
        return False
    return True


@contextlib.contextmanager
def key_file_lock(data_dir: Path | str) -> Iterator[None]:
    """Hold ``flock`` on the folder's key lock file (other processes wait).

    Each call opens its own file, so two threads of one process also wait for
    each other. Where ``flock`` does not exist (Windows) or the lock file
    cannot be made, the block runs without it.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover — not on the supported systems
        yield
        return
    paths = KeyPaths(data_dir)
    try:
        paths.folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(paths.lock), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        log.warning("Could not open the vault key lock file; going on without it")
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def read_key_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def write_key_file(path: Path, vault_key: str) -> None:
    """Write a key to ``path`` (0600) and fsync it. Raises on any error."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        data = vault_key.encode("utf-8")
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def replace_file(source: Path, target: Path) -> None:
    """``os.replace`` then fsync the folder, so the rename is on disk."""
    os.replace(source, target)
    fsync_folder(target.parent)


def fsync_folder(folder: Path) -> None:
    try:
        fd = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:  # some file systems cannot fsync a folder
        pass
    finally:
        os.close(fd)


def remove_file(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def stored_fingerprint(db) -> str | None:
    row = db.execute(
        "SELECT value FROM company_config WHERE key = ?", (FINGERPRINT_CONFIG_KEY,)
    ).fetchone()
    return row["value"] if row else None


def store_fingerprint(db, vault_key: str) -> None:
    db.execute(
        """INSERT INTO company_config (key, value, updated_at)
           VALUES (?, ?, datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             value = excluded.value,
             updated_at = datetime('now')""",
        (FINGERPRINT_CONFIG_KEY, key_fingerprint(vault_key)),
    )


def key_opens_data(db, vault_key: str | None) -> bool | None:
    """Does ``vault_key`` open this database's vault?

    ``True`` or ``False`` when the vault has rows (every row must decrypt) or
    a stored fingerprint; ``None`` when nothing tells.
    """
    if not is_valid_key(vault_key):
        return False
    rows = db.execute("SELECT ciphertext FROM credential_vault").fetchall()
    if rows:
        fernet = Fernet(vault_key.encode("utf-8"))
        try:
            for row in rows:
                fernet.decrypt(row["ciphertext"].encode("utf-8"))
        except (InvalidToken, ValueError, TypeError):
            return False
        return True
    fingerprint = stored_fingerprint(db)
    if fingerprint:
        return hmac.compare_digest(fingerprint, key_fingerprint(vault_key))
    return None


def finish_unfinished_rotation(
    data_dir: Path | str,
    db,
    *,
    keychain_service: str,
    keychain_account: str,
) -> str | None:
    """Finish or undo a rotation that was cut off; call before reading the key.

    Returns ``"finished"``, ``"undone"``, ``"unresolved"`` or ``None`` when no
    rotation was left. Takes the key lock, so it also waits for a rotation
    that runs right now in another process. Never deletes a key that might
    still be the only one opening the vault.
    """
    paths = KeyPaths(data_dir)
    if not paths.new.exists() and not paths.old.exists():
        return None
    with key_file_lock(data_dir):
        if not paths.new.exists() and not paths.old.exists():
            return None
        new_key = read_key_file(paths.new)
        old_key = read_key_file(paths.old) or read_key_file(paths.key)
        new_opens = key_opens_data(db, new_key)
        old_opens = key_opens_data(db, old_key) if old_key else None
        keychain = get_vault_key_from_keychain(keychain_service, keychain_account)
        if new_opens is True:
            replace_file(paths.new, paths.key)
            if paths.old.exists():
                replace_file(paths.old, paths.previous)
            if keychain is not None and keychain != new_key and (old_key is None or keychain == old_key):
                if not set_vault_key_in_keychain(new_key, keychain_service, keychain_account):
                    log.error("A cut-off vault key rotation was finished, but the keychain entry "
                              "still holds the old key; the key file holds the new one")
            log.warning("A vault key rotation that was cut off has been finished")
            return "finished"
        if new_key is None and old_opens is False:
            # Cut off after the key file was replaced: only .old is left.
            current = read_key_file(paths.key)
            if current and key_opens_data(db, current) is True:
                replace_file(paths.old, paths.previous)
                log.warning("A vault key rotation that was cut off has been finished")
                return "finished"
        if new_opens is False and old_opens is False:
            log.error("A vault key rotation was cut off and neither the new nor the old key opens "
                      "the vault; %s and %s are left as they are", paths.new.name, paths.old.name)
            return "unresolved"
        # The database still uses the old key (or holds nothing encrypted).
        if old_key:
            current = read_key_file(paths.key)
            if current is not None and current != old_key:
                write_key_file(paths.new, old_key)  # reuse .new as the temporary file
                replace_file(paths.new, paths.key)
            if keychain is not None and keychain == new_key:
                if not set_vault_key_in_keychain(old_key, keychain_service, keychain_account):
                    log.error("A cut-off vault key rotation was undone, but the keychain entry "
                              "still holds the new key; %s is kept for the next start", paths.new.name)
                    if not paths.new.exists() and new_key:
                        write_key_file(paths.new, new_key)
                    return "unresolved"
        remove_file(paths.new)
        remove_file(paths.old)
        log.warning("A vault key rotation that was cut off has been undone; the old key stays in use")
        return "undone"
