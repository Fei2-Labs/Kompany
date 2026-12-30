"""Local SQLite snapshot backup and restore."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

RESTORE_COPY_PREFIX = "kompany.db.restore-"
#: Folder in the data folder for a restore's temporary copies (0700, files 0600).
RESTORE_DIRNAME = ".kompany-restore"

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    text = (text or "").lower().strip()
    text = _SLUG_RE.sub("-", text).strip("-")
    return text or "manual"


class BackupManager:
    """Create, list, and restore SQLite snapshots of the live database."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.db_path = data_dir / "kompany.db"
        self.backups_dir = data_dir / "backups"
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        # Set by the engine: gives the fingerprint of the live vault key (or
        # None), recorded in every sidecar so a restore can tell keys apart.
        self.key_fingerprint = None

    def create_backup(self, label: str = "manual", kind: str = "manual",
                      source: sqlite3.Connection | None = None) -> dict:
        """Create a snapshot of the live database. Returns metadata dict.

        ``source``: an open connection to the live database to copy from (a
        restore passes the connection that holds the database alone).
        """
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        slug = _slug(label)
        backup_id = f"{ts}-{slug}"
        target = self.backups_dir / f"{backup_id}.db"
        sidecar = self.backups_dir / f"{backup_id}.json"

        if target.exists() or sidecar.exists():
            # Never write over another backup that happens to have the same name.
            raise FileExistsError(f"a backup named {backup_id} already exists")
        if source is not None:
            dest = sqlite3.connect(str(target))
            try:
                source.backup(dest)
            finally:
                dest.close()
        elif self.db_path.exists():
            src = sqlite3.connect(str(self.db_path))
            try:
                dest = sqlite3.connect(str(target))
                try:
                    src.backup(dest)
                finally:
                    dest.close()
            finally:
                src.close()
        else:
            target.touch()

        meta = {
            "id": backup_id,
            "label": label,
            "kind": kind,
            "path": str(target),
            "size_bytes": target.stat().st_size,
            # Integrity (#44): restore refuses a snapshot whose bytes changed.
            "sha256": _sha256(target),
            "created_at": datetime.now(UTC).isoformat(),
        }
        fingerprint = self.key_fingerprint() if callable(self.key_fingerprint) else None
        if fingerprint:
            meta["vault_key_fingerprint"] = fingerprint
        sidecar.write_text(json.dumps(meta, indent=2))
        return meta

    def list_backups(self) -> list[dict]:
        """Return all backups newest first."""
        records: list[dict] = []
        for sidecar in self.backups_dir.glob("*.json"):
            try:
                meta = json.loads(sidecar.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            records.append(meta)
        records.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return records

    def get(self, backup_id: str) -> dict | None:
        sidecar = self.backups_dir / f"{backup_id}.json"
        if not sidecar.exists():
            return None
        try:
            return json.loads(sidecar.read_text())
        except (json.JSONDecodeError, OSError):
            return None

    def restore_backup(self, backup_id: str) -> dict:
        """Restore a backup over the live db.

        The caller is responsible for closing the live connection BEFORE
        calling this method and re-initializing dependent stores after.
        """
        meta = self.get(backup_id)
        if meta is None:
            raise FileNotFoundError(f"Backup '{backup_id}' not found")
        source = Path(meta["path"])
        if not source.exists():
            raise FileNotFoundError(f"Backup file missing: {source}")
        # Integrity gate (#44): bytes must match the recorded digest (legacy
        # sidecars without one are only structurally checked), and SQLite
        # itself must consider the file sound. Never overwrite a live db
        # with a snapshot that fails either test.
        verified = verify_backup(source, meta.get("sha256"))

        # Remove WAL/SHM sidecar files from previous live db so the restored
        # snapshot is the sole source of truth.
        for suffix in ("-wal", "-shm"):
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()

        shutil.copy2(source, self.db_path)
        return {
            "id": backup_id,
            "restored_from": str(source),
            "restored_at": datetime.now(UTC).isoformat(),
            "verified": verified,
        }


    # -- the atomic restore (core/engine_parts/ops.py) -------------------------

    def prepare_restore(self, backup_id: str) -> "PreparedRestore":
        """Copy a snapshot next to the live database and make it ready.

        The copy is checked (digest of the bytes, ``PRAGMA integrity_check``)
        and brought to the current schema; the caller may write into it.
        Nothing in the live database changes. Leftover copies of earlier,
        cut-off restores are left alone (they are removed at the next start).
        """
        from kompany.state.database import Database

        meta = self.get(backup_id)
        if meta is None:
            raise FileNotFoundError(f"Backup '{backup_id}' not found")
        source = Path(meta["path"])
        if not source.exists():
            raise FileNotFoundError(f"Backup file missing: {source}")
        log = source.with_name(source.name + "-wal")
        if log.exists() and log.stat().st_size > 0:
            raise BackupIntegrityError(
                f"backup {source.name} has a write-ahead log next to it, so the file alone is not the "
                "snapshot that was recorded; refusing to restore it. Nothing was changed"
            )
        work = self.data_dir / RESTORE_DIRNAME
        work.mkdir(mode=0o700, exist_ok=True)
        os.chmod(work, 0o700)
        # Leftovers of an earlier, cut-off restore are not touched here: the
        # first program that holds the folder alone at its start removes them.
        name = f"{RESTORE_COPY_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:12]}"
        copy = work / name
        prepared = PreparedRestore(copy)
        try:
            _copy_synced(source, copy)
            prepared.verified = verify_backup(copy, meta.get("sha256"))
            prepared.db = Database(work, filename=name, shared=False)
        except BaseException:
            prepared.discard()
            raise
        prepared.meta = meta
        return prepared

    @staticmethod
    def swap_in(prepared: "PreparedRestore", live: sqlite3.Connection, timeout: float = 30.0) -> None:
        """Replace the live database's content with the prepared copy, atomically.

        SQLite's online backup writes every page in one transaction of the
        live database: other connections (also other programs) wait for it
        and then see either all of the old or all of the new content; a
        crash in the middle leaves the old content. When the live database
        stays locked by another writer for ``timeout`` seconds, the backup is
        abandoned and nothing changes.
        """
        deadline = time.monotonic() + timeout

        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise TimeoutError("the live database stayed busy")

        prepared.db.conn.backup(live, pages=-1, progress=progress, sleep=0.05)


class PreparedRestore:
    """A checked, migrated copy of a snapshot, waiting to become live."""

    def __init__(self, path: Path):
        self.path = path
        self.db = None
        self.meta: dict = {}
        self.verified: dict = {}

    def discard(self) -> None:
        if self.db is not None:
            with contextlib.suppress(Exception):
                self.db.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            with contextlib.suppress(OSError):
                Path(str(self.path) + suffix).unlink()


def _copy_synced(source: Path, target: Path) -> None:
    """Copy into a new file that is 0600 from the moment it exists, then fsync."""
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
        dst.flush()
        os.fsync(dst.fileno())


class BackupUnderOtherKey(RuntimeError):
    """The snapshot's vault does not open with the live vault key."""


class BackupVaultDamaged(BackupUnderOtherKey):
    """Some stored credentials of the snapshot open with the live key and some do not."""


def refuse_unless_vault_opens(db, vault_key, recorded_fingerprint=None, *, what: str = "this backup") -> None:
    """Raise the true refusal when the incoming vault does not open completely with ``vault_key``."""
    from kompany.state.vault_check import SOME_DO_NOT, check_vault, refusal_text

    check = check_vault(db, vault_key, recorded_fingerprint)
    if check.opens:
        return
    error = BackupVaultDamaged if check.status == SOME_DO_NOT else BackupUnderOtherKey
    raise error(refusal_text(check, what=what))


OTHER_KEY_TEXT = (
    "this backup was made under another vault key: the live key does not open its stored "
    "credentials, so restoring it would make them unreadable. Your data was not changed. The refusal "
    "was noted in the audit log. To restore it, stop Kompany, put the vault key that was live when the "
    "backup was made in place, start Kompany and restore again"
)


class BackupIntegrityError(RuntimeError):
    """The snapshot is corrupt or was modified after it was written."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_backup(source: Path, expected_sha256: str | None) -> dict:
    """Digest + ``PRAGMA integrity_check``; raises :class:`BackupIntegrityError`.

    Returns ``{"sha256": bool | None, "integrity_check": True}`` — ``sha256`` is
    ``None`` for legacy sidecars that recorded no digest.
    """
    digest_ok: bool | None = None
    if expected_sha256:
        actual = _sha256(source)
        if actual != expected_sha256:
            raise BackupIntegrityError(
                f"backup {source.name} digest mismatch: recorded {expected_sha256[:12]}…, "
                f"file is {actual[:12]}… — refusing to restore a modified snapshot"
            )
        digest_ok = True
    if source.stat().st_size == 0:
        # An empty placeholder from a pre-db backup restores to an empty db.
        return {"sha256": digest_ok, "integrity_check": True}
    try:
        conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupIntegrityError(f"backup {source.name} is not a valid SQLite database: {exc}") from exc
    if not row or str(row[0]).lower() != "ok":
        raise BackupIntegrityError(f"backup {source.name} failed PRAGMA integrity_check: {row[0] if row else 'no result'}")
    return {"sha256": digest_ok, "integrity_check": True}
