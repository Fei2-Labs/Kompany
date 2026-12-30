"""``kompany vault retire-key <id>``: withdraw a key for good (design v10 sections 11 and 5 step 6).

The key itself is deleted from the ring; only its fingerprint and the time
stay, and it is never used again from any source. Kompany never retires a
key on its own; a person types the id.

A ``previous`` key: no local backup found may still use it (R11).
A ``retiring`` (compromised) key: all four conditions of section 5 step 6.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable


def retire_key(data_dir: Path, key_id: str, also: list[Path], ask: Callable[[str], str]) -> list[str]:
    """Retire the key with this id; returns the texts for the person, raises ``VaultCommandRefused``."""
    raise NotImplementedError
