"""Maintenance state of the running engine (a restore from the dashboard).

While it is on, new requests get 503 with a plain text, the background
loops are stopped, and the restore waits (with a time limit) until the
requests already running have finished. It stays on until the restart. It
exists so that other threads do not fail half way; the safety of the
restore comes from the guard, the descriptor check, the SQLite count and the
lock (``core/restore_cli.py``).
"""

from __future__ import annotations

import threading
import time

TEXT = ("Kompany is restoring a backup or waits for a restart after one; restart Kompany (the engine or "
        "the app) and reload this page")

_lock = threading.Condition(threading.Lock())
_state = {"on": False, "in_flight": 0, "reason": ""}


def active() -> bool:
    return _state["on"]


def request_started() -> None:
    with _lock:
        _state["in_flight"] += 1


def request_finished() -> None:
    with _lock:
        _state["in_flight"] = max(0, _state["in_flight"] - 1)
        _lock.notify_all()


def enter(reason: str) -> None:
    with _lock:
        _state["on"] = True
        _state["reason"] = reason


def leave() -> None:
    with _lock:
        _state["on"] = False
        _state["reason"] = ""


def wait_for_requests(own: int, timeout: float) -> bool:
    """Wait until only ``own`` requests (the restore itself) still run; False on timeout."""
    deadline = time.monotonic() + timeout
    with _lock:
        while _state["in_flight"] > own:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _lock.wait(remaining)
        return True


def _reset_for_tests() -> None:
    with _lock:
        _state.update(on=False, in_flight=0, reason="")
