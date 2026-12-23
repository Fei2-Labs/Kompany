"""CLI harness runners: claude / codex / opencode loop vehicles and their plumbing.

Standard library only, like the rest of the package. Import from here or from the
submodules (``fei2_agent_core.harness.claude_code_runner`` etc.).
"""

from .budget import BudgetMeter
from .claude_code_runner import ClaudeCodeRunner
from .codex_runner import CodexRunner, CostEstimator
from .executor import CliHarnessExecutor
from .opencode_runner import OpencodeRunner
from .protocol import (
    EVENT_KINDS,
    EventCallback,
    EventKind,
    HandoffBrief,
    HarnessCaps,
    HarnessEvent,
    HarnessResult,
    HarnessRunner,
)
from .runner_utils import DEFAULT_TIMEOUT_SECONDS, RunAbort
from .safety import assert_workspace_safe, protect_root, protected_roots
from .workspace import changes_since, git_files_changed, is_runner_artifact, snapshot_changes

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "EVENT_KINDS",
    "BudgetMeter",
    "ClaudeCodeRunner",
    "CliHarnessExecutor",
    "CodexRunner",
    "CostEstimator",
    "EventCallback",
    "EventKind",
    "HandoffBrief",
    "HarnessCaps",
    "HarnessEvent",
    "HarnessResult",
    "HarnessRunner",
    "OpencodeRunner",
    "RunAbort",
    "assert_workspace_safe",
    "changes_since",
    "git_files_changed",
    "is_runner_artifact",
    "protect_root",
    "protected_roots",
    "snapshot_changes",
]
