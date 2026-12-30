"""Guard: while SQLite's exclusive lock is held, nothing in this process opens the database files.

On Linux and macOS, opening and closing a database file once with ordinary
file calls, in the process that holds SQLite's locks, drops all of them
without SQLite noticing (POSIX record locks belong to the process and end
with any close of the file). So while a restore (or a key rotation) holds
the lock, this process must touch ``kompany.db``, ``-wal`` and ``-shm`` only
through SQLite.

:func:`guarded` switches a ``sys.addaudithook`` hook on for those files: it
compares device and inode (``os.stat`` of a path, ``os.fstat`` of a
descriptor), never the spelling, and raises :class:`GuardedFileOpened` for
``open``/``io.open``/``os.open``/``Path.read_bytes``/``os.fdopen``, hard and
symbolic links and ``shutil`` copies. SQLite's own C-level opens and
``os.stat`` are not audited and pass. A hook cannot be removed: it is
installed once and switched with a flag, and costs one dictionary lookup
when off.

Descriptors opened before the lock are invisible to the hook, and closing
one later drops the lock too: :func:`own_descriptors_on` lists this
process's descriptors (``/proc/self/fd``, ``/dev/fd`` on macOS) and finds
any that point to the files. The order is fixed: guard on, look at the
descriptors, take the lock, with nothing in between.
"""

from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class GuardedFileOpened(RuntimeError):
    """A database file was opened with ordinary file calls while SQLite's lock is held."""


class DescriptorCheckFailed(RuntimeError):
    """This process's descriptors could not be listed, or one points to a database file."""


_state = {"active": False, "ids": frozenset()}
_installed = False
_install_lock = threading.Lock()

_PATH_EVENTS = {"open", "os.link", "os.symlink", "shutil.copyfile", "shutil.copymode", "shutil.copystat",
                "shutil.copytree", "os.rename", "os.replace", "os.truncate"}


def database_paths(db_path: Path) -> list[Path]:
    return [db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")]


def _identity_of(target) -> tuple[int, int] | None:
    try:
        if isinstance(target, int):
            st = os.fstat(target)
        elif isinstance(target, (str, bytes, os.PathLike)):
            st = os.stat(target)
        else:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return (st.st_dev, st.st_ino)


def _hook(event: str, args: tuple) -> None:
    if not _state["active"] or event not in _PATH_EVENTS:
        return
    ids = _state["ids"]
    for target in args[:2]:
        ident = _identity_of(target)
        if ident is not None and ident in ids:
            raise GuardedFileOpened(
                f"{event} of a database file while the database lock is held; only SQLite may "
                "touch it now (an ordinary open and close would drop the lock)"
            )


def install() -> None:
    global _installed
    with _install_lock:
        if not _installed:
            sys.addaudithook(_hook)
            _installed = True


@contextmanager
def guarded(db_path: Path) -> Iterator[None]:
    """Switch the guard on for the database files of ``db_path`` (existing ones by identity)."""
    install()
    ids = set()
    for path in database_paths(db_path):
        ident = _identity_of(str(path))
        if ident is not None:
            ids.add(ident)
    previous = dict(_state)
    _state["ids"] = frozenset(ids)
    _state["active"] = True
    try:
        yield
    finally:
        _state.update(previous)


def add_identity(path: Path) -> None:
    """Guard a database file that appeared after the guard was switched on (``-wal``, ``-shm``)."""
    ident = _identity_of(str(path))
    if ident is not None and _state["active"]:
        _state["ids"] = frozenset(set(_state["ids"]) | {ident})


def own_descriptors_on(db_path: Path) -> list[str]:
    """Descriptors of this process that point to the database files (by device and inode).

    Raises :class:`DescriptorCheckFailed` when the descriptors cannot be
    listed or ``fstat`` fails in an unexpected way; a descriptor closed while
    listing (``EBADF``) is skipped.
    """
    import errno

    wanted = {}
    for path in database_paths(db_path):
        ident = _identity_of(str(path))
        if ident is not None:
            wanted[ident] = path.name
    folder = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
    try:
        names = os.listdir(folder)
    except OSError as exc:
        raise DescriptorCheckFailed(f"the descriptors of this process cannot be listed ({exc})") from exc
    found = []
    for name in names:
        try:
            fd = int(name)
        except ValueError:
            continue
        try:
            st = os.fstat(fd)
        except OSError as exc:
            if exc.errno == errno.EBADF:
                continue
            raise DescriptorCheckFailed(f"fstat of descriptor {fd} failed ({exc})") from exc
        if (st.st_dev, st.st_ino) in wanted:
            try:
                where = os.readlink(folder / name)
            except OSError:
                where = wanted[(st.st_dev, st.st_ino)]
            found.append(f"descriptor {fd} -> {where}")
    return found
