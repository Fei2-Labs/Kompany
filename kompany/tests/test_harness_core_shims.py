"""The harness runners live in fei2-agent-core (ADR-0012); Kompany reaches them through shims.

These pin what the shims promise: the old module paths are the moved modules, the
core's workspace guard protects Kompany's own source tree, and a result produced by a
core runner books cost through the unchanged executor path.
"""

from __future__ import annotations

import importlib
import json
import os
import stat
import sys

import pytest
from fei2_agent_core import harness as core_harness

from kompany.core.harness import ClaudeCodeRunner
from kompany.core.harness.safety import kompany_source_root
from kompany.core.harness_execution import execute_harness_task
from kompany.core.runner import ProjectRunResult
from tests.test_harness_execution import FakeEngine, _make_project, _make_task


@pytest.mark.parametrize("name", ["runner_utils", "budget", "claude_code_runner", "opencode_runner"])
def test_moved_modules_are_aliased_not_copied(name):
    assert importlib.import_module(f"kompany.core.harness.{name}") is importlib.import_module(
        f"fei2_agent_core.harness.{name}"
    )


def test_core_guard_protects_the_kompany_source_tree():
    with pytest.raises(ValueError, match="Kompany source tree"):
        core_harness.assert_workspace_safe(kompany_source_root())


def test_a_core_runner_result_books_cost_through_the_unchanged_executor_path(tmp_path, monkeypatch):
    claude_events = [
        {"type": "system", "subtype": "init", "session_id": "s1", "model": "fake"},
        {
            "type": "result", "subtype": "success", "is_error": False, "result": "done",
            "total_cost_usd": 0.12, "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "if sys.argv[1:2] == ['--help']: raise SystemExit(0)\n"
        f"for e in {claude_events!r}: print(json.dumps(e), flush=True)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    engine = FakeEngine(tmp_path)
    project = _make_project(engine)
    task = _make_task(engine, project)
    result = ProjectRunResult(project_id=project.id)

    execute_harness_task(engine, ClaudeCodeRunner(), task, project, result)

    assert len(engine.cost_tracker.external_calls) == 1
    call = engine.cost_tracker.external_calls[0]
    assert (call["cost_usd"], call["tokens_in"], call["tokens_out"], call["is_estimate"]) == (0.12, 100, 50, False)
    assert call["project_id"] == project.id
    assert result.total_ai_cost == pytest.approx(0.12)
    assert json.dumps(engine.projects.list_tasks(project.id)[0].result["cost"]) == "0.12"
