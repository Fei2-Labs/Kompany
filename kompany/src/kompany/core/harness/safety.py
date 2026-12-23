"""Constitution guard shared by every loop vehicle.

Harness sessions must never target Kompany's own source repo — a vehicle
given the engine's checkout as its workspace could rewrite the engine that
is running it. The check itself lives in ``fei2_agent_core.harness.safety``
(ADR-0012); this module tells it which tree is Kompany's and keeps the old
import path (``assert_workspace_safe``, ``kompany_source_root``) working.
"""

from __future__ import annotations

import functools
from pathlib import Path

from fei2_agent_core.harness.safety import assert_workspace_safe, protect_root


@functools.lru_cache(maxsize=1)
def kompany_source_root() -> Path:
    """Root of the Kompany source tree this module runs from.

    Walks up from the installed package looking for a ``.git`` directory
    (the dev checkout case); falls back to the package directory itself
    (site-packages installs).
    """
    pkg_dir = Path(__file__).resolve().parents[2]  # .../kompany package
    for ancestor in (pkg_dir, *pkg_dir.parents):
        if (ancestor / ".git").exists():
            return ancestor
    return pkg_dir


protect_root(
    kompany_source_root(),
    label="the Kompany source tree",
    reason="constitution: harness sessions must never target Kompany's own source repo",
)

__all__ = ["assert_workspace_safe", "kompany_source_root"]
