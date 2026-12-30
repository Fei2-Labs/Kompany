"""One lock and one restore counter per data folder, shared in this process.

Every engine object in this process that uses the same data folder shares
the lock that orders changes of login, chat and vault settings, backup
restores, and the opening of an engine's database. The counter goes up when
a restore starts to swap the database file; an engine remembers the value
from when it opened its database, and one with an older value refuses
protected changes and restores (it holds a connection to the file from
before the restore).

While a restore runs, the folder knows the thread that runs it. In that
thread, opening an engine for the folder, a protected change and a second
restore are refused at once; other threads wait for the lock.

The folder is identified by the device and inode number of the existing
directory, so two spellings of one directory (a link, an alias, upper and
lower case on a case-insensitive file system) share one state. When these
cannot be read (the directory does not exist yet, or the system reports no
inode number), the resolved path is used instead. A folder that is deleted
and made again gets a new inode and so a new state; engines opened before
keep the state they opened with.

Between programs: every process that has a connection to the folder's
database open holds a shared ``flock`` on ``<data_dir>/.kompany.lock``
(:meth:`DataFolder.attach`). A restore turns its own lock into an exclusive
one and is refused when another program holds the folder; a program that
opens the database while a restore runs waits until it has finished. Where
``flock`` does not exist (Windows) or does not work (some network file
systems), other programs are not seen: stop them before a restore.

Within the process, every :class:`~kompany.state.database.Database` of the
folder registers here. A restore holds the lock of each of them while it
runs, so ordinary writes and reads through any engine object wait and land
after it; a ``Database`` opened meanwhile in another thread waits too.
"""

from __future__ import annotations

import contextlib
import os
import threading
import weakref
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover — Windows: no lock between programs
    fcntl = None  # type: ignore[assignment]

LOCK_FILENAME = ".kompany.lock"

OTHER_PROGRAM_TEXT = (
    "another program uses this data folder (the engine, the desktop app, a kompany command "
    "or an MCP server); stop it and retry. Nothing was changed"
)
BUSY_TEXT = (
    "the database is busy with another write in this process; nothing was changed. Retry in a moment"
)


class FolderInUse(RuntimeError):
    """Another program has the data folder's database open."""


class FolderBusy(RuntimeError):
    """A write in this process did not finish in time."""


class DataFolder:
    __slots__ = ("lock", "restores", "restoring_thread", "databases", "_state", "_restore_done",
                 "_lock_fd", "_connections", "lock_path", "__weakref__")

    def __init__(self, lock_path: Path | None = None) -> None:
        self.lock = threading.RLock()
        self.restores = 0
        self.restoring_thread: int | None = None
        self.databases: weakref.WeakSet = weakref.WeakSet()
        self._state = threading.Lock()
        self._restore_done = threading.Condition(threading.Lock())
        self._lock_fd: int | None = None
        self._connections = 0
        self.lock_path = lock_path

    def restore_running_here(self) -> bool:
        """True when the calling thread is the one running a restore of this folder."""
        return self.restoring_thread == threading.get_ident()

    # -- a restore running in this process -------------------------------------

    def begin_restore(self) -> None:
        with self._restore_done:
            self.restoring_thread = threading.get_ident()

    def end_restore(self) -> None:
        with self._restore_done:
            self.restoring_thread = None
            self._restore_done.notify_all()

    def wait_for_restore(self) -> None:
        """In any thread but the restoring one, wait until no restore runs."""
        me = threading.get_ident()
        with self._restore_done:
            while self.restoring_thread is not None and self.restoring_thread != me:
                self._restore_done.wait()

    # -- other programs -------------------------------------------------------

    def attach(self) -> None:
        """A connection to the folder's database opens: hold the shared lock.

        Waits while another program restores the folder.
        """
        with self._state:
            if self._connections == 0 and fcntl is not None and self.lock_path is not None:
                try:
                    fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
                except OSError:
                    fd = None
                if fd is not None:
                    fcntl.flock(fd, fcntl.LOCK_SH)
                    self._lock_fd = fd
            self._connections += 1

    def detach(self) -> None:
        with self._state:
            self._connections = max(0, self._connections - 1)
            if self._connections == 0 and self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the folder against other programs; refuse when one has it open."""
        if fcntl is None or self.lock_path is None:
            yield
            return
        with self._state:
            fd = self._lock_fd
            own = fd is None
            if own:
                fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # The conversion may have dropped the shared lock: take it back.
                if own:
                    os.close(fd)
                else:
                    fcntl.flock(fd, fcntl.LOCK_SH)
                raise FolderInUse(OTHER_PROGRAM_TEXT) from None
        try:
            yield
        finally:
            with self._state:
                if own:
                    os.close(fd)
                else:
                    fcntl.flock(fd, fcntl.LOCK_SH)

    # -- other connections in this process --------------------------------------

    def register(self, database) -> None:
        with self._state:
            self.databases.add(database)

    @contextlib.contextmanager
    def quiet(self, own, timeout: float = 30.0) -> Iterator[None]:
        """Hold the lock of every registered database of the folder.

        ``own`` is the restoring engine's database; an open transaction there
        is committed first (it is this process's own earlier work). Another
        database with an open transaction is a write half way: refused.
        """
        with self._state:
            others = [db for db in self.databases if db is not own]
        held = []
        try:
            for db in [own, *others]:
                if not db._lock.acquire(timeout=timeout):
                    raise FolderBusy(BUSY_TEXT)
                held.append(db)
                conn = db._conn
                if conn is not None and conn.in_transaction:
                    if db is own and not db._tx_depth:
                        conn.commit()
                    else:
                        raise FolderBusy(BUSY_TEXT)
            yield
        finally:
            for db in reversed(held):
                db._lock.release()


_GUARD = threading.Lock()
_FOLDERS: dict[tuple, DataFolder] = {}


def folder_key(data_dir: str | os.PathLike[str]) -> tuple:
    """Device and inode of the directory; the resolved path when these cannot be read."""
    path = Path(data_dir).expanduser()
    try:
        st = os.stat(path)
    except OSError:
        st = None
    if st is not None and st.st_ino:
        return ("inode", st.st_dev, st.st_ino)
    return ("path", str(path.resolve()))


def data_folder(data_dir: str | os.PathLike[str]) -> DataFolder:
    """The shared state for ``data_dir``; created on first use."""
    key = folder_key(data_dir)
    with _GUARD:
        folder = _FOLDERS.get(key)
        if folder is None:
            folder = _FOLDERS[key] = DataFolder(Path(data_dir).expanduser() / LOCK_FILENAME)
        return folder


def _after_fork_in_child() -> None:
    # A lock held by another thread of the parent would never be released in
    # the child, and that thread's restore does not run there: give the child
    # fresh locks and no running restore, keep the counters.
    # The lock file descriptor is shared with the parent: closing it here
    # leaves the parent's lock in place, and the child takes its own when it
    # opens the database.
    global _GUARD
    _GUARD = threading.Lock()
    for folder in _FOLDERS.values():
        folder.lock = threading.RLock()
        folder.restoring_thread = None
        folder._state = threading.Lock()
        folder._restore_done = threading.Condition(threading.Lock())
        if folder._lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(folder._lock_fd)
        folder._lock_fd = None
        folder._connections = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
