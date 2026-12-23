"""Workspace guard shared by every loop vehicle.

A harness session must never target the source tree of the engine that is running
it — a vehicle given the engine's own checkout as its workspace could rewrite the
engine that is running it. The host product registers the roots to protect with
:func:`protect_root`; every runner then enforces the identical check through
:func:`assert_workspace_safe`.

The registry is process-wide on purpose: it protects the running process, and a
runner constructed anywhere in it must not be able to opt out.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import NamedTuple


class ProtectedRoot(NamedTuple):
    path: Path
    label: str
    reason: str


_lock = threading.Lock()
_protected: dict[Path, ProtectedRoot] = {}


def protect_root(
    path: Path | str,
    *,
    label: str = "a protected source tree",
    reason: str = "harness sessions must never target the engine's own source repo",
) -> None:
    """Refuse harness runs whose workspace overlaps ``path`` (idempotent)."""
    root = Path(path).resolve()
    with _lock:
        _protected[root] = ProtectedRoot(root, label, reason)


def protected_roots() -> tuple[Path, ...]:
    with _lock:
        return tuple(_protected)


def assert_workspace_safe(workspace: Path) -> None:
    """Raise ``ValueError`` if ``workspace`` overlaps a protected root."""
    ws = Path(workspace).resolve()
    with _lock:
        roots = tuple(_protected.values())
    for protected in roots:
        root = protected.path
        if ws.is_relative_to(root) or root.is_relative_to(ws):
            raise ValueError(
                f"refusing harness run: workspace {ws} overlaps {protected.label} "
                f"at {root} ({protected.reason})"
            )
