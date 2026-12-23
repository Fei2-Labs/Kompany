"""Git diff evidence shared across vehicles.

``git_files_changed`` reports what a run touched, ``snapshot_changes`` /
``changes_since`` keep only what the run itself touched, and
``is_runner_artifact`` filters a vehicle's own bookkeeping files out of that
evidence. Workspace *creation* (layout, context stub) stays with the product.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

# Files the execution vehicles write for their own bookkeeping (the native
# runner's session transcript). They are not work: a run that only produced
# its own transcript produced nothing, and counting it as a diff made failed
# runs look delivered.
RUNNER_ARTIFACT_DIRS: tuple[str, ...] = (".native-session/",)


def is_runner_artifact(path: str) -> bool:
    """True for a vehicle bookkeeping file, which is never work evidence."""
    p = path.strip().strip('"')
    return any(p == d.rstrip("/") or p.startswith(d) for d in RUNNER_ARTIFACT_DIRS)


def git_files_changed(workspace: Path) -> list[str]:
    """Modified + untracked files in ``workspace``; ``[]`` if not a git repo.

    Diff evidence for outcome classification, shared by every
    vehicle adapter. In a fresh repo with no commits ``git diff HEAD``
    fails (no HEAD ref yet) and is skipped — every file is untracked
    then, so the ``ls-files --others`` scan still captures the full
    evidence set.
    """
    ws = Path(workspace)
    if not (ws / ".git").exists():
        return []
    files: set[str] = set()
    diff = subprocess.run(
        ["git", "-C", str(ws), "diff", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
    )
    if diff.returncode == 0:
        files.update(ln.strip() for ln in diff.stdout.splitlines() if ln.strip())
    untracked = subprocess.run(
        ["git", "-C", str(ws), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if untracked.returncode == 0:
        files.update(
            ln.strip() for ln in untracked.stdout.splitlines() if ln.strip()
        )
    return sorted(f for f in files if not is_runner_artifact(f))


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None  # deleted or unreadable: compare as "absent"


def snapshot_changes(workspace: Path) -> dict[str, str | None]:
    """Content hashes of the files already changed before a run starts.

    ``git_files_changed`` diffs against HEAD, so uncommitted work left by an
    earlier run looks like this run's work. Taking a snapshot first lets
    :func:`changes_since` keep only what the run itself touched.
    """
    ws = Path(workspace)
    return {f: _digest(ws / f) for f in git_files_changed(ws)}


def changes_since(workspace: Path, before: dict[str, str | None], files: list[str]) -> list[str]:
    """``files`` minus the ones whose content is identical to ``before``."""
    ws = Path(workspace)
    return [f for f in files if f not in before or _digest(ws / f) != before[f]]
