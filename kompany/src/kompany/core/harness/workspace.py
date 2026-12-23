"""Per-project git workspaces — the shared substrate across vehicles (PRD D4).

``ensure_workspace`` is idempotent and offline: mkdir + ``git init`` (codex
requires a repo; diff evidence needs one) + a ``KOMPANY.md`` context stub
written only when missing so vehicle sessions never clobber founder edits.

The git diff-evidence helpers moved to ``fei2_agent_core.harness.workspace``
(ADR-0012) and are re-exported here; workspace creation stays in Kompany
because the layout and the ``KOMPANY.md`` stub are Kompany's.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from fei2_agent_core.harness.workspace import (
    RUNNER_ARTIFACT_DIRS,
    changes_since,
    git_files_changed,
    is_runner_artifact,
    snapshot_changes,
)

__all__ = [
    "RUNNER_ARTIFACT_DIRS",
    "changes_since",
    "ensure_workspace",
    "git_files_changed",
    "is_runner_artifact",
    "snapshot_changes",
]

_KOMPANY_MD_STUB = """\
# Kompany Workspace

This directory is the working tree for a Kompany project. Agent sessions run
here and may create, edit, and commit files freely within this workspace. The
Kompany engine's own state (tasks, budgets, checkpoints in its database) is
the authoritative record of progress — this workspace is the shared substrate
that any execution vehicle continues from, not the source of truth.
"""


def ensure_workspace(data_dir: Path | str, project_id: str) -> Path:
    """Create (or reuse) ``<data_dir>/workspaces/<project_id>``.

    Initializes a git repo if one is not already present and writes the
    ``KOMPANY.md`` context stub only if missing. No network access.
    """
    if (
        not project_id
        or project_id in {".", ".."}
        or "/" in project_id
        or "\\" in project_id
    ):
        raise ValueError(f"invalid project_id for workspace: {project_id!r}")
    workspace = Path(data_dir) / "workspaces" / project_id
    workspace.mkdir(parents=True, exist_ok=True)
    if not (workspace / ".git").exists():
        proc = subprocess.run(
            ["git", "init", "--quiet"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git init failed in {workspace}: "
                f"{(proc.stderr or '').strip()[:300] or '(no stderr)'}"
            )
    kompany_md = workspace / "KOMPANY.md"
    if not kompany_md.exists():
        kompany_md.write_text(_KOMPANY_MD_STUB, encoding="utf-8")
        # Commit the stub immediately: an uncommitted KOMPANY.md shows up in
        # git_files_changed forever after, handing every run (including ones
        # that did no work) false diff evidence for the D6 outcome check.
        subprocess.run(
            ["git", "-C", str(workspace), "add", "KOMPANY.md"],
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "-c",
                "user.name=kompany",
                "-c",
                "user.email=kompany@localhost",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--quiet",
                "-m",
                "Initialize Kompany workspace",
            ],
            capture_output=True,
            text=True,
        )
    return workspace
