"""One lock and one restore counter per data folder, shared in this process.

Every engine object in this process that uses the same data folder shares
the lock that orders changes of login, chat and vault settings, backup
restores, and the opening of an engine's database. The counter goes up when
a restore has replaced the database content (only then); an engine remembers
the value from when it opened its database, and one with an older value
refuses protected changes and restores (its loaded settings are from before
the restore).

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

Between programs: every process that uses the folder holds a shared
``flock`` on ``<data_dir>/.kompany.lock`` from the first time it touches the
folder (opening its database, ``load_effective_settings``,
``kompany-mcp-http``) until the process ends (:meth:`DataFolder.hold`). A
restore turns its own lock into an exclusive one and is refused, with the
names of the programs found, when another process holds the folder. A
program that starts while a restore runs waits up to :data:`HOLD_WAIT`
seconds and then reads everything anew, or stops with a plain error. The
first process to hold the folder removes leftover restore copies while it
holds it alone. Where ``flock`` does not exist (Windows) or the lock file
cannot be opened, :attr:`DataFolder.lock_problem` says so: once in the log,
in doctor and in every restore answer. Programs that do not know this lock
file (an older Kompany, the ``sqlite3`` shell) are found by
``state/exclusive_check.py`` instead.

Within the process, every :class:`~kompany.state.database.Database` of the
folder registers here. :meth:`DataFolder.quiet` waits until none of them
has an open transaction, without holding their locks while it waits, then
holds every one of them and closes their connections, so the restore can
take SQLite's exclusive lock. Reads and writes through any engine object
wait and land after the restore, on a fresh connection; a write is never
cut in two. A ``Database`` opened meanwhile in another thread waits too.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import weakref
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover — Windows: no lock between programs
    fcntl = None  # type: ignore[assignment]

from kompany.state.exclusive_check import FolderInUse, processes_using

log = logging.getLogger(__name__)

LOCK_FILENAME = ".kompany.lock"
RESTORE_COPY_PREFIX = "kompany.db.restore-"
#: Seconds a starting program waits while another program holds the folder alone.
HOLD_WAIT = 60.0
#: Seconds a restore waits for writes of this process that are half way.
QUIET_WAIT = 30.0

OTHER_PROGRAM_TEXT = (
    "another program uses this data folder (for example the engine, the desktop app, the remote "
    "MCP service kompany-mcp-http, a kompany command, an MCP server or an older Kompany); stop it "
    "and retry. Nothing was changed"
)
BUSY_TEXT = (
    "the database is busy with another write; nothing was changed. Retry in a moment"
)
HELD_ELSEWHERE_TEXT = (
    "another program holds this data folder alone (a restore runs there); it did not finish "
    "within {seconds:.0f} seconds. Try again when it has finished"
)


def create_data_folder(path) -> Path:
    """Create a data folder that does not exist yet, readable only by its owner (0700).

    An existing folder is left as it is (``kompany doctor`` shows the command to tighten it).
    """
    folder = Path(path).expanduser()
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            return folder
        os.chmod(folder, 0o700)
    return folder


class FolderBusy(RuntimeError):
    """A write did not finish in time, or the database stayed locked."""


__all__ = ["DataFolder", "FolderBusy", "FolderInUse", "data_folder", "folder_key"]


class DataFolder:
    __slots__ = ("lock", "restores", "restoring_thread", "databases", "_state", "_restore_done",
                 "_lock_fd", "lock_path", "lock_problem", "_held", "__weakref__")

    def __init__(self, lock_path: Path | None = None) -> None:
        self.lock = threading.RLock()
        self.restores = 0
        self.restoring_thread: int | None = None
        self.databases: weakref.WeakSet = weakref.WeakSet()
        self._state = threading.Lock()
        self._restore_done = threading.Condition(threading.Lock())
        self._lock_fd: int | None = None
        self.lock_path = lock_path
        self.lock_problem: str | None = None
        self._held = False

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

    def hold(self, wait: float | None = None) -> None:
        """Hold the folder's shared lock until this process ends (idempotent).

        The first holder of all removes leftover restore copies while it holds
        the folder alone. Waits up to ``wait`` seconds (:data:`HOLD_WAIT`)
        while another program holds it alone, then raises :class:`FolderBusy`.
        """
        with self._state:
            if self._held:
                return
            self._held = True
            if fcntl is None or self.lock_path is None:
                self._note_problem("this system has no file locks (flock)")
                return
            try:
                create_data_folder(self.lock_path.parent)
                fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as exc:
                self._note_problem(f"the lock file {self.lock_path} cannot be opened ({exc.strerror})")
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                pass
            else:
                self._remove_leftover_copies()
                fcntl.flock(fd, fcntl.LOCK_SH)
                self._lock_fd = fd
                return
            limit = HOLD_WAIT if wait is None else wait
            deadline = time.monotonic() + limit
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        self._held = False
                        raise FolderBusy(HELD_ELSEWHERE_TEXT.format(seconds=limit)) from None
                    time.sleep(0.05)
            self._lock_fd = fd

    def release(self) -> None:
        """Give the shared lock back before the process ends.

        Kompany itself never does this (the lock is held until the process
        ends); it exists for tests that hand a folder to a child process.
        """
        with self._state:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
            self._lock_fd = None
            self._held = False

    def _note_problem(self, text: str) -> None:
        self.lock_problem = (
            f"{text}: other programs that use this data folder are not seen through the lock file; "
            "stop them yourself before a restore"
        )
        log.warning("Data folder lock not available: %s", self.lock_problem)

    def _remove_leftover_copies(self) -> None:
        if self.lock_path is None:
            return
        folder = self.lock_path.parent
        for leftover in list((folder / ".kompany-restore").glob(RESTORE_COPY_PREFIX + "*")) + list(
                (folder / ".kompany-restore").glob("*.rekey-*")) + list(
                folder.glob(RESTORE_COPY_PREFIX + "*")):
            try:
                leftover.unlink()
                log.warning("Removed %s, left over from a restore that was cut off", leftover.name)
            except OSError:
                pass

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the folder against other programs; refuse when one holds it.

        Without a usable lock (:attr:`lock_problem`) the block runs; the
        restore says so in its answer.
        """
        self.hold()
        if self._lock_fd is None:
            yield
            return
        with self._state:
            fd = self._lock_fd
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # The conversion may have dropped the shared lock: take it back.
                fcntl.flock(fd, fcntl.LOCK_SH)
                report = processes_using([self.lock_path])
                detail = report.describe() or "the program could not be named"
                raise FolderInUse(f"{OTHER_PROGRAM_TEXT} ({detail})", report.names()) from None
        try:
            yield
        finally:
            with self._state:
                fcntl.flock(fd, fcntl.LOCK_SH)

    # -- other connections in this process --------------------------------------

    def register(self, database) -> None:
        with self._state:
            self.databases.add(database)

    @contextlib.contextmanager
    def quiet(self, timeout: float | None = None) -> Iterator[None]:
        """Hold every registered database of the folder, with no transaction open.

        While any of them has an open transaction (another thread is half way
        through a write), nothing is held: release, wait, try again, for at
        most ``timeout`` seconds, then :class:`FolderBusy`. A transaction is
        never committed or cut here. Once all are held, their connections are
        closed (they reopen on next use, after the restore).
        """
        deadline = time.monotonic() + (QUIET_WAIT if timeout is None else timeout)
        while True:
            with self._state:
                databases = list(self.databases)
            held = []
            busy = False
            try:
                for db in databases:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not db._lock.acquire(timeout=remaining):
                        busy = True
                        break
                    held.append(db)
                    conn = db._conn
                    if db._tx_depth or (conn is not None and conn.in_transaction):
                        busy = True
                        break
                if not busy:
                    for db in held:
                        db._close_connection()
                    try:
                        yield
                    finally:
                        pass
                    return
            finally:
                for db in reversed(held):
                    db._lock.release()
            if time.monotonic() >= deadline:
                raise FolderBusy(BUSY_TEXT)
            time.sleep(0.02)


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
    # The lock file descriptor is shared with the parent: closing it here
    # leaves the parent's lock in place; the child takes its own when it
    # touches the folder. Database objects made before the fork refuse to
    # work in the child (state/database.py).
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
        folder._held = False
        folder.databases = weakref.WeakSet()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
