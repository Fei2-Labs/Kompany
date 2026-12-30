"""Which Kompany programs were started before a moment (design v10 section 5 step 6 point 3, CISO 6.3 point 8).

A program that read the old key before the key file was replaced, and has
not opened the database yet, is invisible to the lock and process checks;
it could later write a row under the compromised key. Before that key is
retired, no Kompany program may be older than the new key file. Linux reads
``/proc/<pid>/stat``, macOS asks ``ps -o lstart``.
"""

from __future__ import annotations


def boot_time() -> float | None:
    """When this computer was started (seconds since the epoch), ``None`` when unknown."""
    raise NotImplementedError


def kompany_processes_started_before(when: float) -> list[tuple[int, str]] | None:
    """``(pid, command)`` of Kompany programs started before ``when``; ``None`` = cannot tell."""
    raise NotImplementedError
