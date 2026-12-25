"""Which pieces of work this process is executing right now.

The tick runs in a worker thread, so a request handler or the watchdog
scanner can look at a task while the tick is still working on it. The
status column alone cannot answer "is somebody on it?": ``active`` is also
what a dead run leaves behind. This registry can: a key is held exactly as
long as the code that claimed it is running.

Process-local on purpose. One server process owns the tick loop, and a
process that dies takes its claims with it.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator

_lock = threading.Lock()
_held: set[str] = set()


@contextlib.contextmanager
def claim(key: str) -> Iterator[bool]:
    """Hold ``key`` for the block. Yields False when it is already held."""
    with _lock:
        won = key not in _held
        if won:
            _held.add(key)
    try:
        yield won
    finally:
        if won:
            with _lock:
                _held.discard(key)


def is_running(key: str) -> bool:
    """True while some thread of this process holds ``key``."""
    with _lock:
        return key in _held


__all__ = ["claim", "is_running"]
