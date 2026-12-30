"""``kompany vault rotate-key --compromised [--resume]``: the rotation after a leaked key (design v10, section 5).

Heads only in this commit; the bodies follow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable


class CompromisedRefused(RuntimeError):
    """Nothing was changed; the text says why."""


class CompromisedStopped(RuntimeError):
    """The flow stopped after it began; the text says the real state and the command to run."""


def run_compromised(data_dir: Path, *, resume: bool, source: dict, also: list[Path],
                    ask: Callable[[str], str]) -> list[str]:
    """Run (or, with ``resume``, continue) the compromised flow; returns the lines for the person.

    ``source``: where the new key comes from, as for the routine rotation
    (``{"ask": bool, "from_stdin": bool, "from_file": str | None, "save_to": str | None}``);
    ignored with ``resume`` (the new key is already in the ring).
    ``also``: more folders to search for old backups.
    ``ask(text) -> answer``: a person at a terminal (choices and typed sentences).
    """
    raise NotImplementedError
