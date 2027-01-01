"""How many copies of SQLite are loaded in this process?

A second SQLite library in the same process keeps its own lock table: its
connections would neither see nor respect the locks of Python's ``sqlite3``
(and closing one of its files drops ours). The count looks at the files
mapped executable in ``/proc/self/maps`` and counts those that contain the
text ``SQLite format 3`` (every SQLite build has it; a Python with SQLite
built in has it in the interpreter or ``_sqlite3`` module). The three
database files are skipped by device and inode without reading a byte.
On macOS the loaded dyld images are listed instead (via ctypes): a real
file is checked for the marker, and a library that lives only in the dyld
shared cache (no file on disk) is counted by its ``libsqlite3`` name.
Every file opened for the count is closed before the caller takes the lock.

Elsewhere the answer is ``None`` (unknown).
"""

from __future__ import annotations

import os
import sys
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


def _dyld_image_paths() -> list[str] | None:
    """Paths of the loaded dyld images on macOS; ``None`` when they cannot be listed."""
    try:
        import ctypes

        lib = ctypes.CDLL(None)
        count = lib._dyld_image_count
        count.restype = ctypes.c_uint32
        name = lib._dyld_get_image_name
        name.argtypes = [ctypes.c_uint32]
        name.restype = ctypes.c_char_p
        paths: list[str] = []
        for i in range(int(count())):
            raw = name(i)
            if raw:
                paths.append(raw.decode("utf-8", "replace"))
        return paths
    except Exception:  # noqa: BLE001 -- cannot tell
        return None


def _image_paths() -> list[str] | None:
    if sys.platform == "darwin":
        return _dyld_image_paths()
    maps = Path("/proc/self/maps")
    if not maps.exists():
        return None
    paths: list[str] = []
    for line in maps.read_text().splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6 or "x" not in parts[1] or not parts[5].startswith("/"):
            continue
        paths.append(parts[5].strip())
    return paths


def sqlite_copies(skip: list[Path] | None = None) -> list[str] | None:
    """Files mapped executable that contain SQLite; ``None`` where this cannot be counted."""
    paths = _image_paths()
    if paths is None:
        return None
    skipped = set()
    for path in skip or []:
        try:
            st = os.stat(path)
            skipped.add((st.st_dev, st.st_ino))
        except OSError:
            pass
    seen: set[tuple[int, int]] = set()
    found: list[str] = []
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            # A library in the dyld shared cache has no file on disk: recognise it by name.
            base = os.path.basename(path).lower()
            if "libsqlite3" in base and path not in found:
                found.append(path)
            continue
        ident = (st.st_dev, st.st_ino)
        if ident in skipped or ident in seen:
            continue
        seen.add(ident)
        try:
            if _contains(path):
                found.append(path)
        except OSError:
            continue
    return found
