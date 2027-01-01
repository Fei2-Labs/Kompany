"""Why a turn-capped native run stopped (issue #208).

Scripted fake LLMs, no network: every tool observation comes from a
patched ``registry.dispatch``.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from kompany.core.harness.native_runner import NativeRunner, NativeTurn, ToolCall
from kompany.core.harness.protocol import HarnessCaps
from kompany.core.harness.turn_diagnostics import (
    PROGRESS_MARKER,
    TurnTracker,
    call_key,
    classify_failure,
)
from kompany.llm.client_parts._types import ToolCallRequest


class ToolLLM:
    """Native tool_use fake; ``script(i)`` returns (tool_calls, text)."""

    def __init__(self, script):
        self.script = script
        self.calls = []

    def supports_native_tools(self, model):
        return True

    def call_with_tools(self, **kwargs):
        # Snapshot the messages: the runner keeps appending to the list.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        tool_calls, text = self.script(len(self.calls))
        return SimpleNamespace(
            text=text, tool_calls=tool_calls, raw_assistant_message=None,
            cost_usd=0.0, input_tokens=1, output_tokens=1, _cost_recorded=True,
        )


class JsonLLM:
    """JSON-protocol fake; ``script(i)`` returns a NativeTurn."""

    def __init__(self, script):
        self.script = script
        self.calls = []

    def call_structured(self, **kwargs):
        self.calls.append(kwargs)
        turn = self.script(len(self.calls))
        return SimpleNamespace(
            text=turn.model_dump_json(), parsed=turn, cost_usd=0.0,
            input_tokens=1, output_tokens=1, _cost_recorded=True,
        )


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=str(ws), check=True)
    return ws


def _fetch(i, url):
    return ToolCallRequest(call_id=f"c{i}", name="web_fetch", arguments={"url": url})


def _patch_dispatch(monkeypatch, runner, func):
    seen = []

    def dispatch(name, args, ctx):
        seen.append((name, dict(args)))
        return func(name, args, len(seen))

    monkeypatch.setattr(runner._registry, "dispatch", dispatch)
    return seen


def _forbidden(name, args, n):
    return f"GET {args['url']} -> 403 (text/html)\n\nForbidden"


# (a) ---------------------------------------------------------------------
def test_failing_fetches_on_different_urls_are_named_with_a_count(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, f"https://site{i}.example/page")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner, _forbidden)

    result = runner.start("research", workspace, HarnessCaps(max_turns=10))

    assert result.exit_status == "error_max_turns"
    assert result.error.startswith(
        "turn cap 10 reached: 10/10 turns had a failing tool call "
        "(web_fetch HTTP 403 \u00d710)"
    )
    assert "https://" not in result.error
    assert "10 tool calls (10 distinct), 0 repeated" in result.error
    assert result.error.endswith("10 failed")


def test_mixed_failure_kinds_are_counted_apart(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, f"https://s{i}.example")], ""))
    runner = NativeRunner(model="m", llm_client=llm)

    def obs(name, args, n):
        if n % 3 == 0:
            return (f"ERROR: web_fetch failed for {args['url']}: "
                    "ConnectTimeout: timed out")
        return _forbidden(name, args, n)

    _patch_dispatch(monkeypatch, runner, obs)
    result = runner.start("research", workspace, HarnessCaps(max_turns=9))
    assert "9/9 turns had a failing tool call" in result.error
    assert "(web_fetch HTTP 403 \u00d76, web_fetch ConnectTimeout \u00d73)" in result.error


# (b) ---------------------------------------------------------------------
def test_thirty_successful_tool_turns_say_no_tool_errors(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, f"https://s{i}.example")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(
        monkeypatch, runner,
        lambda name, args, n: f"GET {args['url']} -> 200 (text/html)\n\npage {n}",
    )
    result = runner.start("research", workspace, HarnessCaps(max_turns=30))
    assert result.exit_status == "error_max_turns"
    assert result.error.startswith(
        "turn cap 30 reached: 30/30 turns made progress (0 tool errors)"
    )
    assert "30 tool calls (30 distinct), 0 repeated" in result.error


# (c) ---------------------------------------------------------------------
def test_same_failing_call_four_times_ends_runtime_blocked(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, "https://same.example/x")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner, _forbidden)

    result = runner.start("research", workspace, HarnessCaps(max_turns=30))

    assert result.exit_status == "runtime_blocked"
    assert len(llm.calls) == 4
    assert "web_fetch failed 4 times in a row" in result.error
    assert "HTTP 403" in result.error
    # The 3rd failure told the model to stop retrying (seen on call 4).
    tool_msgs = [m for m in llm.calls[3]["messages"] if m.get("role") == "tool"]
    assert "Stop retrying it" in tool_msgs[-1]["content"]
    assert not any(
        "Stop retrying" in m.get("content", "")
        for m in llm.calls[2]["messages"] if m.get("role") == "tool"
    )


def test_different_failure_on_the_same_call_restarts_the_count(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, "https://same.example/x")], ""))
    runner = NativeRunner(model="m", llm_client=llm)

    def obs(name, args, n):
        if n == 3:
            return "ERROR: web_fetch failed for x: ConnectTimeout: timed out"
        return _forbidden(name, args, n)

    _patch_dispatch(monkeypatch, runner, obs)
    result = runner.start("research", workspace, HarnessCaps(max_turns=10))
    assert result.exit_status == "runtime_blocked"
    # 403, 403, timeout (count restarts), 403, 403, 403 (hint), 403 -> stop
    assert len(llm.calls) == 7


# (d) ---------------------------------------------------------------------
def test_capped_native_run_stores_the_progress_summary(workspace, monkeypatch):
    def script(i):
        if i < 6:
            return [_fetch(i, f"https://s{i}.example")], ""
        return [], f"{PROGRESS_MARKER} read 5 pages; left: write the report."

    llm = ToolLLM(script)
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(
        monkeypatch, runner,
        lambda name, args, n: f"GET {args['url']} -> 200 (text/html)\n\nok {n}",
    )
    result = runner.start("research", workspace, HarnessCaps(max_turns=6))

    assert result.exit_status == "error_max_turns"
    assert result.final_text.startswith(PROGRESS_MARKER)
    assert "left: write the report" in result.final_text
    assert "5/6 turns made progress (0 tool errors)" in result.error
    assert "1 turns called no tool" in result.error

    def texts(call):
        out = []
        for m in call["messages"]:
            c = m.get("content")
            out.append(c if isinstance(c, str) else str(c))
        return "\n".join(out)

    assert "3 turns left" in texts(llm.calls[3])  # turn 4 of 6
    assert "3 turns left" not in texts(llm.calls[2])
    assert "This is your last turn" in texts(llm.calls[5])


def test_native_final_answer_on_the_last_turn_is_still_success(workspace, monkeypatch):
    def script(i):
        if i < 4:
            return [_fetch(i, f"https://s{i}.example")], ""
        return [], "Here is the finished report."

    llm = ToolLLM(script)
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner, lambda *a: "GET u -> 200 (x)\n\nok")
    result = runner.start("research", workspace, HarnessCaps(max_turns=4))
    assert result.exit_status == "success"
    assert result.final_text == "Here is the finished report."


def test_capped_json_run_stores_the_progress_summary(workspace):
    def script(i):
        if i < 5:
            return NativeTurn(
                thought="write",
                tool=ToolCall(name="write_file",
                              args={"path": f"f{i}.txt", "content": "x"}),
            )
        return NativeTurn(thought="out of turns", done=False,
                          final_text="Wrote f1-f4; left: f5.")

    llm = JsonLLM(script)
    runner = NativeRunner(model="m", llm_client=llm)
    result = runner.start("go", workspace, HarnessCaps(max_turns=5))
    assert result.exit_status == "error_max_turns"
    assert result.final_text == "Wrote f1-f4; left: f5."
    assert "3 turns left" in llm.calls[2]["prompt"]
    assert "This is your last turn" in llm.calls[4]["prompt"]


def test_small_caps_get_no_turn_notices(workspace):
    llm = JsonLLM(lambda i: NativeTurn(
        thought="t", tool=ToolCall(name="write_file",
                                   args={"path": f"f{i}.txt", "content": "x"})))
    runner = NativeRunner(model="m", llm_client=llm)
    result = runner.start("go", workspace, HarnessCaps(max_turns=3))
    assert result.exit_status == "error_max_turns"
    assert result.final_text == ""
    assert not any("[runtime]" in c["prompt"] for c in llm.calls)


# (e) ---------------------------------------------------------------------
def test_json_loop_gets_the_same_counts(workspace, monkeypatch):
    llm = JsonLLM(lambda i: NativeTurn(
        thought="fetch",
        tool=ToolCall(name="web_fetch", args={"url": f"https://s{i}.example"})))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner, _forbidden)
    result = runner.start("research", workspace, HarnessCaps(max_turns=10))
    assert result.exit_status == "error_max_turns"
    assert result.error.startswith(
        "turn cap 10 reached: 10/10 turns had a failing tool call "
        "(web_fetch HTTP 403 \u00d710)"
    )


def test_json_loop_stops_the_same_failing_call(workspace, monkeypatch):
    llm = JsonLLM(lambda i: NativeTurn(
        thought="fetch",
        tool=ToolCall(name="web_fetch", args={"url": "https://same.example"})))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner, _forbidden)
    result = runner.start("research", workspace, HarnessCaps(max_turns=30))
    assert result.exit_status == "runtime_blocked"
    assert len(llm.calls) == 4
    assert "Stop retrying it" in llm.calls[3]["prompt"]


# (f) ---------------------------------------------------------------------
def test_same_successful_call_with_same_result_hints_then_stops(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, "https://same.example/a")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner,
                    lambda *a: "GET u -> 200 (text/html)\n\nsame page")
    result = runner.start("research", workspace, HarnessCaps(max_turns=30))

    assert result.exit_status == "runtime_blocked"
    assert len(llm.calls) == 4
    assert "returned the same result each time" in result.error
    hinted = [m["content"] for m in llm.calls[3]["messages"] if m.get("role") == "tool"]
    assert "the result has not changed" in hinted[-1]
    earlier = [m["content"] for m in llm.calls[2]["messages"] if m.get("role") == "tool"]
    assert not any("has not changed" in c for c in earlier)


def test_changed_result_gives_no_hint_and_no_stop(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, "https://same.example/a")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner,
                    lambda name, args, n: f"GET u -> 200 (text/html)\n\nv{n}")
    result = runner.start("research", workspace, HarnessCaps(max_turns=8))
    assert result.exit_status == "error_max_turns"
    tool_msgs = [m["content"] for m in llm.calls[-1]["messages"] if m.get("role") == "tool"]
    assert not any("[runtime]" in c for c in tool_msgs)
    assert "8 tool calls (1 distinct), 0 repeated" in result.error


def test_polled_tools_are_left_out_of_the_same_result_stop(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([ToolCallRequest(call_id=f"p{i}", name="job_status",
                                              arguments={"id": "1"})], ""))
    runner = NativeRunner(model="m", llm_client=llm, polled_tools=["job_status"])
    _patch_dispatch(monkeypatch, runner, lambda *a: "running")
    result = runner.start("wait", workspace, HarnessCaps(max_turns=6))
    assert result.exit_status == "error_max_turns"
    assert "5 repeated an earlier call with the same result" in result.error


def test_tools_marked_polled_on_the_registry_are_left_out(workspace):
    from kompany.core.agent_tools.base import FunctionTool
    from kompany.core.agent_tools.registry import ToolRegistry
    from kompany.plugins.contract import SideEffect

    tool = FunctionTool(
        name="job_status", description="", parameters={"type": "object"},
        side_effect=SideEffect.READ, func=lambda a, c: "running", polled=True,
    )
    llm = ToolLLM(lambda i: ([ToolCallRequest(call_id=f"p{i}", name="job_status",
                                              arguments={})], ""))
    runner = NativeRunner(model="m", llm_client=llm, registry=ToolRegistry([tool]))
    result = runner.start("wait", workspace, HarnessCaps(max_turns=5))
    assert result.exit_status == "error_max_turns"


# (g) ---------------------------------------------------------------------
def test_cap_text_counts_repeated_calls(workspace, monkeypatch):
    urls = ["https://a.example", "https://b.example"]
    llm = ToolLLM(lambda i: ([_fetch(i, urls[i % 2])], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner,
                    lambda name, args, n: f"GET {args['url']} -> 200 (x)\n\nsame")
    result = runner.start("research", workspace, HarnessCaps(max_turns=6))
    assert result.exit_status == "error_max_turns"
    assert result.error.endswith(
        "6 tool calls (2 distinct), 4 repeated an earlier call with the same "
        "result, 0 failed"
    )


# compression keeps the arguments ------------------------------------------
def test_compressed_history_names_the_arguments(workspace, monkeypatch):
    llm = ToolLLM(lambda i: ([_fetch(i, f"https://s{i}.example/p")], ""))
    runner = NativeRunner(model="m", llm_client=llm)
    _patch_dispatch(monkeypatch, runner,
                    lambda name, args, n: f"GET {args['url']} -> 200 (x)\n\nok")
    runner.start("research", workspace, HarnessCaps(max_turns=12))
    summary = next(
        m["content"] for m in llm.calls[-1]["messages"]
        if isinstance(m.get("content"), str)
        and m["content"].startswith("Summary of earlier turns")
    )
    assert 'web_fetch({"url": "https://s1.example/p"})' in summary


# classification -----------------------------------------------------------
@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        ("GET https://x.example -> 403 (text/html)\n\nno", "HTTP 403"),
        ("GET https://x.example -> 200 (text/html)\n\nok", None),
        ("ERROR: web_fetch failed for https://x: ConnectTimeout: t", "ConnectTimeout"),
        ("ERROR: tool x failed: ValueError: bad", "ValueError"),
        ("GATED: tool 'email_send' requires founder approval", "GATED"),
        ('{"result": {"status": "NO_MATCH", "detail": "x"}}', "NO_MATCH"),
        ('{"result": {"status": "EMPTY"}}', "EMPTY"),
        ('{"result": {"status": "locator_timeout"}}', "locator_timeout"),
        ('{"result": {"status": "ok"}}', None),
        ("Wrote 2 bytes to a.txt", None),
        ("", None),
    ],
)
def test_classify_failure(observation, expected):
    assert classify_failure(observation) == expected


def test_generic_error_class_drops_the_url():
    kind = classify_failure("ERROR: web_fetch refused https://10.0.0.1/x: private address")
    assert kind is not None and "10.0.0.1" not in kind


def test_call_key_normalizes_argument_order_and_whitespace():
    assert call_key("t", {"a": " x ", "b": 1}) == call_key("t", {"b": 1, "a": "x"})


def test_tracker_counts_turns_without_a_tool():
    tracker = TurnTracker()
    tracker.end_turn()
    tracker.record_call("read_file", {"path": "a"}, "hello")
    tracker.end_turn()
    assert tracker.summary().startswith("1/2 turns made progress (0 tool errors); 1 turns called no tool")
