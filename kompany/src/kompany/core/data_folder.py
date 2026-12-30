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

This orders nothing between programs, and it does not cover ordinary writes:
stop the engine before a restore.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path


class DataFolder:
    __slots__ = ("lock", "restores", "restoring_thread")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.restores = 0
        self.restoring_thread: int | None = None

    def restore_running_here(self) -> bool:
        """True when the calling thread is the one running a restore of this folder."""
        return self.restoring_thread == threading.get_ident()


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
            folder = _FOLDERS[key] = DataFolder()
        return folder


def _after_fork_in_child() -> None:
    # A lock held by another thread of the parent would never be released in
    # the child, and that thread's restore does not run there: give the child
    # fresh locks and no running restore, keep the counters.
    global _GUARD
    _GUARD = threading.Lock()
    for folder in _FOLDERS.values():
        folder.lock = threading.RLock()
        folder.restoring_thread = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
