"""The compromised key in the system keychain (design v10 section 8, CISO R7, section 5 point 1).

Kompany never writes to the keychain. Only the compromised flow may delete
one entry from it, and only when the entry holds the compromised key, every
registered workspace has its own working key file, and a person confirmed
that no unregistered folder relies on it. Reading and deleting run in a
small child process; no answer within 20 seconds counts as "unknown".
Keys are passed in memory or on the child's standard input only, never in
an argument, a log, an error or an audit row.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable


def keychain_holds(key: str) -> str:
    """``"yes"`` when the keychain entry holds ``key``, ``"no"`` when not (or no keychain), ``"unknown"``."""
    raise NotImplementedError


def workspaces_that_need_it(key: str, data_dir: Path) -> list[tuple[Path, str]]:
    """Folders that may open only through the keychain entry, with the reason; empty = none."""
    raise NotImplementedError


def delete_leaked_entry(key: str, data_dir: Path, ask: Callable[[str], str]) -> tuple[str, list[str]]:
    """Delete the keychain entry holding the compromised ``key``: ``("deleted"|"kept"|"unknown", texts)``."""
    raise NotImplementedError
