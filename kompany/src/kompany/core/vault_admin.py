"""``kompany vault status`` and ``kompany vault repair``, without an engine.

Both work when the engine cannot start. ``status`` only reads. ``repair``
changes the key ring, the key file and the fingerprint, so it runs like a
key rotation: one thread, every other program stopped, the folder's lock
file held alone, the list of processes clean (an unreadable list refuses),
the guard on, no descriptor of this program on the database, SQLite's
exclusive lock held through one connection (``state/exclusive_check.py``)
until the last file is written. A backup is made first.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

from cryptography.fernet import Fernet, InvalidToken

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

#: Platforms where the lock gap tests passed (macOS stays off until they pass there).
KEY_CHANGE_PLATFORMS = ("linux",)


class VaultCommandRefused(RuntimeError):
    """The command changed nothing; the text says why."""


@dataclass
class Held:
    conn: object
    report: object


@contextmanager
def folder_alone(data_dir: Path) -> Iterator[Held]:
    """Every check a key change needs, then SQLite's exclusive lock until the block ends."""
    from kompany.core.data_folder import OTHER_PROGRAM_TEXT, data_folder
    from kompany.state import db_guard
    from kompany.state.exclusive_check import FolderInUse, hold_exclusive, processes_using

    data_dir = Path(data_dir)
    db_path = data_dir / "kompany.db"
    if not any(sys.platform.startswith(p) for p in KEY_CHANGE_PLATFORMS):
        raise VaultCommandRefused(f"changing vault keys is not verified on this system ({sys.platform}) yet; "
                                  "nothing was changed")
    if threading.active_count() != 1:
        raise VaultCommandRefused("other threads run in this program; run the command on its own")
    folder = data_folder(data_dir)
    folder.hold()
    if folder.lock_problem:
        raise VaultCommandRefused(f"the data folder cannot be locked ({folder.lock_problem}); vault keys are not "
                                  "changed without the lock. Nothing was changed")
    with folder.exclusive():
        report = processes_using(db_guard.database_paths(db_path) + [data_dir / ".kompany.lock"])
        if report.status != "none":
            raise FolderInUse(f"{OTHER_PROGRAM_TEXT} ({report.describe() or 'the list of processes cannot be read'})",
                              report.names())
        with db_guard.guarded(db_path):
            mine = db_guard.own_descriptors_on(db_path)
            if mine:
                raise VaultCommandRefused("this program has the database files open (" + ", ".join(mine) + "); "
                                          "nothing was changed")
            hold = hold_exclusive(db_path, extra_paths=[data_dir / ".kompany.lock"],
                                  in_use_text=OTHER_PROGRAM_TEXT, refuse_unknown=True)
            for path in db_guard.database_paths(db_path):
                db_guard.add_identity(path)
            try:
                yield Held(hold.conn, hold.report)
            finally:
                hold.release()


def _rows(conn) -> list[tuple[str, bytes | None]]:
    from kompany.core.vault_start import _rows as rows

    return rows(conn)


def _opens_all(key: str, rows) -> bool:
    from kompany.core.vault_start import _opens_all

    return _opens_all(key, rows)


# -- status -----------------------------------------------------------------------------

def backups_using(data_dir: Path) -> dict[str, int]:
    """How many local backups (sidecar fingerprint, else decrypt test) use each key id."""
    import sqlite3

    counts: dict[str, int] = {}
    ring = None
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        pass
    for sidecar in sorted((Path(data_dir) / "backups").glob("*.json")):
        try:
            meta = json.loads(sidecar.read_text())
        except (OSError, ValueError):
            continue
        fp = meta.get("vault_key_fingerprint")
        if not fp and ring is not None and Path(meta.get("path", "")).exists():
            try:
                conn = sqlite3.connect(kr.sqlite_uri(meta["path"]), uri=True)
                try:
                    rows = _rows(conn)
                finally:
                    conn.close()
                fp = next((e["fingerprint"] for e in kr.usable(ring) if rows and _opens_all(e["key"], rows)), None)
            except sqlite3.Error:
                fp = None
        key = kr.key_id(fp) if fp else "unknown"
        counts[key] = counts.get(key, 0) + 1
    return counts


def status(data_dir: Path) -> dict:
    """What a person needs to know; reads only, never shows a key."""
    import sqlite3

    from kompany.core.restore_cli import read_mark

    data_dir = Path(data_dir)
    out: dict = {"data_dir": str(data_dir), "keys": [], "problems": [], "unopened": [], "waiting": []}
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        ring = None
        out["problems"].append(str(exc))
    fp = None
    db = data_dir / "kompany.db"
    if db.exists():
        try:
            conn = sqlite3.connect(kr.sqlite_uri(db), uri=True, timeout=2)
            try:
                fp = kr.db_fingerprint(conn)
                out["stored_credentials"] = kr.vault_rows(conn)
                if ring is not None and fp is not None and kr.find(ring, fp) is not None \
                        and kr.find(ring, fp)["status"] != "retired":
                    from kompany.core.vault_start import _opens, _rows as rows_of

                    current = kr.find(ring, fp)["key"]
                    others = [e["key"] for e in kr.usable(ring) if e["key"] != current]
                    for name, token in rows_of(conn):
                        if _opens(current, token):
                            continue
                        (out["waiting"] if any(_opens(k, token) for k in others) else out["unopened"]).append(name)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            out["problems"].append(f"the database cannot be read ({exc})")
    out["database_key"] = kr.key_id(fp) if fp else None
    used = backups_using(data_dir)
    if ring is not None:
        for e in ring["keys"]:
            out["keys"].append({"id": kr.key_id(e["fingerprint"]), "status": e["status"],
                                "created_at": e.get("created_at"), "source": e.get("source"),
                                "local_backups": used.get(kr.key_id(e["fingerprint"]), 0)})
        out["saved_key_files"] = [{"path": f.get("path"), "id": f.get("id"), "exists": Path(f.get("path", "")).exists()}
                                  for f in ring.get("saved_files", [])]
    elif out["database_key"] and not out["problems"]:
        out["problems"].append("the key ring is missing; run `kompany vault repair`")
    file_key = kr.read_key_file(data_dir)
    out["key_file"] = (kr.key_id(key_fingerprint(file_key)) if file_key and kr.is_valid_key(file_key)
                       else "not a key" if file_key else None)
    env = os.environ.get("KOMPANY_VAULT_KEY", "").strip()
    out["environment_key"] = kr.key_id(key_fingerprint(env)) if env and kr.is_valid_key(env) else (
        "not a key" if env else None)
    out["unknown_backups"] = used.get("unknown", 0)
    from kompany.state import import_state

    progress = import_state.read_progress(data_dir)
    if progress is None:
        out["unfinished"] = None
    elif progress.get("flow") == "unreadable":
        out["unfinished"] = "unreadable"
        out["problems"].append("progress file unreadable: the progress file .vault-rotation.json cannot be read; "
                               "run `kompany vault repair` (it keeps the file aside and connects the keys again)")
    else:
        out["unfinished"] = progress.get("flow")
    out["restore_mark"] = read_mark(data_dir) is not None
    try:
        from kompany.core.keychain_cleanup import keychain_info

        matched = kr.find(ring, fp) if ring is not None and fp else None
        current_key = matched.get("key") if matched and matched["status"] != "retired" else None
        out["keychain"] = keychain_info(current_key)
    except Exception as exc:  # noqa: BLE001 — the report says it could not be looked at
        out["keychain"] = {"answer": "unknown", "why": type(exc).__name__}
    return out


# -- repair -----------------------------------------------------------------------------

def _given_key(from_stdin: bool, from_file: str | None) -> str | None:
    if from_stdin:
        return sys.stdin.readline().strip()
    if from_file:
        path = Path(from_file)
        kr.check_private(path)
        return path.read_text().strip()
    return None


def unfinished_import_text(data_dir: Path) -> str | None:
    """Refusal text while an import (or a restore) is unfinished; ``None`` when the ring may be changed."""
    from kompany.core.restore_cli import read_mark
    from kompany.state import import_state

    progress = import_state.read_progress(Path(data_dir))
    flow = progress.get("flow") if isinstance(progress, dict) else None
    if flow == "import" or read_mark(Path(data_dir)) is not None:
        return ("an import or a restore in this folder has not finished: start Kompany once (it finishes or puts the "
                "files back); if it is an import into an empty folder, run `kompany import` again. Nothing was changed")
    return None


def repair(data_dir: Path, *, from_stdin: bool = False, from_file: str | None = None, confirm=None) -> dict:
    """Connect key ring, key file and database again (design section 6, ``kompany vault repair``)."""
    from kompany.core.engine_parts.ops import _HeldConnection
    from kompany.state import import_state
    from kompany.state.audit import AuditLog
    from kompany.state.backup import BackupManager

    data_dir = Path(data_dir)
    given = _given_key(from_stdin, from_file)
    if given is not None and not kr.is_valid_key(given):
        raise VaultCommandRefused("the key that was given is not a valid vault key; nothing was changed")
    refused = unfinished_import_text(data_dir)
    if refused:
        raise VaultCommandRefused(refused)
    try:
        old_ring = kr.load_keyring(data_dir)
        ring_state = "sound" if old_ring is not None else "missing"
    except kr.KeyringError as exc:
        if exc.kind == "permissions":
            raise VaultCommandRefused(str(exc)) from exc
        old_ring, ring_state = None, "unreadable"
    if ring_state == "unreadable":
        sentence = ("I understand that the list of retired keys is lost and that backups under keys that cannot "
                    "be found any more stay unreadable")
        if confirm is None or confirm(sentence) != sentence:
            raise VaultCommandRefused("the key ring cannot be read, so which keys were retired is not known any "
                                      "more. Run the repair at a terminal and confirm; nothing was changed")
    with folder_alone(data_dir) as held:
        refused = unfinished_import_text(data_dir)
        if refused:
            raise VaultCommandRefused(refused)
        conn = held.conn
        rows = _rows(conn)
        fp = kr.db_fingerprint(conn)
        candidates: list[tuple[str, str]] = []
        if old_ring is not None:
            candidates += [(f"key ring ({e['status']})", e["key"]) for e in kr.usable(old_ring)
                           if e["status"] in ("current", "previous")]
        file_key = kr.read_key_file(data_dir)
        if file_key and kr.is_valid_key(file_key):
            candidates.append(("key file", file_key))
        env = os.environ.get("KOMPANY_VAULT_KEY", "").strip()
        if env and kr.is_valid_key(env):
            candidates.append(("environment", env))
        if given:
            candidates.append(("given", given))
        retired = {e["fingerprint"] for e in (old_ring or {"keys": []})["keys"] if e["status"] in ("retired", "retiring")}
        fits = []
        for source, key in candidates:
            fpk = key_fingerprint(key)
            if fpk in retired:
                continue
            ok = _opens_all(key, rows) if rows else (fp is None or fp == fpk)
            if ok and all(k != key for _s, k in fits):
                fits.append((source, key))
        if not fits:
            some = [s for s, k in candidates if rows and any(_opens_one(k, t) for _n, t in rows)]
            raise VaultCommandRefused(
                "no key opens every stored credential" + (" (some keys open only a part: the vault is mixed; set "
                                                          "the entries that do not open again with "
                                                          "`kompany credential-set <name>`, or delete them, then "
                                                          "run the repair again)" if some else "")
                + ". Nothing was changed. Looked at: " + (", ".join(s for s, _ in candidates) or "no key at all"))
        source, key = fits[0]
        BackupManager(data_dir).create_backup(label="before-vault-repair", kind="auto", source=conn)
        if kr.keyring_path(data_dir).exists():
            aside = kr.keyring_path(data_dir).with_name(
                f"{kr.KEYRING_FILENAME}.replaced-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%f')}")
            kr.write_private_atomic(aside, kr.keyring_path(data_dir).read_bytes())
        ring = kr.new_ring(key, source)
        for other_source, other in candidates:
            fpo = key_fingerprint(other)
            if other != key and fpo not in retired and kr.find(ring, fpo) is None:
                ring["keys"].append(kr.entry(other, other_source, "previous"))
        for e in (old_ring or {"keys": []})["keys"]:
            if e["status"] in ("retired", "retiring") and kr.find(ring, e["fingerprint"]) is None:
                ring["keys"].append(dict(e))
        if old_ring is not None:
            ring["saved_files"] = old_ring.get("saved_files", [])
        kr.save_keyring(data_dir, ring)
        kr.set_key_file(data_dir, key)
        kr.write_db_fingerprint(conn, key)
        moved_progress = None
        progress_path = data_dir / ".vault-rotation.json"
        progress = import_state.read_progress(data_dir)
        if isinstance(progress, dict) and progress.get("flow") == "unreadable":
            aside = data_dir / (".vault-rotation.json.unreadable-"
                                + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f"))
            os.replace(progress_path, aside)
            kr._fsync_folder(data_dir)
            moved_progress = aside.name
        AuditLog(_HeldConnection(conn)).record(
            "credential_vault.repaired", "The key ring was connected to the data again",
            detail={"current": kr.key_id(key_fingerprint(key)), "source": source, "ring_was": ring_state,
                    "progress_file_aside": moved_progress})
    return {"current": kr.key_id(key_fingerprint(key)), "source": source, "ring_was": ring_state,
            "previous": [kr.key_id(e["fingerprint"]) for e in ring["keys"] if e["status"] == "previous"],
            "progress_file_aside": moved_progress}


def _opens_one(key: str, token) -> bool:
    try:
        Fernet(key.encode("utf-8")).decrypt(token)
    except (InvalidToken, ValueError, TypeError):
        return False
    return True
