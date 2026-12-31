"""An import changes a data folder completely or not at all (design v10 section 9, table E3 to E7).

The files of an import are listed in the progress file (``.vault-rotation.json``, flow ``import``)
before any of them is touched: name, whether it was there, SHA-256 before and after. The originals are
copied into ``.kompany-import-<number>/`` (0700, same disk). The database comes last. The boundary is
the import's number in the database (``company_config.import_id``):

* not there: :func:`settle` puts every original back and removes what the import added, after checking
  that each file is one of the two known versions; a file somebody changed stops it, nothing is removed;
* there: :func:`settle` removes the leftovers of the import.

Both can be cut off and run again with the same result. The progress file holds no key; the folder
with the originals can hold the old key ring and key file, like the data folder itself.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from kompany.state import vault_keyring as kr

PROGRESS_FILENAME = ".vault-rotation.json"
RESTORE_MARK = ".kompany-restore-pending.json"
STAGE_PREFIX = ".kompany-import-"
IMPORT_ID_KEY = "import_id"
DB_FILENAME = "kompany.db"
CONFIG_TABLE = ("CREATE TABLE IF NOT EXISTS company_config (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")


class ImportStopped(RuntimeError):
    """An import is not finished and cannot be settled on its own; the text says what a person does."""


def _sha(path: Path) -> str | None:
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def read_progress(data_dir: Path) -> dict | None:
    """The progress file (any flow); ``{"flow": "unreadable"}`` when it cannot be read."""
    try:
        found = json.loads((Path(data_dir) / PROGRESS_FILENAME).read_text())
        return found if isinstance(found, dict) else {"flow": "unreadable"}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"flow": "unreadable"}


def _write_progress(data_dir: Path, progress: dict) -> None:
    kr.write_private_atomic(data_dir / PROGRESS_FILENAME, json.dumps(progress, indent=2).encode("utf-8"))


def _remove_progress(data_dir: Path) -> None:
    (data_dir / PROGRESS_FILENAME).unlink(missing_ok=True)
    kr._fsync_folder(data_dir)


def _readonly_uri(path: Path, *, immutable: bool = False) -> str:
    """A SQLite read-only URI that survives ``#``, ``?`` and ``%`` in the path."""
    uri = Path(path).absolute().as_uri()
    return uri + "?mode=ro" + ("&immutable=1" if immutable else "")


def number_in_database(data_dir: Path) -> str | None:
    db = Path(data_dir) / DB_FILENAME
    if not db.exists():
        return None
    try:
        wal = db.with_name(db.name + "-wal")
        # No log with content: ``immutable=1`` reads the main file without making -wal/-shm beside it.
        conn = sqlite3.connect(_readonly_uri(db, immutable=not (wal.exists() and wal.stat().st_size)),
                               uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM company_config WHERE key = ?", (IMPORT_ID_KEY,)).fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise ImportStopped(f"an import is not finished and the database cannot be read ({exc}); nothing was "
                            "changed") from exc
    except sqlite3.DatabaseError as exc:
        raise ImportStopped(f"an import is not finished and the database cannot be read ({exc}); nothing was "
                            "changed") from exc
    return row[0] if row else None


def begin(data_dir: Path, import_id: str, files: list[tuple[str, bytes]], *, target: str,
          backup: str | None = None, deferred: list[tuple[str, bytes]] = ()) -> None:
    """Write the list first (fsync), then keep the originals and place the new files, one after the other.

    ``deferred`` files are listed and their originals kept aside now, but their new content is placed
    later by the caller (the database goes before the key file in the import order).
    """
    data_dir = Path(data_dir)
    deferred = list(deferred)
    all_files = list(files) + deferred
    listed, folders = [], []
    for name, content in all_files:
        path = data_dir / name
        old = _sha(path)
        listed.append({"name": name, "existed": old is not None, "old_sha256": old,
                       "new_sha256": hashlib.sha256(content).hexdigest(),
                       "mode": (path.stat().st_mode & 0o777) if old is not None else None})
        for parent in reversed(Path(name).parents[:-1]):
            if not (data_dir / parent).exists() and str(parent) not in folders:
                folders.append(str(parent))
    stage = data_dir / f"{STAGE_PREFIX}{import_id}"
    _write_progress(data_dir, {"flow": "import", "import_id": import_id, "target": target, "backup": backup,
                               "started_at": datetime.now(UTC).isoformat(), "stage": stage.name,
                               "files": listed, "folders": folders})
    stage.mkdir(mode=0o700)
    for i, (item, (name, content)) in enumerate(zip(listed, all_files)):
        path = data_dir / name
        if item["existed"]:
            kr.write_private_atomic(stage / str(i), path.read_bytes())
            if _sha(stage / str(i)) != item["old_sha256"]:
                raise OSError(f"{name} changed while it was kept aside")
        if i >= len(files):
            continue   # deferred: the caller places it after the database
        path.parent.mkdir(parents=True, exist_ok=True)
        kr.write_private_atomic(path, content)


def _roll_back(data_dir: Path, progress: dict) -> None:
    stage = data_dir / str(progress["stage"])
    todo = []
    for i, item in enumerate(progress["files"]):    # check all first: a surprise changes nothing
        path = data_dir / item["name"]
        now = _sha(path)
        if now == item["old_sha256"]:
            continue
        if now != item["new_sha256"]:
            raise ImportStopped(f"an import was cut off, and {path} was changed since then (or is gone); it is "
                                f"not put back on its own. The files from before are in {stage}. Look at it, put "
                                "the right version in place, then start Kompany again. Nothing was changed")
        if item["existed"] and _sha(stage / str(i)) != item["old_sha256"]:
            raise ImportStopped(f"an import was cut off, and the kept version of {path} in {stage} is not the "
                                "one that was noted; nothing was changed")
        todo.append((path, item, stage / str(i)))
    for path, item, kept in todo:
        if item["existed"]:
            kr.write_private_atomic(path, kept.read_bytes())
            os.chmod(path, item["mode"])
        else:
            path.unlink()
            kr._fsync_folder(path.parent)
    for item in progress["files"]:                  # half-written temporary files of the import itself
        path = data_dir / item["name"]
        for left in path.parent.glob(f"{path.name}.tmp-*"):
            left.unlink(missing_ok=True)
    for folder in reversed(progress.get("folders", [])):
        with contextlib.suppress(OSError):
            (data_dir / folder).rmdir()             # only while empty


def _clean_up(data_dir: Path, progress: dict) -> None:
    backup = progress.get("backup")
    if backup:                                      # the bundle's database, prepared for the restore
        for suffix in (".db", ".json"):
            (data_dir / "backups" / f"{backup}{suffix}").unlink(missing_ok=True)
    (data_dir / f"{DB_FILENAME}.importing").unlink(missing_ok=True)
    stage = data_dir / str(progress["stage"])
    if stage.name.startswith(STAGE_PREFIX) and stage.parent == data_dir:
        shutil.rmtree(stage, ignore_errors=True)
        if stage.exists():
            raise ImportStopped(f"{stage} cannot be removed; remove it and start again")
    _remove_progress(data_dir)


def settle(data_dir: Path, *, starting: bool = True) -> str | None:
    """Finish or undo an import that was cut off. Call with the folder held alone, after the check of a
    cut-off restore. Returns a text, ``None`` when there is no import; raises :class:`ImportStopped`
    when Kompany must not start."""
    data_dir = Path(data_dir)
    progress = read_progress(data_dir)
    if progress is None or progress.get("flow") != "import":
        return None
    if (data_dir / RESTORE_MARK).exists():
        raise ImportStopped("the database part of an import is not checked yet; start Kompany once (it checks "
                            "again) or run the command it names. Nothing was changed")
    if number_in_database(data_dir) == progress["import_id"]:
        (data_dir / ".exported.json").unlink(missing_ok=True)
        _clean_up(data_dir, progress)
        return "the last import had already changed the database; it is finished now"
    if starting and progress.get("target") == "empty":
        raise ImportStopped("an import into this folder was cut off before its database was in place. Kompany does "
                            "not start and does not make a new key: run `kompany import <bundle>` again")
    _roll_back(data_dir, progress)
    _clean_up(data_dir, progress)
    return "the last import did not happen; every file is as it was before. Run the import again"


def finish_without_database(data_dir: Path) -> None:
    """A bundle without a database: its files are in place, only the leftovers go."""
    progress = read_progress(data_dir)
    if progress is not None and progress.get("flow") == "import":
        (data_dir / ".exported.json").unlink(missing_ok=True)
        _clean_up(data_dir, progress)
