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
    """The key the data uses: the key ring's current key, else the key file. Never makes one."""
    from kompany.state import vault_keyring as kr

    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        ring = None
    if ring is not None:
        return kr.current(ring)["key"]
    return kr.read_key_file(data_dir) or os.environ.get("KOMPANY_VAULT_KEY", "").strip() or None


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
    """The mark of a restore that is not checked yet: ``{"attempts": [...]}``; ``None`` when there is none."""
    path = Path(data_dir) / MARK_FILENAME
    if not path.exists():
        return None
    try:
        mark = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"unreadable": True, "attempts": []}
    if "attempts" not in mark:  # written by the first version: one attempt
        mark = {"attempts": [mark]}
    return mark


def _write_mark(data_dir: Path, mark: dict) -> None:
    _write_private(Path(data_dir) / MARK_FILENAME, json.dumps(mark, indent=2))


def rescue_backup(mark: dict | None) -> str | None:
    """The backup the rescue writes back: the first attempt's automatic backup (or the confirmed one)."""
    attempts = (mark or {}).get("attempts") or []
    return attempts[0].get("auto_backup_id") if attempts else None


def rescue_command(mark: dict | None) -> str:
    return f"kompany restore {rescue_backup(mark) or '<automatic backup>'} --after-failed-restore"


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


def _live_state(db_path: Path) -> str:
    """``missing``, ``empty`` or ``present`` -- looked at without opening it with SQLite."""
    try:
        size = os.stat(db_path).st_size
    except FileNotFoundError:
        return "missing"
    return "empty" if size == 0 else "present"


def _refuse_missing_or_empty(db_path: Path) -> None:
    state = _live_state(db_path)
    if state == "missing":
        raise RestoreRefused(f"there is no live database at {db_path} to restore over; start Kompany once (it "
                             "creates the database), then restore. Nothing was changed")
    if state == "empty":
        raise RestoreRefused(f"the live database {db_path} is empty (0 bytes); restoring over it is not done. Move "
                             "the empty file away (or start Kompany once), then restore. Nothing was changed")


def restore_from_command_line(data_dir: Path, backup_id: str, *, after_failed_restore: bool = False,
                              confirm=None) -> dict:
    """Run the whole restore (see the module text). Returns the answer for the command line."""
    import sys

    from kompany.core.data_folder import OTHER_PROGRAM_TEXT, data_folder
    from kompany.state import db_guard
    from kompany.state.backup import BackupManager
    from kompany.state.exclusive_check import FolderInUse, hold_exclusive, processes_using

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
            if not mark or not mark.get("attempts"):
                raise RestoreRefused("there is no readable mark of a restore that was cut off; nothing was changed")
            first = mark["attempts"][0]
            if not Path(meta["path"]).exists() or backup_id != first.get("auto_backup_id") \
                    or _sha256(Path(meta["path"])) != first.get("auto_backup_sha256"):
                raise RestoreRefused("this is not the backup named in the mark, its file is gone, or its SHA-256 "
                                     "differs; nothing was changed")
        elif mark is not None:
            raise RestoreRefused("a restore was cut off and is not checked yet; start Kompany once (it checks "
                                 f"again) or run `{rescue_command(mark)}`; nothing was changed")
        _refuse_missing_or_empty(db_path)
        _space_needed(data_dir, db_path, Path(meta["path"]))
        raw = _raw_copy(data_dir, db_path, manager.backups_dir)

        # Step 4: guard, own descriptors, lock: nothing in between.
        with db_guard.guarded(db_path):
            mine = db_guard.own_descriptors_on(db_path)
            if mine:
                raise RestoreRefused("this program has the database files open (" + ", ".join(mine) + "); "
                                     "nothing was changed")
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
                result = _while_held(data_dir, db_path, hold, manager, meta, backup_id, raw=raw, mark=mark,
                                     rescue=after_failed_restore, confirm=confirm, entrance="cli")
            finally:
                hold.release()
            result["sqlite_copies"] = copies
            if folder.lock_problem:
                result["folder_lock"] = folder.lock_problem
            return result


def _protected_differences(live, copy_conn, key: str | None) -> list[str]:
    """Names (never values) of protected settings whose restored value differs from the live one."""
    from kompany.core.approval_identity import PROTECTED_CREDENTIALS

    try:
        fernet = Fernet(str(key).encode("utf-8"))
    except (ValueError, TypeError):
        return sorted(PROTECTED_CREDENTIALS)

    def values(conn) -> dict:
        out = {}
        try:
            rows = conn.execute("SELECT name, ciphertext FROM credential_vault").fetchall()
        except sqlite3.Error:
            return out
        for name, token in rows:
            if name in PROTECTED_CREDENTIALS:
                try:
                    out[name] = fernet.decrypt(token.encode() if isinstance(token, str) else token)
                except (InvalidToken, ValueError, TypeError, AttributeError):
                    out[name] = None
        return out

    a, b = values(live), values(copy_conn)
    return sorted(n for n in PROTECTED_CREDENTIALS if a.get(n) != b.get(n))


PROTECTED_NOTE = ("Log out everywhere (Settings, or `kompany dashboard-logout-everywhere`): an old backup brings back "
                  "old login sessions.")


def _live_is_damaged(live) -> str | None:
    """Only the live database itself being damaged leads to the typed confirmation."""
    try:
        verdict = live.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        return str(exc)
    return None if verdict == "ok" else f"integrity_check: {verdict}"


def _verified_backup(manager, live, key: str | None, label: str) -> tuple[dict | None, str | None]:
    """Make a backup through the held connection and check it: ``(meta, None)`` or ``(None, why)``."""
    try:
        meta = manager.create_backup(label=label, kind="auto", source=live)
    except (sqlite3.Error, OSError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        check = sqlite3.connect(str(meta["path"]))
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return None, "the new backup does not pass integrity_check"
            if not _rows_open(check, key):
                return None, "a stored credential does not open with the current key"
        finally:
            check.close()
    except sqlite3.Error as exc:
        return None, f"the new backup cannot be checked ({exc})"
    return meta, None


def _while_held(data_dir, db_path, hold, manager, meta, backup_id, *, raw, mark, rescue, confirm, entrance) -> dict:
    """Steps 5 and later, with SQLite's exclusive lock held by ``hold.conn``.

    Before the copy every failure leaves the data as it was (an automatic or
    safety backup may exist and is named). After the copy is committed the
    answer is "restored", and any later failure is part of that answer.
    """
    from kompany.core.engine_parts.ops import _HeldConnection
    from kompany.state.audit import AuditLog
    from kompany.state.backup import BackupUnderOtherKey, refuse_unless_vault_opens

    live = hold.conn
    live.execute("PRAGMA synchronous=FULL")
    key = _vault_key(data_dir)
    audit = AuditLog(_HeldConnection(live))
    prepared = manager.prepare_restore(backup_id)
    try:
        try:
            refuse_unless_vault_opens(prepared.db, key, prepared.meta.get("vault_key_fingerprint"))
        except BackupUnderOtherKey as refused:
            audit.record("backup.restore_refused", f"Restore refused: {backup_id}",
                         detail={"id": backup_id, "entrance": entrance,
                                 "reason": "damaged or mixed vault" if type(refused).__name__ == "BackupVaultDamaged"
                                 else "made under another vault key"})
            raise
        _match_page_size(prepared, live)
        restore_id = uuid.uuid4().hex
        attempt = {"restore_id": restore_id, "kind": "rescue" if rescue else "restore", "backup_id": backup_id,
                   "started_at": datetime.now(UTC).isoformat(), "raw_copy": str(raw) if raw else None}
        if rescue:
            # Whatever is live now (also writes after an unchecked restore) is kept first.
            safety, why = _verified_backup(manager, live, key, f"before-rescue-{backup_id}")
            if safety is None and _live_is_damaged(live) is None:
                raise RestoreRefused(f"the safety backup of the database as it is now could not be made ({why}). "
                                     "Your data is unchanged; the mark stays")
            attempt["safety_backup_id"] = safety["id"] if safety else None
            if safety is None:
                # The database fails its own check: no checked backup of it is possible, so the
                # files as they are were kept first (the raw copy of this command).
                attempt["safety_raw_copy"] = str(raw) if raw else None
            attempt["auto_backup_id"], attempt["auto_backup_sha256"] = backup_id, mark["attempts"][0]["auto_backup_sha256"]
        else:
            auto, why = _verified_backup(manager, live, key, f"pre-restore-{backup_id}")
            if auto is not None:
                attempt["auto_backup_id"], attempt["auto_backup_sha256"] = auto["id"], _sha256(Path(auto["path"]))
                audit.record("backup.auto_created", f"Auto-pre-restore backup: {auto['id']}",
                             detail={"id": auto["id"], "for_restore": backup_id})
            else:
                damage = _live_is_damaged(live)
                if damage is None:
                    raise RestoreRefused(f"the automatic backup before the restore could not be made ({why}). "
                                         "Your data was not changed" + (f"; the files as they were are in {raw}"
                                                                        if raw else ""))
                if raw is not None:
                    _mark_raw_unverified(raw, damage)
                sentence = confirmation_sentence(backup_id, raw)
                if confirm is None:
                    raise RestoreRefused(
                        f"the live database is damaged ({damage}); its files as they were are kept in {raw}. "
                        "Restoring over it needs a person at an interactive terminal who types a confirmation: "
                        f"run `kompany restore {backup_id}` there. Your data is unchanged")
                if confirm(sentence) != sentence:
                    raise RestoreRefused("the confirmation was not typed exactly; nothing was changed, the files "
                                         f"as they were stay in {raw}")
                # No sound automatic backup exists: the rescue writes the confirmed backup again.
                attempt["auto_backup_id"], attempt["auto_backup_sha256"] = None, None
                attempt["confirmed_over_damage"] = True
                attempt["rescue_backup_id"], attempt["rescue_backup_sha256"] = backup_id, _sha256(Path(meta["path"]))
                log.warning("Restore over a damaged database confirmed at the terminal (backup %s, raw copy %s)",
                            backup_id, raw)
        changed = _protected_differences(live, prepared.db.conn, key)
        seen = live.execute("SELECT 1 FROM company_config WHERE key = 'dashboard_token_seen'").fetchone()
        copy = prepared.db
        detail = {"id": backup_id, "auto_pre_restore_id": attempt.get("auto_backup_id"),
                  "restored_from": str(meta.get("path", "")), "entrance": entrance, "restore_id": restore_id}
        with copy.write_transaction():
            if seen is not None:
                copy.execute("INSERT INTO company_config (key, value, updated_at) VALUES "
                             "('dashboard_token_seen', '1', datetime('now')) ON CONFLICT(key) DO NOTHING")
            copy.execute("INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (RESTORE_ID_KEY, restore_id))
            copy.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                         ("backup.restored", f"Backup restored: {backup_id}", json.dumps(detail)))
        copy.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        attempt["table_counts"] = _table_counts(copy.conn)
        if attempt.get("confirmed_over_damage") and not mark:
            # The rescue of this restore writes the confirmed backup again.
            attempt["auto_backup_id"] = attempt["rescue_backup_id"]
            attempt["auto_backup_sha256"] = attempt["rescue_backup_sha256"]
        chain = mark if (rescue and mark) else {"attempts": []}
        chain["attempts"] = list(chain["attempts"]) + [attempt]
        _write_mark(data_dir, chain)  # earlier attempts stay until this one is verified
        _check_lock(db_path, "before the copy")
        _swap(copy.conn, live)  # the commit of this copy is the boundary
    except (RestoreRefused, RestoreUnverified, BackupUnderOtherKey):
        raise
    except Exception as exc:
        current = locals().get("attempt") or {}
        made = current.get("safety_backup_id") or current.get("auto_backup_id")
        if made is None:
            raise
        from kompany.core.engine_parts.ops import RestoreNotDone

        raise RestoreNotDone(f"the restore did not happen ({type(exc).__name__}: {exc}). Your data is unchanged; "
                             f"an additional backup ({made}) was made before the attempt", exc, made) from exc
    finally:
        prepared.discard()
    result = {"id": backup_id, "restored": True, "auto_pre_restore_id": attempt.get("auto_backup_id")
              if not rescue else None, "safety_backup_id": attempt.get("safety_backup_id"),
              "raw_copy": str(raw) if raw else None, "restore_id": restore_id,
              "safety_raw_copy": attempt.get("safety_raw_copy"),
              "changed_protected_settings": changed,
              "protected_note": PROTECTED_NOTE + (
                  " These protected settings differ from before the restore: " + ", ".join(changed)
                  + ". If one of them had been changed because it leaked, change it again now." if changed
                  else " No protected setting differs from before the restore."),
              "other_programs": {"checked": hold.report.status, "unreadable": hold.report.unreadable,
                                 **({"note": "Other programs could not be checked; the database lock protected "
                                             "the restore."} if hold.report.status == "unknown" else {})}}
    try:
        _after_the_copy(data_dir, db_path, live, key, attempt, result)
    except Exception as exc:  # noqa: BLE001 -- the restore happened; say what failed after it
        result["after_restore_error"] = (f"restored; restart Kompany; this step after the restore failed: "
                                         f"{type(exc).__name__}: {exc}. The mark stays; the next start checks again")
    return result


def _swap(copy_conn, live) -> None:
    """SQLite's online backup of the prepared copy into the live database: one transaction, one step."""
    copy_conn.backup(live, pages=-1)


def _after_the_copy(data_dir: Path, db_path: Path, live, key, attempt: dict, result: dict) -> None:
    _check_lock(db_path, "before the checkpoint")
    busy, frames, done = live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    result["checkpoint"] = {"busy": busy, "log_frames": frames, "checkpointed": done,
                            "complete": busy == 0 and frames == done}
    problems = []
    if live.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        problems.append("integrity_check failed")
    if not _rows_open(live, key):
        problems.append("a stored credential does not open with the current key")
    if _table_counts(live) != attempt["table_counts"]:
        problems.append("the row counts differ from the prepared copy")
    if live.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        problems.append("the journal mode is not WAL")
    row = live.execute("SELECT value FROM company_config WHERE key = ?", (RESTORE_ID_KEY,)).fetchone()
    if not row or row[0] != attempt["restore_id"]:
        problems.append("the restore number in the database is not this one")
    if problems:
        raise RestoreUnverified("the check after the restore failed: " + "; ".join(problems))
    _check_lock(db_path, "before the release")
    (data_dir / MARK_FILENAME).unlink()
    _fsync_folder(data_dir)


# -- at every start: the mark ------------------------------------------------------------------

def check_mark_at_start(data_dir: Path) -> str | None:
    """At every start, before anything opens the database: settle a restore that is not checked yet.

    Returns a text for the log (``None`` when there was no mark); raises
    :class:`RestoreUnverified` when Kompany must not start. The rule for each
    state is in the table of ``settle_rule`` (notes: "crash window").
    """
    from kompany.core.data_folder import data_folder
    from kompany.state.exclusive_check import FolderInUse

    data_dir = Path(data_dir).expanduser()
    if not (data_dir / MARK_FILENAME).exists():
        return None
    folder = data_folder(data_dir)
    if folder.restoring_thread is not None:
        return None  # the mark belongs to a restore running in this process right now
    folder.hold()  # waits while a restore holds the folder alone
    if not (data_dir / MARK_FILENAME).exists():
        return None  # it was settled meanwhile (a restore that finished while we waited)
    try:
        with folder.exclusive():
            return _settle_mark(data_dir, read_mark(data_dir))
    except FolderInUse as exc:
        raise RestoreUnverified(f"a restore was not checked yet and another program holds the data folder ({exc}); "
                                f"stop it and start again, or run `{rescue_command(read_mark(data_dir))}`") from exc


def settle_rule(mark: dict, db_restore_id: str | None, sound: bool, counts: dict | None) -> tuple[str, str]:
    """``(decision, text)`` with decision ``start`` or ``refuse``: the crash-window table."""
    attempts = mark.get("attempts") or []
    if mark.get("unreadable") or not attempts:
        return "refuse", (f"the mark {MARK_FILENAME} of a restore cannot be read; Kompany does not start. Run "
                          "`kompany restore <automatic backup> --after-failed-restore` with the automatic backup "
                          "made before it (see `kompany backups`)")
    command = rescue_command(mark)
    if not sound:
        return "refuse", (f"a restore was not checked, and the database does not pass its check now; Kompany does "
                          f"not start. Run `{command}`")
    hit = next((a for a in attempts if a.get("restore_id") == db_restore_id), None)
    if hit is None:
        return "start", "the last restore did not happen; the data is unchanged"
    if counts == hit.get("table_counts"):
        return "start", (f"the restore of {hit.get('backup_id')} had been written and the database is sound; "
                         "something may have been changed since (equal row counts do not prove that nothing was)")
    return "refuse", (f"the restore of {hit.get('backup_id')} happened but was not checked before it stopped, and "
                      "the database has changed since (another program may have written to it). This is not "
                      f"damage, but it is not verified; Kompany does not start by itself. To go back to the state "
                      f"before the restore, run `{command}`: it first keeps a checked backup of the database as it "
                      "is now, so nothing written meanwhile is lost")


def _settle_mark(data_dir: Path, mark: dict | None) -> str | None:
    if mark is None:
        return None
    db_path = data_dir / "kompany.db"
    key = _vault_key(data_dir)
    sound, db_id, counts = True, None, None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True, timeout=5)
        try:
            sound = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and _rows_open(conn, key)
            row = conn.execute("SELECT value FROM company_config WHERE key = ?", (RESTORE_ID_KEY,)).fetchone()
            db_id = row[0] if row else None
            counts = _table_counts(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        sound = False
    decision, text = settle_rule(mark, db_id, sound, counts)
    if decision == "refuse":
        raise RestoreUnverified(text)
    conn = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True, timeout=5)
    try:
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     ("backup.restore_checked_at_start", text,
                      json.dumps({"attempts": [a.get("restore_id") for a in mark.get("attempts", [])]})))
        conn.commit()
    finally:
        conn.close()
    (data_dir / MARK_FILENAME).unlink()
    _fsync_folder(data_dir)
    return text


# -- one way in from a running engine (the dashboard, and the engine method) ------------------

def restore_in_running_engine(engine, backup_id: str, actor) -> dict:
    """The dashboard restore, inside the running engine (design v10, "从面板恢复").

    Call with the background loops stopped and the maintenance state on (the
    dashboard route does both). No raw copy (the checked automatic backup is
    the copy); a damaged database is a matter for the command line. Once the
    copy is committed, this process is marked "restart first" whatever
    happens after it.
    """
    from kompany.core import maintenance
    from kompany.core.data_folder import OTHER_PROGRAM_TEXT, FolderBusy
    from kompany.core.restart_needed import mark_restored
    from kompany.state import db_guard
    from kompany.state.exclusive_check import hold_exclusive
    from kompany.state.sqlite_count import sqlite_copies

    data_dir = Path(engine.settings.data_dir)
    db_path = Path(engine.db.db_path)
    if not maintenance.wait_for_requests(own=1, timeout=MAINTENANCE_WAIT):
        raise FolderBusy("requests that were already running did not finish in time; the restore did not "
                         "start. Nothing was changed")
    mark = read_mark(data_dir)
    if mark is not None:
        raise RestoreRefused(f"a restore was not checked yet; run `{rescue_command(mark)}` on the command line; "
                             "nothing was changed")
    meta = engine.backups.get(backup_id)
    if meta is None:
        raise FileNotFoundError(f"Backup '{backup_id}' not found")
    _refuse_missing_or_empty(db_path)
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
                    result = _while_held(data_dir, db_path, hold, engine.backups, meta, backup_id, raw=None,
                                         mark=None, rescue=False, confirm=None,
                                         entrance=getattr(actor, "entrance", "dashboard"))
                finally:
                    hold.release()
    finally:
        folder.end_restore()
    # The copy was committed: restart first, whatever else happens.
    mark_restored(data_dir, backup_id)
    folder.restores += 1
    engine._restore_generation = folder.restores
    engine._token_seen_cached = False
    result["sqlite_copies"] = copies
    if folder.lock_problem:
        result["folder_lock"] = folder.lock_problem
    from kompany.core.engine_parts.ops import RESTORE_RESTART_NOTE

    result.update({"restart_required": True, "note": RESTORE_RESTART_NOTE})
    try:
        engine._rebind_after_restore()
    except Exception as exc:  # noqa: BLE001
        result["after_restore_error"] = (result.get("after_restore_error", "restored; restart Kompany")
                                         + f"; rebinding the stores failed: {type(exc).__name__}: {exc}")
    try:
        from kompany.core.event_hub import get_event_hub

        get_event_hub().publish("audit.backup.restored", {"event_type": "backup.restored",
                                                         "action": f"Backup restored: {backup_id}"})
    except Exception:  # noqa: BLE001 -- best-effort live feed
        pass
    return result
