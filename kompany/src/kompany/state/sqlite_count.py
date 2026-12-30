"""How many copies of SQLite are loaded in this process?

A second SQLite library in the same process keeps its own lock table: its
connections would neither see nor respect the locks of Python's ``sqlite3``
(and closing one of its files drops ours). The count looks at the files
mapped executable in ``/proc/self/maps`` and counts those that contain the
text ``SQLite format 3`` (every SQLite build has it; a Python with SQLite
built in has it in the interpreter or ``_sqlite3`` module). The three
database files are skipped by device and inode without reading a byte.
Every file opened for the count is closed before the caller takes the lock.

Only Linux can count this way; elsewhere the answer is ``None`` (unknown).
"""

from __future__ import annotations

import os
from pathlib import Path

MARKER = b"SQLite format 3"


def _contains(path: str) -> bool:
    tail = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                return False
            if MARKER in tail + chunk:
                return True
            tail = chunk[-len(MARKER):]


def sqlite_copies(skip: list[Path] | None = None) -> list[str] | None:
    """Files mapped executable that contain SQLite; ``None`` where this cannot be counted."""
    maps = Path("/proc/self/maps")
    if not maps.exists():
        return None
    skipped = set()
    for path in skip or []:
        try:
            st = os.stat(path)
            skipped.add((st.st_dev, st.st_ino))
        except OSError:
            pass
    seen: dict[tuple[int, int], str] = {}
    for line in maps.read_text().splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6 or "x" not in parts[1] or not parts[5].startswith("/"):
            continue
        path = parts[5].strip()
        try:
            st = os.stat(path)
        except OSError:
            continue
        ident = (st.st_dev, st.st_ino)
        if ident in skipped or ident in seen:
            continue
        seen[ident] = path
    found = []
    for path in seen.values():
        try:
            if _contains(path):
                found.append(path)
        except OSError:
            continue
    return found
