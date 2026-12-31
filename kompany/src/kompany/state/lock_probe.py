"""Is SQLite's exclusive lock still held? Asked from another process.

A test connection in the process that holds the lock cannot tell (it shares
the process's locks), so the restore starts a small child: busy timeout 0,
``BEGIN IMMEDIATE`` and a read; both must be refused with "database is
locked". The child is this program itself (``kompany lock-probe`` in the
desktop build, ``python -I <this file>`` otherwise, which imports nothing
but the standard library), never a ``python`` taken from the path.

:func:`lock_still_held` returns ``True`` only when the child clearly says
both were blocked; a child that does not start, takes longer than
:data:`PROBE_TIMEOUT` seconds or answers anything else means the lock may be
lost.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

PROBE_TIMEOUT = 10.0


def probe(db_path: str) -> dict:
    """Run in the child: try to write and to read without waiting."""
    result = {"write_blocked": False, "read_blocked": False}
    try:
        conn = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    except sqlite3.Error as exc:
        return {"error": f"connect: {exc}"}
    try:
        conn.execute("PRAGMA busy_timeout=0")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError as exc:
            result["write_blocked"] = "locked" in str(exc) or "busy" in str(exc)
            result["write_error"] = str(exc)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.OperationalError as exc:
            result["read_blocked"] = "locked" in str(exc) or "busy" in str(exc)
            result["read_error"] = str(exc)
    finally:
        conn.close()
    return result


def probe_command(db_path: Path) -> list[str]:
    """The command that runs :func:`probe` in a child of this very program."""
    if getattr(sys, "frozen", False):  # the packaged desktop sidecar has no python
        return [sys.executable, "lock-probe", str(db_path)]
    # This file needs only the standard library: run it by path, isolated (-I), so the
    # child does not import the kompany package (seconds on a loaded machine).
    return [sys.executable, "-I", str(Path(__file__).resolve()), str(db_path)]


def lock_still_held(db_path: Path) -> tuple[bool, str]:
    """``(True, "")`` only when another process is clearly refused both ways."""
    try:
        out = subprocess.run(probe_command(db_path), capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"the lock check did not answer within {PROBE_TIMEOUT:.0f} seconds"
    except OSError as exc:
        return False, f"the lock check could not be started ({exc})"
    try:
        answer = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, f"the lock check gave no clear answer (exit {out.returncode})"
    if answer.get("write_blocked") is True and answer.get("read_blocked") is True:
        return True, ""
    return False, f"another process could get in: {json.dumps(answer)}"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print(json.dumps({"error": "usage: lock-probe <database>"}))
        return 2
    print(json.dumps(probe(args[0])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
