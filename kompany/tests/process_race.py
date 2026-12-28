"""Run worker functions from tests/race_workers.py in two real processes."""

from __future__ import annotations

import multiprocessing as mp

CTX = mp.get_context("spawn")


def run(*targets, timeout: float = 60.0) -> list:
    """Start each (function, args) in its own process, wait, return queue results."""
    out = CTX.Queue()
    procs = [CTX.Process(target=fn, args=(*args, out)) for fn, args in targets]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout)
    results = []
    while not out.empty():
        results.append(out.get())
    for p in procs:
        if p.is_alive():
            p.kill()
    return results


def run_alone(fn, *args, timeout: float = 60.0) -> int:
    """Run one worker in its own process; return its exit code (negative = signal)."""
    p = CTX.Process(target=fn, args=args)
    p.start()
    p.join(timeout)
    if p.is_alive():
        p.kill()
        p.join()
    return p.exitcode
