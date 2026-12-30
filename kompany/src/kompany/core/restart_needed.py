"""After a restore, until the restart: approve nothing, change no protected setting, send nothing.

The process that restored a backup still has settings and objects from before
the restore. Until it is restarted, every engine object of that process
refuses approvals and changes of protected settings (``authority_reason``),
and nothing leaves the machine: the single check :func:`refuse_outbound` sits
in ``core/agent_tools/net_guard.check_url`` (agents' web and browser tools,
extensions, the update feed), the Telegram API call, e-mail (SMTP and
Resend), webhooks and notifications.

The mark lives in this process (so a restart ends it) and, for other
processes such as ``kompany doctor``, in ``<data_dir>/.kompany-restart-needed.json``
with the process id and its start time. A file whose process is gone (or is
another process with the same id) means nothing: it never locks anybody out,
and the next start removes it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

from kompany.core.approval_identity import ApprovalRefused

MARK_FILENAME = ".kompany-restart-needed.json"

RESTART_TEXT = (
    "a backup was restored in this running Kompany; restart Kompany (the engine or the app) "
    "before anything is approved, a protected setting is changed or anything is sent"
)

_lock = threading.Lock()
_pending: dict | None = None


class RestartRequired(ApprovalRefused):
    """A backup was restored in this process; restart first."""


def process_start(pid: int) -> str | None:
    """Something that tells this process from a later one with the same id."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return "linux:" + stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                 timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return ("mac:" + out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    return None


def mark_restored(data_dir: Path, backup_id: str) -> None:
    """Set the mark in this process and on disk (the disk part is best effort)."""
    global _pending
    record = {
        "pid": os.getpid(),
        "process_start": process_start(os.getpid()),
        "backup_id": backup_id,
        "restored_at": datetime.now(UTC).isoformat(),
    }
    with _lock:
        _pending = record
    path = Path(data_dir) / MARK_FILENAME
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(record, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def pending_here() -> dict | None:
    with _lock:
        return dict(_pending) if _pending else None


def pending_text() -> str | None:
    return RESTART_TEXT if pending_here() else None


def refuse_outbound(what: str) -> None:
    """Raise :class:`RestartRequired` when this process restored a backup."""
    if pending_here():
        raise RestartRequired(f"{RESTART_TEXT} (refused: {what})")


def status_on_disk(data_dir: Path) -> dict | None:
    """The mark as another process sees it; ``None`` when no living process needs a restart."""
    path = Path(data_dir) / MARK_FILENAME
    try:
        record = json.loads(path.read_text())
        pid = int(record["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    start = process_start(pid)
    if record.get("process_start") and start and start != record["process_start"]:
        return None  # another process got the same id
    return record


def clear_stale(data_dir: Path) -> None:
    """At start: remove a mark whose process is gone (it must not lock anybody out)."""
    path = Path(data_dir) / MARK_FILENAME
    if path.exists() and status_on_disk(data_dir) is None:
        try:
            path.unlink()
        except OSError:
            pass


def _reset_for_tests() -> None:
    global _pending
    with _lock:
        _pending = None
