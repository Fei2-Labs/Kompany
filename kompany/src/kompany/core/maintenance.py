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

WAITING_TEXT = ("A restore of a backup is waiting for running work to finish (with a time limit); try again in a "
                "moment")

_lock = threading.Condition(threading.Lock())
_state = {"on": False, "in_flight": 0, "reason": "", "token": 0, "waiting": False, "copying": False}


def text() -> str:
    """What the 503 says: a restore waits for running work, or it runs / waits for the restart."""
    return WAITING_TEXT if _state["waiting"] else TEXT


def active() -> bool:
    return _state["on"]


def copying() -> bool:
    """The restore that turned the state on has begun its copy (it will not be given up)."""
    return _state["copying"]


def request_started() -> None:
    with _lock:
        _state["in_flight"] += 1


def request_finished() -> None:
    with _lock:
        _state["in_flight"] = max(0, _state["in_flight"] - 1)
        _lock.notify_all()


def enter(reason: str) -> int:
    """Turn it on and return the number of this attempt (see :func:`begin_copy`)."""
    with _lock:
        _state["token"] += 1
        _state.update(on=True, reason=reason, waiting=True, copying=False)
        return _state["token"]


def leave() -> None:
    """Turn it off. The attempt that turned it on is dead from now on: it never copies any more."""
    with _lock:
        _state["token"] += 1
        _state.update(on=False, reason="", waiting=False, copying=False)


def current() -> int:
    """The number of the attempt that is on now."""
    return _state["token"]


def waiting_done() -> None:
    """The running work has finished; from now on the 503 says that the restore runs."""
    with _lock:
        _state["waiting"] = False


def begin_copy(token: int) -> bool:
    """Just before the copy: ``False`` when this attempt was given up meanwhile; else no giving up any more."""
    with _lock:
        if not _state["on"] or _state["token"] != token:
            return False
        _state.update(waiting=False, copying=True)
        return True


def give_up(token: int) -> bool:
    """End attempt ``token`` when its copy has not begun; ``False`` when it is too late (it copies or copied)."""
    with _lock:
        if _state["token"] != token:
            return True
        if _state["copying"]:
            return False
        _state["token"] += 1
        _state.update(on=False, reason="", waiting=False)
        return True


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
        _state.update(on=False, in_flight=0, reason="", waiting=False, copying=False)
