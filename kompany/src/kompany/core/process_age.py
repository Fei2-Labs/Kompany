"""Which Kompany programs were started before a moment (design v10 section 5 step 6 point 3, CISO 6.3 point 8).

A program that read the old key before the key file was replaced, and has
not opened the database yet, is invisible to the lock and process checks;
it could later write a row under the compromised key. Before that key is
retired, no Kompany program may be older than the new key file. Linux reads
``/proc/<pid>/stat``, macOS asks ``ps -o lstart``. Any process whose start
time cannot be read while its command names Kompany makes the answer
"cannot tell" (``None``), which refuses.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROC = Path("/proc")


_CODE = re.compile(r"\b(from|import)\s+kompany\b")
_APP = re.compile(r"^\S*kompany[^/]*\.app/contents/macos/", re.IGNORECASE)


def _is_kompany(command: str) -> bool:
    """A Kompany program: its executable is ``kompany*`` (or inside a Kompany app), a Python running a
    ``kompany*`` script, ``-m kompany...`` or ``-c`` code importing ``kompany``. A shell or an editor
    that only has a path with "kompany" in its arguments is not one."""
    tokens = command.split()
    if not tokens:
        return False
    names = [os.path.basename(t).lower() for t in tokens]
    if names[0].startswith("kompany") or _APP.match(command):
        return True
    if not names[0].startswith("python"):
        return False
    rest = tokens[1:]
    for i, token in enumerate(rest):
        if token == "-m":
            return i + 1 < len(rest) and rest[i + 1].lower().startswith("kompany")
        if token == "-c":
            return bool(_CODE.search(" ".join(rest[i + 1:])))
        if token.startswith("-"):
            continue
        return os.path.basename(token).lower().startswith("kompany")  # the script
    return False


def boot_time() -> float | None:
    """When this computer was started (seconds since the epoch), ``None`` when unknown."""
    if sys.platform.startswith("linux"):
        try:
            for line in (PROC / "stat").read_text().splitlines():
                if line.startswith("btime "):
                    return float(line.split()[1])
        except (OSError, ValueError, IndexError):
            return None
        return None
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=10)
            # "{ sec = 1767139200, usec = 0 } Wed Dec 31 ..."
            return float(out.stdout.split("sec =")[1].split(",")[0])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return None
    return None


def _linux() -> list[tuple[int, str, float | None]] | None:
    btime = boot_time()
    try:
        ticks = os.sysconf("SC_CLK_TCK")
        entries = [p for p in PROC.iterdir() if p.name.isdigit()]
    except (OSError, ValueError):
        return None
    out = []
    for proc in entries:
        try:
            raw = (proc / "cmdline").read_bytes()
        except FileNotFoundError:
            continue  # ended meanwhile
        except OSError:
            raw = None
        command = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() if raw is not None else None
        if command is not None and not command:
            continue  # kernel thread
        started = None
        try:
            stat = (proc / "stat").read_text()
            # the command in parentheses may hold spaces; field 22 counts from after ")"
            fields = stat.rsplit(")", 1)[1].split()
            if btime is not None:
                started = btime + int(fields[19]) / ticks
        except FileNotFoundError:
            continue
        except (OSError, ValueError, IndexError):
            started = None
        out.append((int(proc.name), command if command is not None else "", started))
    return out


def _mac() -> list[tuple[int, str, float | None]] | None:
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,lstart=,command="], capture_output=True, text=True,
                             timeout=20, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    rows = []
    for line in out.stdout.splitlines():
        parts = line.split(None, 6)  # pid, weekday, month, day, time, year, command
        if len(parts) < 7:
            continue
        try:
            pid = int(parts[0])
            started = datetime.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            pid, started = int(parts[0]) if parts[0].isdigit() else -1, None
        rows.append((pid, parts[6], started))
    return rows


def _processes() -> list[tuple[int, str, float | None]] | None:
    if sys.platform.startswith("linux"):
        return _linux()
    if sys.platform == "darwin":
        return _mac()
    return None


def kompany_processes_started_before(when: float) -> list[tuple[int, str]] | None:
    """``(pid, command)`` of Kompany programs started before ``when``; ``None`` = cannot tell.

    This program itself is left out. A Kompany program whose start time
    cannot be read, or a process whose command cannot be read at all, makes
    the whole answer ``None``.
    """
    rows = _processes()
    if rows is None:
        return None
    own = os.getpid()
    older = []
    for pid, command, started in rows:
        if pid == own:
            continue
        if not command:
            if started is None or started < when:
                return None  # cannot tell whether it is Kompany
            continue
        if not _is_kompany(command):
            continue
        if started is None:
            return None
        if started < when:
            older.append((pid, command))
    return older
