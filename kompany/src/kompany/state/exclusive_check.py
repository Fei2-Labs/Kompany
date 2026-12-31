"""Is anybody else using this database? Two checks, and a hold on the file.

Used before a restore (and by the vault key rotation) replaces data that
other programs may be using. Programs that do not know Kompany's lock file
(an older Kompany, the ``sqlite3`` shell) are found here:

1. **SQLite itself.** :func:`hold_exclusive` opens a connection with
   ``PRAGMA locking_mode=EXCLUSIVE`` and runs ``BEGIN EXCLUSIVE``. In WAL
   mode every open connection holds a shared lock on the database file, so
   this fails while any other connection is open, idle or not, in any
   process. Once it succeeds, the connection keeps the exclusive lock until
   it is closed: nobody else can read or write, and a program that tries
   waits for its busy timeout or gets ``database is locked``. The held
   connection can be the destination of SQLite's online backup.
2. **The list of processes.** :func:`processes_using` looks for other
   processes that have the database, its ``-wal`` or ``-shm`` file or the
   folder's lock file open, compared by device and inode: ``/proc/*/fd`` and
   ``/proc/locks`` on Linux, ``lsof`` on macOS.

The list gives ``found``, ``none`` or ``unknown`` (it could not be read at
all: no ``/proc``, no ``lsof``, or ``lsof`` failed); the caller decides what
``unknown`` means. Processes that cannot be looked into (another user's, for
example) do not cause a refusal on their own; they are counted and named in
the answer. This rule lives only in :data:`REFUSE_FOR_UNREADABLE` (to be
confirmed by the CISO).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: Whether processes that cannot be looked into make the check refuse.
REFUSE_FOR_UNREADABLE = False


class FolderInUse(RuntimeError):
    """Another program uses the data folder (or the check could not tell)."""

    def __init__(self, text: str, processes: list[str] | None = None):
        super().__init__(text)
        self.processes = processes or []


@dataclass
class ProcessReport:
    found: list[tuple[int, str]] = field(default_factory=list)  # (pid, name)
    unreadable: int = 0
    error: str | None = None  # the check could not run at all

    @property
    def status(self) -> str:
        """``found``, ``unknown`` (the list could not be read) or ``none``."""
        if self.found:
            return "found"
        if self.error is not None:
            return "unknown"
        return "none"

    def names(self) -> list[str]:
        return [f"{name} (process {pid})" for pid, name in self.found]

    def describe(self) -> str:
        parts = []
        if self.found:
            parts.append("in use by: " + ", ".join(self.names()))
        if self.unreadable:
            parts.append(f"{self.unreadable} process(es) could not be looked into")
        if self.error:
            parts.append(f"the list of processes could not be read ({self.error})")
        return "; ".join(parts)


def _identities(paths: list[Path]) -> set[tuple[int, int]]:
    out = set()
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _process_name(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        words = [w.decode(errors="replace") for w in raw if w]
        if not words:
            raise OSError
        # "python -m kompany ..." or ".../kompany-mcp-http": the program, not the interpreter.
        for word in words:
            base = os.path.basename(word)
            if base.startswith("kompany") or word.endswith((".py",)):
                return base
        return os.path.basename(words[0])
    except OSError:
        try:
            return Path(f"/proc/{pid}/comm").read_text().strip() or "unknown"
        except OSError:
            return "unknown"


def _linux(paths: list[Path]) -> ProcessReport:
    report = ProcessReport()
    wanted = _identities(paths)
    if not wanted:
        return report
    me = os.getpid()
    found: set[int] = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == me:
            continue
        try:
            entries = list((proc / "fd").iterdir())
        except PermissionError:
            report.unreadable += 1
            continue
        except OSError:  # the process ended meanwhile
            continue
        for entry in entries:
            try:
                st = entry.stat()
            except OSError:
                continue
            if (st.st_dev, st.st_ino) in wanted:
                found.add(int(proc.name))
                break
    # flock holders (also processes that hold the lock file but no open database).
    inodes = {ino for _dev, ino in wanted}
    try:
        for line in Path("/proc/locks").read_text().splitlines():
            parts = line.split()
            if len(parts) < 6 or "->" in parts:
                continue
            try:
                pid = int(parts[4])
                ino = int(parts[5].split(":")[2])
            except (ValueError, IndexError):
                continue
            if ino in inodes and pid != me:
                found.add(pid)
    except OSError:
        pass
    report.found = sorted((pid, _process_name(pid)) for pid in found)
    return report


def _macos(paths: list[Path]) -> ProcessReport:
    report = ProcessReport()
    existing = [str(p) for p in paths if p.exists()]
    if not existing:
        return report
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = subprocess.run([lsof, "-n", "-F", "pc", "--", *existing], capture_output=True, text=True,
                             timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.error = f"lsof: {type(exc).__name__}"
        return report
    # lsof exits 1 also when it found nothing. Notes about permissions mean
    # "partly hidden"; any other complaint means the list cannot be trusted.
    notes = [line for line in out.stderr.splitlines() if line.strip()]
    permission = [n for n in notes if "permission denied" in n.lower() or "can't stat" in n.lower()
                  and "permission" in n.lower()]
    other = [n for n in notes if n not in permission]
    if out.returncode not in (0, 1) or other:
        report.error = f"lsof exit {out.returncode}" + (f": {other[0][:120]}" if other else "")
        return report
    report.unreadable = len(permission)
    me, pid, found = os.getpid(), None, {}
    for line in out.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("c") and pid is not None and pid != me:
            found[pid] = line[1:]
    report.found = sorted(found.items())
    # lsof shows only processes it may look into; it cannot count the others.
    return report


def processes_using(paths: list[Path]) -> ProcessReport:
    """Other processes that have one of ``paths`` open (or ``flock``-ed)."""
    if sys.platform.startswith("linux") and Path("/proc/self/fd").exists():
        return _linux(paths)
    if sys.platform == "darwin":
        return _macos(paths)
    return ProcessReport(error="this system offers no way to list the programs that use a file")


def database_files(db_path: Path) -> list[Path]:
    return [db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")]


class ExclusiveHold:
    """An open connection that holds SQLite's exclusive lock on the database."""

    def __init__(self, conn: sqlite3.Connection, report: ProcessReport):
        self.conn = conn
        self.report = report

    def release(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


def hold_exclusive(db_path: Path, *, extra_paths: list[Path] | None = None,
                   in_use_text: str, refuse_unknown: bool) -> ExclusiveHold:
    """Take SQLite's exclusive lock and check the processes.

    Raises :class:`FolderInUse` (with the names that could be found) when
    SQLite refuses the lock or another process has one of the files open.
    When the list of processes cannot be read (``status == "unknown"``) the
    caller decides: ``refuse_unknown``. A restore goes on, because the held
    SQLite lock alone keeps every other writer out until it is released; a
    key rotation refuses. The caller releases the hold.
    """
    paths = database_files(db_path) + list(extra_paths or [])
    # mode=rw: never create a missing database here. as_uri() escapes #, ? and % in the path.
    uri = Path(db_path).absolute().as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None, check_same_thread=False)
    try:
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        conn.close()
        report = processes_using(paths)
        detail = report.describe() or (
            "no other process could be named; another connection in this program or a program "
            "that cannot be looked into holds it"
        )
        raise FolderInUse(f"{in_use_text} (SQLite: {exc}; {detail})", report.names()) from None
    report = processes_using(paths)
    refuse = (report.status == "found" or (refuse_unknown and report.status == "unknown")
              or (REFUSE_FOR_UNREADABLE and report.unreadable))
    if refuse:
        conn.close()
        raise FolderInUse(f"{in_use_text} ({report.describe()})", report.names())
    return ExclusiveHold(conn, report)
