"""CLI harness runners in the core: value types, workspace guard and the executor adapter.

No real Claude/Codex/opencode runs here: each vehicle is a small fake executable on PATH
that replays canned JSONL, so the runners drive an actual subprocess.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from fei2_agent_core import (
    Claim,
    InMemoryWorkStore,
    ReceiptOutcome,
    SeatKind,
    run_claimed,
)
from fei2_agent_core.harness import (
    ClaudeCodeRunner,
    CliHarnessExecutor,
    CodexRunner,
    HandoffBrief,
    HarnessCaps,
    HarnessEvent,
    HarnessResult,
    HarnessRunner,
    OpencodeRunner,
    assert_workspace_safe,
    protect_root,
    safety,
)
from fei2_agent_core.testing import EXECUTOR_CHECKS
from fei2_agent_core.testing._fixtures import HOUR, T0, seat, work_item

# ---------------------------------------------------------------------------
# Fake CLIs
# ---------------------------------------------------------------------------

CLAUDE_OK = [
    {"type": "system", "subtype": "init", "session_id": "claude-1", "model": "fake"},
    {"type": "assistant", "message": {"usage": {}, "content": [{"type": "text", "text": "working"}]}},
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "claude finished",
        "total_cost_usd": 0.02,
        "usage": {"input_tokens": 3, "output_tokens": 4},
    },
]
CODEX_OK = [
    {"type": "thread.started", "thread_id": "codex-1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "codex finished"}},
    {"type": "turn.completed", "usage": {"input_tokens": 1000, "output_tokens": 500}},
]
OPENCODE_OK = [
    {"type": "step_start", "sessionID": "oc-1", "part": {}},
    {"type": "text", "sessionID": "oc-1", "part": {"text": "opencode finished"}},
    {
        "type": "step_finish",
        "sessionID": "oc-1",
        "part": {"cost": 0.03, "tokens": {"input": 10, "output": 5}},
    },
]
SESSION_IDS = {"claude": "claude-1", "codex": "codex-1", "opencode": "oc-1"}


def fake_price(model: str, tokens_in: int, tokens_out: int) -> float:
    return tokens_in * 0.001 + tokens_out * 0.002



def install_fake_cli(bin_dir: Path, name: str, events: list[dict], exit_code: int = 0) -> None:
    """An executable `name` that answers `--help` and otherwise replays `events`."""
    script = bin_dir / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:2] == ['--help']:\n"
        "    print('usage: --safe-mode'); raise SystemExit(0)\n"
        f"for event in {events!r}:\n"
        "    print(json.dumps(event), flush=True)\n"
        f"raise SystemExit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    subprocess.run(["git", "init", "--quiet", str(ws)], check=True)
    return ws


@pytest.fixture
def fake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


@pytest.fixture(autouse=True)
def _isolated_protected_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safety, "_protected", {})


def _runner(vehicle: str) -> HarnessRunner:
    if vehicle == "claude":
        return ClaudeCodeRunner()
    if vehicle == "codex":
        return CodexRunner("fake-model", cost_estimator=fake_price)
    return OpencodeRunner("fake/model")


VEHICLE_EVENTS = {"claude": CLAUDE_OK, "codex": CODEX_OK, "opencode": OPENCODE_OK}


@pytest.fixture(params=sorted(VEHICLE_EVENTS))
def vehicle(request: pytest.FixtureRequest, fake_bin: Path) -> str:
    install_fake_cli(fake_bin, request.param, VEHICLE_EVENTS[request.param])
    return request.param


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


def test_event_kind_is_validated():
    assert HarnessEvent(kind="turn").payload == {}
    with pytest.raises(ValueError, match="kind"):
        HarnessEvent(kind="telepathy")  # type: ignore[arg-type]


def test_value_types_are_frozen_and_keyword_only():
    result = HarnessResult()
    with pytest.raises(FrozenInstanceError):
        result.exit_status = "error"  # type: ignore[misc]
    with pytest.raises(TypeError):
        HarnessCaps(2.5)  # type: ignore[misc]
    assert HarnessResult().files_changed is not HarnessResult().files_changed


def test_handoff_brief_requires_its_fields():
    with pytest.raises(TypeError):
        HandoffBrief(done="d", stuck="s")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Workspace guard
# ---------------------------------------------------------------------------


def test_workspace_guard_refuses_overlap_in_both_directions(tmp_path: Path):
    protected = tmp_path / "engine"
    (protected / "pkg").mkdir(parents=True)
    protect_root(protected, label="the engine tree", reason="never edit the engine")
    assert_workspace_safe(tmp_path / "elsewhere")
    for overlapping in (protected, protected / "pkg", tmp_path):
        with pytest.raises(ValueError, match="the engine tree.*never edit the engine"):
            assert_workspace_safe(overlapping)


def test_a_runner_refuses_a_protected_workspace(fake_bin: Path, workspace: Path):
    install_fake_cli(fake_bin, "claude", CLAUDE_OK)
    protect_root(workspace)
    with pytest.raises(ValueError, match="refusing harness run"):
        ClaudeCodeRunner().start("go", workspace, HarnessCaps())


# ---------------------------------------------------------------------------
# Runners against a fake binary
# ---------------------------------------------------------------------------


def test_runner_reports_what_the_cli_reported(vehicle: str, workspace: Path):
    events: list[HarnessEvent] = []
    result = _runner(vehicle).start("go", workspace, HarnessCaps(), events.append)
    assert result.exit_status == "success"
    assert result.final_text == f"{vehicle} finished"
    assert result.session_id == SESSION_IDS[vehicle]
    assert events[-1].kind == "completed"


def test_codex_prices_tokens_with_the_injected_estimator(fake_bin: Path, workspace: Path):
    install_fake_cli(fake_bin, "codex", CODEX_OK)
    result = _runner("codex").start("go", workspace, HarnessCaps())
    assert result.cost_is_estimate
    assert result.cost_usd == pytest.approx(2.0)  # 1000 in * 0.001 + 500 out * 0.002


# ---------------------------------------------------------------------------
# ExecutorAdapter
# ---------------------------------------------------------------------------


def _executor(vehicle: str, workspace: Path, **kw) -> CliHarnessExecutor:
    return CliHarnessExecutor(_runner(vehicle), workspace=workspace, **kw)


@pytest.mark.parametrize("check", EXECUTOR_CHECKS)
def test_cli_harness_executor_satisfies_the_contract_kit(check: str, vehicle: str, workspace: Path):
    EXECUTOR_CHECKS[check](lambda: _executor(vehicle, workspace))


def test_success_is_a_succeeded_receipt_with_the_final_text(vehicle: str, workspace: Path):
    seen: list[HarnessResult] = []
    executor = _executor(vehicle, workspace, on_result=lambda item, claim, result: seen.append(result))
    assert executor.kind is SeatKind.NATIVE
    claim = _claim(executor)
    receipt = executor.execute(work_item(), claim)
    assert receipt.outcome is ReceiptOutcome.SUCCEEDED
    assert receipt.detail == f"{vehicle} finished"
    assert [r.final_text for r in seen] == [f"{vehicle} finished"]


def test_failing_cli_is_a_failed_receipt_so_the_item_can_be_reclaimed(fake_bin: Path, workspace: Path):
    install_fake_cli(fake_bin, "opencode", [{"type": "error", "error": {"message": "invalid api key"}}], exit_code=1)
    receipt = _executor("opencode", workspace).execute(work_item(), _claim(_executor("opencode", workspace)))
    assert receipt.outcome is ReceiptOutcome.FAILED
    assert receipt.detail == "error: invalid api key"


def test_a_missing_binary_is_a_failed_receipt_not_a_crash(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    executor = _executor("claude", workspace)
    receipt = executor.execute(work_item(), _claim(executor))
    assert receipt.outcome is ReceiptOutcome.FAILED
    assert "claude CLI not found" in receipt.detail


def test_prompt_and_workspace_can_depend_on_the_item(fake_bin: Path, workspace: Path):
    install_fake_cli(fake_bin, "claude", CLAUDE_OK)
    prompts: list[str] = []

    class Spy(ClaudeCodeRunner):
        def start(self, prompt, workspace, caps, on_event=None):
            prompts.append(f"{prompt}@{workspace.name}")
            return super().start(prompt, workspace, caps, on_event)

    executor = CliHarnessExecutor(
        Spy(), workspace=lambda item: workspace, prompt=lambda item: f"do {item.title}"
    )
    executor.execute(work_item(), _claim(executor))
    assert prompts == ["do item w1@workspace"]


def test_a_human_seat_is_refused(workspace: Path):
    with pytest.raises(ValueError, match="HUMAN"):
        CliHarnessExecutor(ClaudeCodeRunner(), workspace=workspace, kind=SeatKind.HUMAN)


def test_run_claimed_claims_before_running_and_records_the_receipt(fake_bin: Path, workspace: Path):
    install_fake_cli(fake_bin, "claude", CLAUDE_OK)
    store, executor, item = InMemoryWorkStore(), _executor("claude", workspace), work_item()
    store.submit(item)
    receipt = run_claimed(
        store, executor, item, seat("s1", executor.kind), now=T0, lease=HOUR, idempotency_key="k1"
    )
    assert receipt is not None and receipt.outcome is ReceiptOutcome.SUCCEEDED
    assert store.claim(item.id, seat("s2", executor.kind), now=T0, lease=HOUR, idempotency_key="k2").claim is None


def _claim(executor: CliHarnessExecutor) -> Claim:
    return Claim(
        id="c1", work_item_id="w1", holder=seat("s1", executor.kind),
        leased_at=T0, expires_at=T0 + HOUR, idempotency_key="k1",
    )

