"""Restore a backup from the command line, with Kompany stopped.

The order is fixed, and nothing opens the live database before step 4:

1. read the arguments; only one thread runs in this program;
2. hold the folder's lock file alone and look at the list of processes;
3. copy ``kompany.db``, ``-wal`` and ``-shm`` as they are into
   ``backups/raw-<time>/`` (0700, files 0600) and compare SHA-256 of source
   and copy (``manifest.json``); the database may be damaged, and SQLite
   could change these files the first time it opens them;
4. guard on, check this process's descriptors, take SQLite's exclusive lock
   on the live database through one connection (``state/exclusive_check``):
   three steps with nothing between them;
5. prepare the snapshot in ``.kompany-restore/`` (digest, integrity, schema,
   vault key, page size), check the free space, make the automatic backup
   through the held connection and verify it, write the mark
   ``.kompany-restore-pending.json``, check from another process that the
   lock holds, write the copy into the live database with SQLite's online
   backup (one transaction), check the lock again, checkpoint, verify
   everything under the lock, check the lock again, remove the mark, and
   only then close the connection: that releases the lock.

A failure before the copy leaves the data as it was. Once the online backup
is committed, the restore happened; a failed check after it keeps the mark
and the next start checks again. ``--after-failed-restore`` writes the
automatic backup named in the mark back, with the same steps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)

MARK_FILENAME = ".kompany-restore-pending.json"
RAW_PREFIX = "raw-"
RESTORE_ID_KEY = "restore_id"
SPACE_MARGIN = 1.10
#: Platforms where the gap tests (lock held from another process's view) passed.
#: macOS stays off until they have passed there.
LOCK_TESTED_PLATFORMS = ("linux",)

DASHBOARD_REFUSAL = (
    "restoring a backup from here is not available in this version; stop all Kompany programs first, "
    "then run `kompany restore <backup id>` on the command line"
)


class RestoreRefused(RuntimeError):
    """The restore did not start or stopped before anything changed (see the text)."""


class RestoreUnverified(RuntimeError):
    """The copy was written but a check after it failed; the mark stays."""


#: Platforms where the dashboard restore (maintenance state, all threads) has passed its tests.
DASHBOARD_TESTED_PLATFORMS = ("linux",)
SDK_REFUSAL = (
    "the Python SDK cannot restore a backup in this version; stop all Kompany programs first, then run "
    "`kompany restore <backup id>` on the command line"
)
MAINTENANCE_WAIT = 30.0


def refusal_for_entrance(entrance: str) -> str | None:
    """The one place that decides which entrances may restore.

    The command line always; the logged-in dashboard where its tests passed
    (the entrance right is checked elsewhere); the SDK not in this version.
    """
    import sys

    if entrance == "cli":
        return None
    if entrance == "dashboard" and any(sys.platform.startswith(p) for p in DASHBOARD_TESTED_PLATFORMS):
        return None
    if entrance == "sdk":
        return SDK_REFUSAL
    return DASHBOARD_REFUSAL


# -- small helpers -------------------------------------------------------------------

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_folder(path.parent)


def _live_files(db_path: Path) -> list[Path]:
    return [p for p in (db_path, db_path.with_name(db_path.name + "-wal"),
                        db_path.with_name(db_path.name + "-shm")) if p.exists()]


def _vault_key(data_dir: Path) -> str | None:
    """The key as the engine would read it, without making a new one."""
    from kompany.state.vault_keys import get_vault_key_from_keychain, _read_vault_key_from_file

    env = os.environ.get("KOMPANY_VAULT_KEY", "").strip()
    if env:
        return env
    key = _read_vault_key_from_file(data_dir)
    if key:
        return key
    return get_vault_key_from_keychain(
        os.environ.get("KOMPANY_VAULT_KEYCHAIN_SERVICE", "kompany"),
        os.environ.get("KOMPANY_VAULT_KEYCHAIN_ACCOUNT", "vault-master-key"),
    )


def _rows_open(conn, key: str | None) -> bool:
    rows = conn.execute("SELECT ciphertext FROM credential_vault").fetchall()
    if not rows:
        return True
    try:
        fernet = Fernet(str(key).encode("utf-8"))
        for (ciphertext,) in rows:
            fernet.decrypt(str(ciphertext).encode("utf-8"))
    except (InvalidToken, ValueError, TypeError):
        return False
    return True


def _table_counts(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    # audit_log changes during the restore itself (its own rows); it is not compared.
    return {n: conn.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0] for n in names if n != "audit_log"}


def read_mark(data_dir: Path) -> dict | None:
    path = Path(data_dir) / MARK_FILENAME
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"unreadable": True}


def rescue_command(mark: dict | None) -> str:
    name = (mark or {}).get("auto_backup_id") or "<automatic backup>"
    return f"kompany restore {name} --after-failed-restore"


# -- the steps -----------------------------------------------------------------------

def _raw_copy(data_dir: Path, db_path: Path, backups_dir: Path) -> Path | None:
    """Step 3: the files as they are, before SQLite opens them."""
    files = _live_files(db_path)
    if not files:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    target = backups_dir / f"{RAW_PREFIX}{stamp}"
    target.mkdir(mode=0o700, parents=True)
    os.chmod(target, 0o700)
    manifest = {"made_at": datetime.now(UTC).isoformat(), "reason": "copy before a command-line restore",
                "verified": False, "files": []}
    for src in files:
        dst = target / src.name
        fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with src.open("rb") as fin, os.fdopen(fd, "wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
            fout.flush()
            os.fsync(fout.fileno())
        source_sha, copy_sha = _sha256(src), _sha256(dst)
        if source_sha != copy_sha:
            raise RestoreRefused(f"the copy of {src.name} does not match the file (SHA-256 differs); "
                                 "nothing was changed")
        manifest["files"].append({"name": src.name, "size": dst.stat().st_size, "sha256": copy_sha})
    _write_private(target / "manifest.json", json.dumps(manifest, indent=2))
    _fsync_folder(target)
    return target


def _mark_raw_unverified(raw: Path, damage: str) -> None:
    manifest_path = raw / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["verified"] = False
    manifest["note"] = f"did not pass the check before the restore: {damage}; never removed automatically"
    _write_private(manifest_path, json.dumps(manifest, indent=2))


def _space_needed(data_dir: Path, db_path: Path, snapshot: Path) -> None:
    live = sum(p.stat().st_size for p in _live_files(db_path))
    need = int((2 * live + 2 * snapshot.stat().st_size) * SPACE_MARGIN)
    free = shutil.disk_usage(data_dir).free
    if free < need:
        raise RestoreRefused(f"not enough free space in the data folder ({free} bytes free, {need} needed for "
                             "the copies of this restore); nothing was changed")


def _match_page_size(prepared, live) -> None:
    want = live.execute("PRAGMA page_size").fetchone()[0]
    copy = prepared.db
    have = copy.execute("PRAGMA page_size").fetchone()[0]
    if want == have:
        return
    conn = copy.conn
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute(f"PRAGMA page_size={int(want)}")
    conn.execute("VACUUM")
    conn.execute("PRAGMA journal_mode=WAL")
    if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RestoreRefused("the backup did not pass its check after matching the page size; nothing was changed")


def _check_lock(db_path: Path, where: str) -> None:
    from kompany.state.lock_probe import lock_still_held

    held, why = lock_still_held(db_path)
    if not held:
        raise RestoreUnverified(f"the database lock may have been lost ({where}): {why}")


def confirmation_sentence(backup_id: str, raw: Path | None) -> str:
    return (f"I confirm overwriting the damaged database with backup {backup_id}; "
            f"the files as they were are in {raw}")


def restore_from_command_line(data_dir: Path, backup_id: str, *, after_failed_restore: bool = False,
                              confirm=None) -> dict:
    """Run the whole restore (see the module text). Returns the answer for the command line."""
    import sys

    from kompany.core.data_folder import OTHER_PROGRAM_TEXT, data_folder
    from kompany.state import db_guard
    from kompany.state.backup import BackupManager, OTHER_KEY_TEXT
    from kompany.state.exclusive_check import FolderInUse, hold_exclusive, processes_using
    from kompany.state.vault_check import vault_opens_with

    data_dir = Path(data_dir).expanduser()
    db_path = data_dir / "kompany.db"
    if not any(sys.platform.startswith(p) for p in LOCK_TESTED_PLATFORMS):
        raise RestoreRefused(f"restoring is not verified on this system ({sys.platform}) yet; nothing was changed")
    if threading.active_count() != 1:
        raise RestoreRefused("other threads run in this program; run `kompany restore` on its own")

    folder = data_folder(data_dir)
    folder.hold()
    with folder.exclusive():
        report = processes_using(db_guard.database_paths(db_path) + [data_dir / ".kompany.lock"])
        if report.status == "found":
            raise FolderInUse(f"{OTHER_PROGRAM_TEXT} ({report.describe()})", report.names())
        mark = read_mark(data_dir)
        manager = BackupManager(data_dir)
        meta = manager.get(backup_id)
        if meta is None:
            raise FileNotFoundError(f"Backup '{backup_id}' not found")
        if after_failed_restore:
            if not mark or mark.get("unreadable"):
                raise RestoreRefused("there is no readable mark of a restore that was cut off; nothing was changed")
            if backup_id != mark.get("auto_backup_id") or _sha256(Path(meta["path"])) != mark.get("auto_backup_sha256"):
                raise RestoreRefused("this is not the automatic backup named in the mark, or its SHA-256 differs; "
                                     "nothing was changed")
        elif mark is not None:
            raise RestoreRefused("a restore was cut off and is not checked yet; start Kompany once (it checks "
                                 f"again) or run `{rescue_command(mark)}`; nothing was changed")
        _space_needed(data_dir, db_path, Path(meta["path"]))
        raw = _raw_copy(data_dir, db_path, manager.backups_dir)

        # Step 4: guard, own descriptors, lock: nothing in between.
        with db_guard.guarded(db_path):
            mine = db_guard.own_descriptors_on(db_path)
            if mine:
                raise RestoreRefused("this program has the database files open (" + ", ".join(mine) + "); "
                                     "nothing was changed")
            # Copies of SQLite in this process (reported here; the dashboard refuses unless 1).
            from kompany.state.sqlite_count import sqlite_copies

            copies = sqlite_copies(skip=db_guard.database_paths(db_path))
            try:
                hold = hold_exclusive(db_path, extra_paths=[data_dir / ".kompany.lock"],
                                      in_use_text=OTHER_PROGRAM_TEXT, refuse_unknown=False)
            except sqlite3.DatabaseError as exc:
                # A broken file header: SQLite cannot even lock it. Replacing the
                # file is not done by this version; the raw copy stays.
                raise RestoreRefused(
                    f"the live database cannot be opened by SQLite ({exc}); restoring over it is not "
                    f"available in this version. Its files as they were are kept in {raw}; nothing was changed"
                ) from exc
            for path in db_guard.database_paths(db_path):
                db_guard.add_identity(path)
            try:
                result = _while_held(data_dir, db_path, hold, manager, meta, backup_id, raw, mark,
                                     after_failed_restore, vault_opens_with, OTHER_KEY_TEXT, confirm)
                result["sqlite_copies"] = copies
                return result
            finally:
                hold.release()


def _while_held(data_dir, db_path, hold, manager, meta, backup_id, raw, mark, after_failed_restore,
                vault_opens_with, other_key_text, confirm=None, entrance="cli") -> dict:
    from kompany.state.audit import AuditLog
    from kompany.core.engine_parts.ops import _HeldConnection

    live = hold.conn
    live.execute("PRAGMA synchronous=FULL")
    key = _vault_key(data_dir)
    prepared = manager.prepare_restore(backup_id)
    try:
        from kompany.state.backup import BackupUnderOtherKey, refuse_unless_vault_opens

        try:
            refuse_unless_vault_opens(prepared.db, key, prepared.meta.get("vault_key_fingerprint"))
        except BackupUnderOtherKey as refused:
            AuditLog(_HeldConnection(live)).record(
                "backup.restore_refused", f"Restore refused: {backup_id}",
                detail={"id": backup_id, "reason": "damaged or mixed vault" if type(refused).__name__ == "BackupVaultDamaged" else "made under another vault key", "entrance": entrance})
            raise
        _match_page_size(prepared, live)
        restore_id = uuid.uuid4().hex
        audit = AuditLog(_HeldConnection(live))
        if after_failed_restore:
            auto_id, auto_sha = mark["auto_backup_id"], mark["auto_backup_sha256"]
        else:
            auto, damage = None, None
            try:
                auto = manager.create_backup(label=f"pre-restore-{backup_id}", kind="auto", source=live)
                check = sqlite3.connect(str(auto["path"]))
                try:
                    verdict = check.execute("PRAGMA integrity_check").fetchone()[0]
                finally:
                    check.close()
                if verdict != "ok":
                    damage = f"integrity_check: {verdict}"
            except sqlite3.DatabaseError as exc:
                damage = str(exc)
            if damage is None:
                check = sqlite3.connect(str(auto["path"]))
                try:
                    if not _rows_open(check, key):
                        # Not damaged: a key or row problem is refused as such.
                        raise RestoreRefused("a stored credential of the live database does not open with the "
                                             "current key; fix that first. Your data is unchanged; an additional "
                                             f"backup ({auto['id']}) was made")
                finally:
                    check.close()
                auto_id, auto_sha = auto["id"], _sha256(Path(auto["path"]))
                audit.record("backup.auto_created", f"Auto-pre-restore backup: {auto_id}",
                             detail={"id": auto_id, "for_restore": backup_id})
            else:
                # The live database is damaged: only a person at a terminal may go on.
                if raw is not None:
                    _mark_raw_unverified(raw, damage)
                sentence = confirmation_sentence(backup_id, raw)
                if confirm is None:
                    raise RestoreRefused(
                        f"the live database is damaged ({damage}); its files as they were are kept in {raw}. "
                        "Restoring over it needs a person at an interactive terminal who types a confirmation: "
                        f"run `kompany restore {backup_id}` there. Your data is unchanged")
                typed = confirm(sentence)
                if typed != sentence:
                    raise RestoreRefused("the confirmation was not typed exactly; nothing was changed, the files "
                                         f"as they were stay in {raw}")
                # No sound automatic backup exists; the rescue uses the confirmed backup.
                auto_id, auto_sha = backup_id, _sha256(Path(meta["path"]))
                log.warning("Restore over a damaged database confirmed at the terminal (backup %s, raw copy %s)",
                            backup_id, raw)
        seen = live.execute("SELECT 1 FROM company_config WHERE key = 'dashboard_token_seen'").fetchone()
        copy = prepared.db
        detail = {"id": backup_id, "auto_pre_restore_id": auto_id, "restored_from": str(meta.get("path", "")),
                  "entrance": entrance, "restore_id": restore_id}
        with copy.write_transaction():
            if seen is not None:
                copy.execute("INSERT INTO company_config (key, value, updated_at) VALUES "
                             "('dashboard_token_seen', '1', datetime('now')) ON CONFLICT(key) DO NOTHING")
            copy.execute("INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (RESTORE_ID_KEY, restore_id))
            copy.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                         ("backup.restored", f"Backup restored: {backup_id}", json.dumps(detail)))
        copy.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        counts = _table_counts(copy.conn)
        new_mark = {"restore_id": restore_id, "backup_id": backup_id, "auto_backup_id": auto_id,
                    "auto_backup_sha256": auto_sha, "started_at": datetime.now(UTC).isoformat(),
                    "reason": "after a failed restore" if after_failed_restore else "restore",
                    "raw_copy": str(raw) if raw else None, "table_counts": counts}
        _write_private(data_dir / MARK_FILENAME, json.dumps(new_mark, indent=2))
        _check_lock(db_path, "before the copy")
        copy.conn.backup(live, pages=-1)  # the commit of this copy is the boundary
    finally:
        prepared.discard()
    # The restore happened. From here a failed check keeps the mark.
    _check_lock(db_path, "before the checkpoint")
    busy, frames, done = live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    checkpoint = {"busy": busy, "log_frames": frames, "checkpointed": done,
                  "complete": busy == 0 and frames == done}
    problems = []
    if live.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        problems.append("integrity_check failed")
    if not _rows_open(live, key):
        problems.append("a stored credential does not open with the current key")
    if _table_counts(live) != new_mark["table_counts"]:
        problems.append("the row counts differ from the prepared copy")
    if live.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        problems.append("the journal mode is not WAL")
    row = live.execute("SELECT value FROM company_config WHERE key = ?", (RESTORE_ID_KEY,)).fetchone()
    if not row or row[0] != restore_id:
        problems.append("the restore number in the database is not this one")
    if problems:
        raise RestoreUnverified("the backup was written, but a check after it failed: " + "; ".join(problems)
                                + f". The mark stays; Kompany will not start until it passes. Run `{rescue_command(new_mark)}`")
    _check_lock(db_path, "before the release")
    (data_dir / MARK_FILENAME).unlink()
    _fsync_folder(data_dir)
    return {"id": backup_id, "restored": True, "auto_pre_restore_id": auto_id, "raw_copy": str(raw) if raw else None,
            "checkpoint": checkpoint, "restore_id": restore_id,
            "other_programs": {"checked": hold.report.status, "unreadable": hold.report.unreadable,
                               **({"note": "Other programs could not be checked; the database lock protected "
                                           "the restore."} if hold.report.status == "unknown" else {})}}


def check_mark_at_start(data_dir: Path) -> str | None:
    """At every start, before the database is opened: settle a restore that was cut off.

    Returns a warning for the log, ``None`` when there was no mark; raises
    :class:`RestoreUnverified` (Kompany must not start) when the check fails
    or the folder cannot be held alone.
    """
    from kompany.core.data_folder import data_folder
    from kompany.state.exclusive_check import FolderInUse

    data_dir = Path(data_dir).expanduser()
    mark = read_mark(data_dir)
    if mark is None:
        return None
    folder = data_folder(data_dir)
    folder.hold()
    try:
        with folder.exclusive():
            return _settle_mark(data_dir, read_mark(data_dir))
    except FolderInUse as exc:
        raise RestoreUnverified(f"a restore was cut off and another program holds the data folder ({exc}); "
                                f"stop it and start again, or run `{rescue_command(mark)}`") from exc


def _settle_mark(data_dir: Path, mark: dict | None) -> str | None:
    if mark is None:
        return None
    if mark.get("unreadable") or "restore_id" not in mark:
        raise RestoreUnverified(f"the mark {MARK_FILENAME} of a cut-off restore cannot be read; Kompany does not "
                                f"start. Run `{rescue_command(None)}` with the automatic backup made before it")
    db_path = data_dir / "kompany.db"
    key = _vault_key(data_dir)
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        problems = []
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            problems.append("integrity_check failed")
        if not _rows_open(conn, key):
            problems.append("a stored credential does not open with the current key")
        row = conn.execute("SELECT value FROM company_config WHERE key = ?", (RESTORE_ID_KEY,)).fetchone()
        committed = bool(row and row[0] == mark["restore_id"])
        if committed and _table_counts(conn) != mark.get("table_counts"):
            problems.append("the row counts differ from the restored backup")
    finally:
        conn.close()
    if problems:
        raise RestoreUnverified("a restore was cut off and the database does not pass the check ("
                                + "; ".join(problems) + f"); Kompany does not start. Run `{rescue_command(mark)}`")
    (data_dir / MARK_FILENAME).unlink()
    _fsync_folder(data_dir)
    if committed:
        return f"the restore of {mark.get('backup_id')} that was cut off had been written; it is checked now"
    return "the last restore did not happen; the data is unchanged"


def restore_in_running_engine(engine, backup_id: str, actor) -> dict:
    """The dashboard restore, inside the running engine (design v10, "从面板恢复").

    Call from a worker thread after the background loops were stopped and
    the maintenance state is on. No raw copy (the online automatic backup is
    the copy); a damaged database is a matter for the command line.
    """
    from kompany.core import maintenance
    from kompany.core.data_folder import OTHER_PROGRAM_TEXT, FolderBusy
    from kompany.state import db_guard
    from kompany.state.backup import OTHER_KEY_TEXT
    from kompany.state.exclusive_check import hold_exclusive
    from kompany.state.sqlite_count import sqlite_copies
    from kompany.state.vault_check import vault_opens_with

    data_dir = Path(engine.settings.data_dir)
    db_path = Path(engine.db.db_path)
    if not maintenance.wait_for_requests(own=1, timeout=MAINTENANCE_WAIT):
        raise FolderBusy("requests that were already running did not finish in time; the restore did not "
                         "start. Nothing was changed")
    mark = read_mark(data_dir)
    if mark is not None:
        raise RestoreRefused(f"a restore was cut off; run `{rescue_command(mark)}` on the command line; "
                             "nothing was changed")
    meta = engine.backups.get(backup_id)
    if meta is None:
        raise FileNotFoundError(f"Backup '{backup_id}' not found")
    folder = engine._data_folder()
    folder.begin_restore()
    try:
        with folder.exclusive(), folder.quiet():
            _space_needed(data_dir, db_path, Path(meta["path"]))
            with db_guard.guarded(db_path):
                mine = db_guard.own_descriptors_on(db_path)
                if mine:
                    raise RestoreRefused("this program has the database files open (" + ", ".join(mine)
                                         + "); restore on the command line instead. Nothing was changed")
                copies = sqlite_copies(skip=db_guard.database_paths(db_path))
                if copies is None or len(copies) != 1:
                    raise RestoreRefused(
                        f"this program has {0 if copies is None else len(copies)} copies of SQLite loaded "
                        f"({', '.join(copies or []) or 'none found'}); exactly one is needed. Stop all Kompany "
                        "programs and run `kompany restore <backup id>` on the command line. Nothing was changed")
                hold = hold_exclusive(db_path, extra_paths=[data_dir / ".kompany.lock"],
                                      in_use_text=OTHER_PROGRAM_TEXT, refuse_unknown=False)
                for path in db_guard.database_paths(db_path):
                    db_guard.add_identity(path)
                try:
                    result = _while_held(data_dir, db_path, hold, engine.backups, meta, backup_id, None, None,
                                         False, vault_opens_with, OTHER_KEY_TEXT, None,
                                         entrance=getattr(actor, "entrance", "dashboard"))
                finally:
                    hold.release()
    finally:
        folder.end_restore()
    result["sqlite_copies"] = copies
    return result
