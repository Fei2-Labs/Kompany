"""Workspace registry — one isolated data dir per brand (issue #15).

Decision A: a workspace IS a data dir. Each brand keeps its own DB,
credential vault, ledger, and integration credentials — hard isolation,
nothing is ever shared across workspaces. This module only manages the
*registry* (which dirs exist + which one is active); it never touches
the data inside a workspace.

Registry file: ``~/.kompany-workspaces.json`` — deliberately OUTSIDE any
workspace data dir so switching never moves the registry itself. Shape::

    {
      "active": "default",
      "workspaces": {
        "default": {"data_dir": "~/.kompany", "label": "Default",
                     "created_at": "..."}
      }
    }

Precedence contract (must match ``KompanySettings.load``):

1. ``KOMPANY_DATA_DIR`` env — explicit override, registry is BYPASSED
   entirely (the daemon plist pins a brand this way; one plist per
   brand for multi-brand daemons, future work).
2. The active workspace's ``data_dir`` from this registry.
3. ``~/.kompany`` default.

A ``data_dir`` key inside the chosen workspace's ``config.yaml`` still
applies after step 2/3 (issue #21 behaviour is unchanged).

Tests override the registry location via ``KOMPANY_WORKSPACES_FILE``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everywhere but Windows
    msvcrt = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DEFAULT_REGISTRY_FILE = "~/.kompany-workspaces.json"
DEFAULT_WORKSPACES_ROOT = "~/.kompany-workspaces"
DEFAULT_WORKSPACE_NAME = "default"
DEFAULT_DATA_DIR = "~/.kompany"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class WorkspaceError(ValueError):
    """Invalid workspace operation (unknown name, duplicate, bad name)."""


def registry_path() -> Path:
    """Registry file location (``KOMPANY_WORKSPACES_FILE`` overrides)."""
    override = os.environ.get("KOMPANY_WORKSPACES_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(DEFAULT_REGISTRY_FILE).expanduser()


def _seed_registry() -> dict[str, Any]:
    """Fresh registry: the legacy single data dir becomes ``default``."""
    return {
        "active": DEFAULT_WORKSPACE_NAME,
        "workspaces": {
            DEFAULT_WORKSPACE_NAME: {
                "data_dir": DEFAULT_DATA_DIR,
                "label": "Default",
                "created_at": datetime.now(UTC).isoformat(),
            },
        },
    }


def load_registry() -> dict[str, Any]:
    """Read the registry, seeding the default migration when missing.

    Read-only: the seed is returned in memory; the file is only written
    by mutating ops (register/set_active/remove). A corrupt registry
    file also falls back to the seed rather than crashing engine boot.
    """
    path = registry_path()
    if not path.exists():
        return _seed_registry()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):  # ValueError: broken JSON, or not UTF-8
        return _seed_registry()
    if not isinstance(data, dict) or not isinstance(data.get("workspaces"), dict):
        return _seed_registry()
    if not data["workspaces"]:
        return _seed_registry()
    if not _active_is_listed(data):
        data["active"] = next(iter(data["workspaces"]))
    return data


def _active_is_listed(data: dict[str, Any]) -> bool:
    active = data.get("active")  # a hand-damaged list can hold a list or an object here
    return isinstance(active, str) and active in data["workspaces"]


# -- one lock beside the list, for everything that changes it --------------------------

#: Seconds a change waits for another program that is changing the list.
LIST_LOCK_WAIT = 30.0
_list_lock_held = threading.local()


def _try_lock(fd: int) -> bool | None:
    """Lock ``fd`` alone, without waiting: ``True`` locked, ``False`` held elsewhere,
    ``None`` when this system or file system has no file locks."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            return False
        except OSError:
            return None
        return True
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    return None


def _take_list_lock(lock: Path) -> Callable[[], None] | None:
    """Take the lock file and return its release; ``None`` while another program has it."""
    try:
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:  # a run that failed just removed the folder it had made
        return None
    keep = False
    try:
        got = _try_lock(fd)
        if got:
            # The holder before removed its lock file: only the file now at this name counts.
            here = os.fstat(fd)
            try:
                there = os.stat(lock)
            except FileNotFoundError:
                return None
            if (here.st_dev, here.st_ino) != (there.st_dev, there.st_ino):
                return None
            keep = True

            def release() -> None:
                with contextlib.suppress(OSError):  # Windows keeps an open file: it stays, unlocked
                    os.unlink(lock)
                os.close(fd)

            return release
        if got is False:
            return None
    finally:
        if not keep:
            os.close(fd)
    # No file locks here: a file that only one program can create.
    with contextlib.suppress(OSError):
        os.unlink(lock)
    held = _held_file(lock)
    try:
        os.close(os.open(str(held), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except (FileExistsError, FileNotFoundError):
        return None

    def release_file() -> None:
        with contextlib.suppress(OSError):
            os.unlink(held)

    return release_file


def _held_file(lock: Path) -> Path:
    return lock.with_name(lock.name + "-held")


def _remove_empty(folders: list[Path]) -> None:
    for folder in sorted(set(folders), key=lambda p: len(p.parts), reverse=True):
        with contextlib.suppress(OSError):
            folder.rmdir()  # only when empty: whatever else appeared there stays


@contextlib.contextmanager
def _changing_list(doing: str) -> Iterator[None]:
    """Hold the list from reading it to writing it, and through the clean-up of a failure.

    Every change (register, create, remove, switch) decides inside this
    lock, so two programs never overwrite or clean up each other's work.
    A failure to write is a plain refusal.
    """
    if getattr(_list_lock_held, "yes", False):  # create registers inside its own lock
        yield
        return
    path = registry_path()
    lock = path.with_name(path.name + ".lock")
    made: list[Path] = []
    deadline = time.monotonic() + LIST_LOCK_WAIT
    release = None
    try:
        try:
            while release is None:
                made += _missing_parents(lock.parent)
                lock.parent.mkdir(parents=True, exist_ok=True)
                release = _take_list_lock(lock)
                if release is None:
                    if time.monotonic() >= deadline:
                        held = _held_file(lock)
                        hint = (f" If no other Kompany program runs, remove {held}." if held.exists() else "")
                        raise WorkspaceError(
                            f"Another program is changing the workspace list {path}.{hint} Try again. "
                            f"Nothing was {doing}.")
                    time.sleep(0.02)
        except OSError as exc:
            raise WorkspaceError(
                f"The workspace list {path} cannot be locked for a change ({type(exc).__name__}: {exc}). "
                f"Nothing was {doing}.") from exc
        _list_lock_held.yes = True
        try:
            yield
        except OSError as exc:
            raise WorkspaceError(
                f"The workspace list {path} could not be changed ({type(exc).__name__}: {exc}). "
                f"Nothing was {doing}.") from exc
        finally:
            _list_lock_held.yes = False
    finally:
        if release is not None:
            release()
        _remove_empty(made)


def _registry_tmp_path(path: Path | None = None) -> Path:
    """Temporary name for a new list; carries the process number, so two processes never share it."""
    path = path or registry_path()
    return path.with_name(f"{path.name}.{os.getpid()}.tmp")


def _save_registry(data: dict[str, Any]) -> None:
    """Write the list whole or not at all: 0600, fsync, replace, fsync of the folder.

    Once the replace is done the change is in: a folder that cannot be
    synced (always so on Windows) is only logged, never reported as a failure.
    """
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _registry_tmp_path(path)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        log.info("The workspace list is written; its folder could not be synced (%s)", type(exc).__name__)


def _registry_for_write(doing: str) -> dict[str, Any]:
    """The list an action that writes it starts from.

    A list that cannot be read or has a wrong shape is refused, and its file
    keeps every byte; only a list that does not exist starts from the default.
    """
    data, problem = _registry_snapshot()
    if problem:
        raise WorkspaceError(f"{problem}. Repair or remove the workspace list first. Nothing was {doing}.")
    return data if data is not None else _seed_registry()


def _entry_payload(name: str, entry: dict[str, Any], active: str) -> dict[str, Any]:
    return {
        "name": name,
        "label": entry.get("label") or name,
        "data_dir": str(Path(str(entry.get("data_dir", ""))).expanduser()),
        "created_at": entry.get("created_at"),
        "active": name == active,
    }


def workspaces_list() -> dict[str, Any]:
    """Canonical list payload — identical across CLI/REST/MCP/SDK.

    ``env_override`` flags that ``KOMPANY_DATA_DIR`` is set, i.e. the
    registry's active entry is currently being bypassed.
    """
    data = load_registry()
    active = data["active"]
    return {
        "active": active,
        "env_override": bool(os.environ.get("KOMPANY_DATA_DIR", "").strip()),
        "workspaces": [
            _entry_payload(name, entry, active)
            for name, entry in sorted(data["workspaces"].items())
        ],
    }


#: Kept in a list entry when the workspace is created or switched to: like the
#: mark file, it requires a login for local approvals. Mark or note is enough,
#: so deleting the mark file alone does not turn local approval back on.
LIST_NOTE_KEY = "needs_login_since"


def register(name: str, data_dir: str | Path, label: str = "", *,
             needs_login_note: bool = False) -> dict[str, Any]:
    """Add a workspace entry pointing at ``data_dir``. Does not mkdir."""
    if not _NAME_RE.match(name):
        raise WorkspaceError(
            f"Invalid workspace name {name!r}: use lowercase letters, "
            "digits, '-' or '_' (max 64 chars)."
        )
    with _changing_list("registered"):
        data = _registry_for_write("registered")
        if name in data["workspaces"]:
            raise WorkspaceError(f"Workspace {name!r} already exists.")
        entry = {
            "data_dir": str(data_dir),
            "label": label or name,
            "created_at": datetime.now(UTC).isoformat(),
        }
        if needs_login_note:
            entry[LIST_NOTE_KEY] = entry["created_at"]
        data["workspaces"][name] = entry
        _save_registry(data)
    return _entry_payload(name, entry, data["active"])


#: Written into a workspace's data folder when it is created or switched to.
#: While no dashboard login is set up there, nothing can be approved in that
#: workspace from this machine without a login (``_local_mode_refusal``).
NEEDS_LOGIN_FILENAME = ".local-approval-needs-login"
_NEEDS_LOGIN_TEXT = (
    "This workspace was created or switched to on this machine. Local approval without a "
    "dashboard login is off here until a login is set up in this workspace.\n"
)


def mark_needs_login(data_dir: str | Path, *, doing: str = "switched") -> None:
    """Turn local approval without login off for ``data_dir``; raises when it cannot."""
    folder = Path(str(data_dir)).expanduser()
    try:
        from kompany.core.data_folder import create_data_folder

        create_data_folder(folder)
        (folder / NEEDS_LOGIN_FILENAME).write_text(_NEEDS_LOGIN_TEXT)
    except OSError as exc:
        raise WorkspaceError(
            f"Could not prepare the workspace folder {folder}: {exc}. Nothing was {doing}."
        ) from exc


def needs_login(data_dir: str | Path) -> bool:
    return os.path.exists(Path(str(data_dir)).expanduser() / NEEDS_LOGIN_FILENAME)


def effective_data_dir(folder: str | Path) -> Path:
    """The folder the engine really uses for the registered folder ``folder``.

    A ``data_dir`` key in the folder's own ``config.yaml`` redirects it (as
    ``KompanySettings.load`` does). ``KOMPANY_DATA_DIR`` is not looked at:
    it pins only the process that has it, never another registered
    workspace; :func:`current_data_dir` is the folder of this process.
    """
    base = Path(str(folder)).expanduser()
    config = base / "config.yaml"
    try:
        import yaml

        data = yaml.safe_load(config.read_text()) if config.is_file() else None
    except Exception:  # noqa: BLE001 — an unreadable config: the folder itself
        data = None
    if isinstance(data, dict) and data.get("data_dir"):
        return Path(str(data["data_dir"])).expanduser()
    return base


def current_data_dir() -> Path:
    """The folder this process uses: ``KOMPANY_DATA_DIR``, else the active workspace and its redirect."""
    env = os.environ.get("KOMPANY_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return effective_data_dir(resolve_data_dir())


def set_active(name: str) -> dict[str, Any]:
    """Mark ``name`` as the active workspace and persist the registry.

    The registered folder and the folder really used (a ``data_dir`` in its
    ``config.yaml``) are marked first (:func:`mark_needs_login`).
    """
    with _changing_list("switched"):
        data = _registry_for_write("switched")
        if name not in data["workspaces"]:
            known = ", ".join(sorted(data["workspaces"]))
            raise WorkspaceError(f"Unknown workspace {name!r}. Known: {known}.")
        folder = data["workspaces"][name]["data_dir"]
        mark_needs_login(folder)
        redirected = effective_data_dir(folder)
        if redirected != Path(str(folder)).expanduser():
            mark_needs_login(redirected)
        data["workspaces"][name].setdefault(LIST_NOTE_KEY, datetime.now(UTC).isoformat())
        data["active"] = name
        _save_registry(data)
    return _entry_payload(name, data["workspaces"][name], name)


# -- the whole computer: was a login ever set here? (part B) --------------------------

LOGIN_SEEN_FILENAME = ".kompany-login-seen.json"


def login_seen_path() -> Path:
    """Next to the workspace list; holds when and where, never a token."""
    return registry_path().parent / LOGIN_SEEN_FILENAME


def _registry_snapshot() -> tuple[dict[str, Any] | None, str | None]:
    """One read of the workspace list: ``(data, problem)``; ``(None, None)`` when there is none.

    Every decision reads the list once and passes this on, so a list that
    changes or breaks in between gives the plain refusal, never an exception.
    """
    path = registry_path()
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:  # ValueError: not UTF-8 (UnicodeDecodeError)
        return None, f"the workspace list {path} cannot be read ({type(exc).__name__})"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, f"the workspace list {path} cannot be read ({type(exc).__name__})"
    if not isinstance(data, dict) or not isinstance(data.get("workspaces"), dict) or not data["workspaces"]:
        return None, f"the workspace list {path} has a wrong shape"
    if not all(isinstance(v, dict) and v.get("data_dir") for v in data["workspaces"].values()):
        return None, f"the workspace list {path} has an entry without a data folder"
    if not _active_is_listed(data):
        return None, f"the workspace list {path} names an active workspace ({data.get('active')!r}) that is not in it"
    return data, None


def registry_problem() -> str | None:
    """What is wrong with an existing workspace list; ``None`` when it is sound or absent."""
    return _registry_snapshot()[1]


_LOGIN_QUERIES = (
    ("company_config", "SELECT 1 FROM company_config WHERE key = 'dashboard_token_seen'"),
    ("credential_vault", "SELECT 1 FROM credential_vault WHERE name = 'web_dashboard_token'"),
)


def _login_rows(uri: str) -> bool:
    import sqlite3

    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return any(t in tables and conn.execute(q).fetchone() for t, q in _LOGIN_QUERIES)
    finally:
        conn.close()


def _stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


class _Unknown(Exception):
    """The database cannot be read without changing something: counts as unknown."""


SCAN_COPIES_DIRNAME = ".login-scan"
_SCAN_PREFIX = "kompany-login-scan-"


def _scan_copies_root(own: Path | None) -> Path:
    """Fixed 0700 folder for the private copies, inside this process's own data folder (never /tmp)."""
    if own is None or not own.is_dir():
        raise _Unknown("its last writes can only be read from a private copy, and that has no place: the data "
                       f"folder in use here ({own}) does not exist yet")
    root = own / SCAN_COPIES_DIRNAME
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
    except OSError as exc:
        raise _Unknown("its last writes can only be read from a private copy, and that cannot be made in "
                       f"{root} ({type(exc).__name__})") from None
    return root


#: Seconds: a copy this young may belong to a scan that has not locked it yet; one this
#: old belongs to no scan, also where files cannot be locked.
_SCAN_YOUNG, _SCAN_OLD = 10, 3600


def _remove_old_scan_copies(root: Path) -> None:
    """Remove copies that earlier scans left behind (a process stopped mid-scan).

    A scan holds an exclusive lock on its folder's ``lock`` file while it
    runs; a folder whose lock can be taken belongs to no running scan. Where
    files cannot be locked, or the lock file is missing, only the age tells.
    """
    import shutil

    for leftover in root.glob(_SCAN_PREFIX + "*"):
        with contextlib.suppress(OSError):
            age = time.time() - leftover.stat().st_mtime
            if age < _SCAN_YOUNG:
                continue
            free: bool | None = None
            with contextlib.suppress(FileNotFoundError):
                fd = os.open(str(leftover / "lock"), os.O_RDWR)
                try:
                    free = _try_lock(fd)
                finally:
                    os.close(fd)
            if free or (free is None and age > _SCAN_OLD):
                shutil.rmtree(leftover, ignore_errors=True)


def _login_in_private_copy(db: Path, wal: Path, copies_root: Path) -> bool:
    """Read a database whose WAL file has content from a private copy (0700, removed at once).

    Opening the original would write its ``-shm`` file (or make one); the
    copy is taken only when neither file changed while it was copied.
    """
    import shutil
    import tempfile

    for _attempt in range(2):
        before = (_stat_key(db), _stat_key(wal))
        scratch = Path(tempfile.mkdtemp(prefix=_SCAN_PREFIX, dir=copies_root))  # 0700
        fd = os.open(str(scratch / "lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _try_lock(fd)  # tells other scans that this copy is in use
            shutil.copyfile(db, scratch / "kompany.db")
            if before[1] is not None:
                shutil.copyfile(wal, scratch / "kompany.db-wal")
            if (_stat_key(db), _stat_key(wal)) != before:
                continue
            return _login_rows((scratch / "kompany.db").as_uri())
        finally:
            os.close(fd)  # first: Windows removes no open file
            shutil.rmtree(scratch, ignore_errors=True)
    raise _Unknown("its database changed while it was read")


def _db_login(db: Path, *, own: bool = False, copies_root: Path | None = None) -> bool:
    """Whether the database ``db`` notes a login.

    The folder of this process (``own``) is read with a plain read-only
    connection: its ``-shm`` is this process's own, and a copy would change
    under its own writes. In another workspace no file content and no
    modification time is changed:

    * WAL mode, no WAL file or an empty one: ``immutable=1`` (no lock, no ``-shm``, no ``-wal``).
    * A WAL file with content (a program has it open, or one stopped): a private copy
      in ``copies_root``, never the main file alone.
    * Rollback mode: ``mode=ro`` (a shared lock only; a hot journal is an error, so unknown).
    """
    if own:
        return _login_rows(db.absolute().as_uri() + "?mode=ro")
    wal = db.with_name(db.name + "-wal")
    with db.open("rb") as fh:
        header = fh.read(100)
    wal_mode = len(header) >= 20 and header[18] == 2 and header[19] == 2
    wal_key = _stat_key(wal)
    if wal_key is not None and wal_key[0] > 0:
        return _login_in_private_copy(db, wal, _scan_copies_root(copies_root))
    uri = db.absolute().as_uri() + ("?immutable=1" if wal_mode else "?mode=ro")
    found = _login_rows(uri)
    after = _stat_key(wal)
    if after is not None and after[0] > 0 and wal_mode:  # a writer began meanwhile: read what it wrote
        return found or _login_in_private_copy(db, wal, _scan_copies_root(copies_root))
    return found


def _folder_login(folder: Path, *, own: bool = False, copies_root: Path | None = None) -> str:
    """``seen``, ``none`` or ``unknown: <why>`` for one data folder; reads only, never migrates.

    Whatever goes wrong is "unknown", never an exception: also a database that
    a restore in this process guards (``GuardedFileOpened``).
    """
    if not os.path.isdir(folder):
        return "unknown: the folder is not there (not mounted?)"
    config = folder / "config.yaml"
    try:
        if config.is_file():
            import yaml

            data = yaml.safe_load(config.read_text())
            if isinstance(data, dict) and data.get("web_dashboard_token"):
                return "seen"
    except Exception:  # noqa: BLE001
        return "unknown: its config.yaml cannot be read"
    db = folder / "kompany.db"
    try:
        if not db.exists():
            return "none"
        return "seen" if _db_login(db, own=own, copies_root=copies_root) else "none"
    except _Unknown as exc:
        return f"unknown: {exc}"
    except Exception as exc:  # noqa: BLE001 — see above
        return f"unknown: its database cannot be read ({type(exc).__name__}: {exc})"


def _registered_folders(data: dict[str, Any]) -> list[tuple[str, Path]]:
    """``(name, folder)`` for every registered folder and the folder its own ``config.yaml`` redirects to."""
    out: list[tuple[str, Path]] = []
    for name, entry in sorted(data["workspaces"].items()):
        registered = Path(str(entry["data_dir"])).expanduser()
        for folder in dict.fromkeys([registered, effective_data_dir(registered)]):
            out.append((name, folder))
    return out


def _same_folder_key(folder: Path) -> tuple:
    from kompany.core.data_folder import folder_key

    return folder_key(folder)


def _folders_to_look_at(data: dict[str, Any] | None) -> list[tuple[str, Path]]:
    """Every registered folder, and always the default folder ``~/.kompany`` with its redirect.

    The default folder is a workspace of this computer whether or not a list
    exists or names it (:func:`load_registry` reports it when there is no
    list). A default folder that is not there was never used.
    """
    out = _registered_folders(data) if data is not None else []
    default = Path(DEFAULT_DATA_DIR).expanduser()
    if os.path.lexists(default):
        known = {_same_folder_key(f) for _, f in out}
        listed = data is not None and DEFAULT_WORKSPACE_NAME in data["workspaces"]
        name = f"the default folder ({default})" if listed else DEFAULT_WORKSPACE_NAME
        for folder in dict.fromkeys([default, effective_data_dir(default)]):
            if _same_folder_key(folder) not in known:
                out.append((name, folder))
    return out


def _open_in_this_process(folder: Path) -> bool:
    """Whether an engine of this process has the folder's database open.

    Such a database is read through SQLite only: opening and closing the file
    in any other way drops this process's SQLite locks on it.
    """
    from kompany.core import data_folder

    known = data_folder._FOLDERS.get(data_folder.folder_key(folder))
    return known is not None and any(getattr(d, "_conn", None) is not None for d in list(known.databases))


def machine_login_state(current: str | Path | None = None,
                        snapshot: tuple[dict[str, Any] | None, str | None] | None = None) -> dict[str, Any]:
    """Look at every registered workspace (both folders) and the folder this engine uses.

    ``seen``: where a login was seen; ``unknown``: what cannot be read;
    ``marked``: workspaces whose folder carries the mark of a create or switch.
    Each registered folder is worked out by its own ``config.yaml``, never by
    the ``KOMPANY_DATA_DIR`` of this process. The default folder is always
    looked at (:func:`_folders_to_look_at`).
    """
    data, problem = snapshot if snapshot is not None else _registry_snapshot()
    state: dict[str, Any] = {"seen": [], "unknown": [], "marked": [], "problem": problem}
    if os.environ.get("WEB_DASHBOARD_TOKEN", "").strip():
        state["seen"].append("the start settings (WEB_DASHBOARD_TOKEN)")
    if problem:
        return state
    if current is None:
        try:
            current = current_data_dir()
        except Exception:  # noqa: BLE001 — the registered folders are still looked at
            current = None
    folders = _folders_to_look_at(data)
    here = Path(str(current)).expanduser() if current is not None else None
    own = _same_folder_key(here) if here is not None else None
    if here is not None and own not in {_same_folder_key(f) for _, f in folders}:
        folders.append((f"the folder in use ({here})", here))
    if here is not None and os.path.isdir(here / SCAN_COPIES_DIRNAME):
        with contextlib.suppress(OSError):
            _remove_old_scan_copies(here / SCAN_COPIES_DIRNAME)
    for name, folder in folders:
        is_own = (own is not None and _same_folder_key(folder) == own) or _open_in_this_process(folder)
        verdict = _folder_login(folder, own=is_own, copies_root=here)
        if verdict == "seen":
            state["seen"].append(name)
        elif verdict.startswith("unknown"):
            state["unknown"].append({"workspace": name, "folder": str(folder), "why": verdict[9:]})
        if data is not None and name in data["workspaces"] and (
                needs_login(folder) or data["workspaces"][name].get(LIST_NOTE_KEY)):
            state["marked"].append(name)
    state["seen"] = list(dict.fromkeys(state["seen"]))
    state["marked"] = list(dict.fromkeys(state["marked"]))
    return state


def record_login_seen(where: str) -> bool:
    """Remember for the whole computer that a login was set (once; 0600; no token). True when new."""
    path = login_seen_path()
    if path.exists():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return False
    with os.fdopen(fd, "w") as fh:
        json.dump({"since": datetime.now(UTC).isoformat(), "workspace": where}, fh)
    return True


def login_seen_record() -> dict | None:
    try:
        return json.loads(login_seen_path().read_text())
    except (OSError, ValueError):
        return {"workspace": "unknown"} if login_seen_path().exists() else None


def _marked_reason(here: Path, data: dict[str, Any] | None) -> str | None:
    """The workspace whose mark or note turns local approval off here, by name and folder.

    First the registered workspace of the folder in use, then the active
    workspace (which also counts for an engine that is pinned to another
    folder). Only when neither has a name here is it "this workspace".
    """
    if data is None:
        return f"this workspace ({here})" if needs_login(here) else None
    registered = _registered_folders(data)
    here_key = _same_folder_key(here)
    names = [n for n, f in registered if _same_folder_key(f) == here_key] + [data["active"]]
    for name in dict.fromkeys(names):
        entry = data["workspaces"][name]
        for folder in [f for n, f in registered if n == name]:
            if needs_login(folder):
                return f"workspace {name} ({folder})"
        if entry.get(LIST_NOTE_KEY):
            return f"workspace {name} ({Path(str(entry['data_dir'])).expanduser()})"
    if needs_login(here):
        return f"this workspace ({here})"
    return None


def local_approval_blocker(effective_dir: str | Path, login_steps: str) -> str | None:
    """Why local approval without a login is off for this folder; ``None`` when it may go on.

    Cheap: reads the workspace list, a small file, and the registered
    folders' databases read-only. What cannot be read counts as unknown,
    never as "no login".
    """
    here = Path(str(effective_dir)).expanduser()
    set_here = (f"Set a login in this workspace: {login_steps} "
                f"(for this data folder run the command with KOMPANY_DATA_DIR={here}).")
    snapshot = _registry_snapshot()
    data, problem = snapshot
    if problem:
        return (f"{problem}; until it is repaired, nothing can be approved here without a login. Log in, "
                f"or repair or remove the workspace list. {set_here}")
    marked = _marked_reason(here, data)
    if marked:
        return (f"{marked} was created or switched to on this machine, so nothing can be approved here "
                f"without a login until one is set up in this workspace. {set_here}")
    record = login_seen_record()
    if record is not None:
        return (f"a login has been set on this computer (in workspace {record.get('workspace')}), so nothing "
                f"can be approved without a login in any workspace here. {set_here}")
    state = machine_login_state(here, snapshot)
    if state["seen"]:
        record_login_seen(state["seen"][0])
        return (f"a login has been set on this computer (in workspace {state['seen'][0]}), so nothing can be "
                f"approved without a login in any workspace here. {set_here}")
    if state["unknown"]:
        first = state["unknown"][0]
        listed = data is not None and first["workspace"] in data["workspaces"]
        ways = ("Mount the folder, set a login, or remove the workspace from the list." if listed
                else "Mount or repair the folder, or set a login.")
        return (f"workspace {first['workspace']} ({first['folder']}) cannot be checked: {first['why']}. Until it "
                f"is clear whether a login was set there, nothing can be approved here without a login. {ways} "
                f"{set_here}")
    return None


def remove(name: str) -> dict[str, Any]:
    """Remove the registry ENTRY only — the data dir is never deleted.

    The active workspace cannot be removed (switch away first); the
    brand's vault/ledger/DB stay on disk for re-registration.
    """
    with _changing_list("removed"):
        data = _registry_for_write("removed")
        if name not in data["workspaces"]:
            known = ", ".join(sorted(data["workspaces"]))
            raise WorkspaceError(f"Unknown workspace {name!r}. Known: {known}.")
        if name == data["active"]:
            raise WorkspaceError(
                f"Workspace {name!r} is active — switch to another workspace "
                "before removing it."
            )
        entry = data["workspaces"].pop(name)
        _save_registry(data)
    payload = _entry_payload(name, entry, data["active"])
    payload["removed"] = True
    payload["data_kept"] = True
    return payload


def _missing_parents(path: Path) -> list[Path]:
    """``path`` and its parents that do not exist yet, deepest first."""
    missing = []
    for p in [path, *path.parents]:
        if os.path.lexists(p):
            break
        missing.append(p)
    return missing


def _check_reusable(target: Path) -> str | None:
    """A folder that is already there is used only when a stopped create left it.

    That is: a real folder (no symbolic link), owned by this user, mode 0700,
    holding nothing or only the mark. Anything else may be somebody's data.
    Returns what could not be checked: Windows has neither owner numbers nor
    these modes.
    """
    if not os.path.lexists(target):
        return None
    if target.is_symlink():
        raise WorkspaceError(f"The workspace folder {target} is a symbolic link. Nothing was created.")
    if not target.is_dir():
        raise WorkspaceError(f"{target} is there and is not a folder. Nothing was created.")
    st = target.stat()
    has_owner = hasattr(os, "getuid")
    if has_owner and st.st_uid != os.getuid():
        raise WorkspaceError(f"The workspace folder {target} belongs to another user. Nothing was created.")
    inside = sorted(p.name for p in target.iterdir())
    if [n for n in inside if n != NEEDS_LOGIN_FILENAME]:
        shown = ", ".join(inside[:10]) + (", ..." if len(inside) > 10 else "")
        raise WorkspaceError(
            f"The workspace folder {target} is already there and holds: {shown}. It may be data in use; "
            "choose another name, or move the folder away. Nothing was created."
        )
    if not has_owner:
        return (f"The folder {target} was already there; its owner and access rights cannot be checked "
                "on this system.")
    if st.st_mode & 0o777 != 0o700:
        raise WorkspaceError(
            f"The workspace folder {target} is already there with mode {oct(st.st_mode & 0o777)[2:]}, not 700. "
            f"Run: chmod 700 {target}. Nothing was created."
        )
    return None


def marked_folders_not_in_list() -> list[str]:
    """Folders under the workspaces root that carry the mark but are in no list entry (a stopped create)."""
    root = Path(os.environ.get("KOMPANY_WORKSPACES_ROOT", DEFAULT_WORKSPACES_ROOT)).expanduser()
    data, problem = _registry_snapshot()
    if problem:
        return []
    known = {_same_folder_key(f) for _, f in _registered_folders(data if data is not None else _seed_registry())}
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    return [str(c) for c in children
            if c.is_dir() and not c.is_symlink() and needs_login(c) and _same_folder_key(c) not in known]


def create(name: str, label: str = "") -> dict[str, Any]:
    """Create a fresh workspace dir under ``~/.kompany-workspaces/<name>``
    and register it. Onboarding then runs against it after a switch.

    All or nothing: when any step fails, what this run made (the mark, the
    folder, its parents, the list's temporary file and folders) is removed
    again, and only that; a folder or file that was there before is never
    touched. Every failure says "Nothing was created" with the reason.
    """
    root = Path(
        os.environ.get("KOMPANY_WORKSPACES_ROOT", DEFAULT_WORKSPACES_ROOT)
    ).expanduser()
    target = root / name
    if not _NAME_RE.match(name):
        register(name, str(target), label=label)  # raises the plain name error
    with _changing_list("created"):
        return _create_locked(name, target, label)


def _create_locked(name: str, target: Path, label: str) -> dict[str, Any]:
    """:func:`create` while the list is held: what is there now is not another run's half work."""
    reg_tmp = _registry_tmp_path()
    made_dirs = _missing_parents(target)
    mark = target / NEEDS_LOGIN_FILENAME
    mark_was_there = os.path.lexists(mark)
    tmp_was_there = os.path.lexists(reg_tmp)
    unchecked = None
    free = False
    try:
        if name in _registry_for_write("created")["workspaces"]:
            raise WorkspaceError(f"Workspace {name!r} already exists. Nothing was created.")
        free = True
        unchecked = _check_reusable(target)
        # The folder and its mark first; only then the list.
        mark_needs_login(target, doing="created")
        payload = register(name, str(target), label=label, needs_login_note=True)
    except BaseException as exc:
        if free and name in ((_registry_snapshot()[0] or {}).get("workspaces") or {}):
            # Interrupted after the list was replaced: it is created, so its folder stays.
            raise
        if not mark_was_there:
            with contextlib.suppress(OSError):
                mark.unlink()
        if not tmp_was_there:
            with contextlib.suppress(OSError):
                reg_tmp.unlink()
        _remove_empty(made_dirs)
        if isinstance(exc, WorkspaceError):
            text = str(exc)
            raise WorkspaceError(text if "Nothing was created" in text else f"{text} Nothing was created.") from exc
        if isinstance(exc, Exception):
            raise WorkspaceError(
                f"Could not create workspace {name!r}: {type(exc).__name__}: {exc}. Nothing was created."
            ) from exc
        raise
    payload["created"] = True
    if unchecked:
        log.warning("%s", unchecked)
        payload["warnings"] = [unchecked]
    return payload


def active_data_dir() -> Path | None:
    """Active workspace's data dir, or ``None`` when env bypasses it.

    Returns ``None`` when ``KOMPANY_DATA_DIR`` is set (explicit override
    wins — the registry is not consulted at all in that case).
    """
    if os.environ.get("KOMPANY_DATA_DIR", "").strip():
        return None
    data = load_registry()
    entry = data["workspaces"][data["active"]]
    return Path(str(entry["data_dir"])).expanduser()


def resolve_data_dir() -> Path:
    """Full chain: env ``KOMPANY_DATA_DIR`` > active workspace > default.

    Single helper for surfaces that need the engine's data dir without
    booting an engine (sidecar discovery, onboarding status).
    """
    env = os.environ.get("KOMPANY_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    ws = active_data_dir()
    if ws is not None:
        return ws
    return Path(DEFAULT_DATA_DIR).expanduser()
