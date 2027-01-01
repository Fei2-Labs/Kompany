"""Lone UTF-16 surrogates must not fail a tool result, task, DB, audit or model request."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

from kompany.core.agent_tools import FunctionTool, SideEffect, ToolRegistry
from kompany.core.harness.native_runner import NativeRunner
from kompany.core.harness.protocol import HarnessCaps
from kompany.core.text import (
    REPLACEMENT_CHAR,
    clean_chunks,
    clean_text,
    clean_value,
    cut_text,
    truncate_text,
)
from kompany.llm.client import LLMClient
from kompany.llm.client_parts._types import ToolCallRequest, ToolSpec
from kompany.llm.cost_tracker import CostTracker
from kompany.state.audit import AuditLog
from kompany.state.database import Database

HIGH = "\ud83d"
LOW = "\ude00"
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
SKIN = "\U0001f44d\U0001f3fd"


def test_clean_text_joins_pairs_and_replaces_lone_surrogates():
    assert clean_text(HIGH) == REPLACEMENT_CHAR
    assert clean_text("\udc00") == REPLACEMENT_CHAR
    assert clean_text(HIGH + LOW) == "\U0001f600"
    assert clean_text("a" + HIGH + "b\udc00") == "a" + REPLACEMENT_CHAR + "b" + REPLACEMENT_CHAR
    # A pair split over two chunks survives when the chunks are joined first.
    assert clean_chunks(["before ", HIGH, LOW, " after"]) == "before \U0001f600 after"
    assert clean_text("a" + HIGH) + clean_text(LOW + "b") == "a" + REPLACEMENT_CHAR * 2 + "b"


def test_clean_text_leaves_normal_emoji_unchanged():
    normal = f"plain \U0001f600 {SKIN} {FAMILY} \U0001f1f8\U0001f1ea"
    assert clean_text(normal) == normal
    assert clean_chunks([normal], sep="\n") == normal


def test_clean_value_is_recursive():
    value = {
        "text": "x" + HIGH,
        "nested": [LOW, ("pair", HIGH + LOW)],
        "number": 3,
    }
    cleaned = clean_value(value)
    assert cleaned == {
        "text": "x" + REPLACEMENT_CHAR,
        "nested": [REPLACEMENT_CHAR, ("pair", "\U0001f600")],
        "number": 3,
    }


def test_truncate_text_never_splits_emoji_clusters():
    assert truncate_text("a" * 5 + SKIN, 6) == "a" * 5
    assert cut_text("a" * 5 + FAMILY, 7) == "a" * 5
    assert cut_text("a" * 4 + "\U0001f1f8\U0001f1ea", 5) == "a" * 4
    cut = truncate_text("x" * 3 + HIGH + "y", 4, suffix="...")
    assert cut == "x" * 3 + REPLACEMENT_CHAR + "..."
    assert truncate_text(f"ok {SKIN}", 100) == f"ok {SKIN}"


class _Settings:
    anthropic_api_key = "k"
    openai_api_key = ""
    custom_api_key = ""
    custom_base_url = ""
    model_source = None

    def get_api_key_for_provider(self, name):
        return ""


def _anthropic_client(capture: dict, blocks: list):
    def create(**kwargs):
        capture.update(kwargs)
        return SimpleNamespace(
            content=blocks,
            usage=SimpleNamespace(input_tokens=5, output_tokens=2),
            stop_reason="end_turn",
        )

    return SimpleNamespace(messages=SimpleNamespace(create=create))


def test_model_request_and_response_are_cleaned():
    capture: dict = {}
    blocks = [SimpleNamespace(
        type="text", text="ok" + HIGH + LOW + SKIN + "\udc00",
    )]
    client = LLMClient(_Settings(), cost_tracker=CostTracker())
    client._anthropic_client = _anthropic_client(capture, blocks)

    resp = client.call("claude-x", "sys" + HIGH, "prompt" + LOW)

    assert capture["system"] == "sys" + REPLACEMENT_CHAR
    assert capture["messages"] == [{"role": "user", "content": "prompt" + REPLACEMENT_CHAR}]
    assert json.dumps(capture, ensure_ascii=False).encode("utf-8")
    assert resp.text == "ok\U0001f600" + SKIN + REPLACEMENT_CHAR
    resp.text.encode("utf-8")


def test_model_tool_request_messages_and_tools_are_cleaned():
    capture: dict = {}
    blocks = [SimpleNamespace(
        type="tool_use", id="toolu_1", name="web_fetch",
        input={"url": "https://x.test/" + HIGH},
    )]
    client = LLMClient(_Settings(), cost_tracker=CostTracker())
    client._anthropic_client = _anthropic_client(capture, blocks)

    resp = client.call_with_tools(
        model="claude-x",
        system="s" + HIGH,
        messages=[{"role": "user", "content": "go " + LOW}],
        tools=[ToolSpec("web_fetch", "fetch " + HIGH, {"type": "object", "properties": {}})],
    )

    assert capture["system"] == "s" + REPLACEMENT_CHAR
    assert capture["messages"][0]["content"] == "go " + REPLACEMENT_CHAR
    assert capture["tools"][0]["description"] == "fetch " + REPLACEMENT_CHAR
    assert resp.tool_calls[0].arguments["url"] == "https://x.test/" + REPLACEMENT_CHAR
    json.dumps(capture, ensure_ascii=False).encode("utf-8")


def test_database_stores_lone_high_lone_low_and_split_pair(tmp_path):
    db = Database(tmp_path)
    values = [
        ("high", HIGH),
        ("low", "\udc00"),
        ("pair", HIGH + LOW),
        ("emoji", f"{SKIN} {FAMILY}"),
    ]
    for key, value in values:
        db.execute(
            "INSERT INTO company_config (key, value, updated_at) VALUES (?, ?, datetime('now'))",
            (key, value),
        )
    db.commit()

    rows = {
        row["key"]: row["value"]
        for row in db.execute(
            "SELECT key, value FROM company_config WHERE key IN ('high', 'low', 'pair', 'emoji')"
        ).fetchall()
    }
    assert rows["high"] == REPLACEMENT_CHAR
    assert rows["low"] == REPLACEMENT_CHAR
    assert rows["pair"] == "\U0001f600"
    assert rows["emoji"] == f"{SKIN} {FAMILY}"
    for value in rows.values():
        value.encode("utf-8")

    # The SQLite adapter is also the last guard on direct connection writes.
    db.conn.execute(
        "INSERT INTO company_config (key, value, updated_at) VALUES ('direct', ?, datetime('now'))",
        (HIGH + "x",),
    )
    db.conn.commit()
    direct = db.execute(
        "SELECT value FROM company_config WHERE key = 'direct'"
    ).fetchone()["value"]
    assert direct == REPLACEMENT_CHAR + "x"
    direct.encode("utf-8")


def test_audit_log_stores_valid_utf8_for_lone_surrogates(tmp_path):
    audit = AuditLog(Database(tmp_path))
    audit.record(
        "task.failed",
        "Task execution failed",
        detail={
            "error": "bad " + HIGH,
            "text": "low " + "\udc00" + " pair " + HIGH + LOW + " " + FAMILY,
        },
    )
    audit.record("raw", "raw detail", detail="raw " + HIGH)

    events = audit.recent()
    by_type = {event["event_type"]: event["detail"] for event in events}
    detail = json.loads(by_type["task.failed"])
    assert detail["error"] == "bad " + REPLACEMENT_CHAR
    assert detail["text"] == (
        "low " + REPLACEMENT_CHAR + " pair \U0001f600 " + FAMILY
    )
    assert by_type["raw"] == "raw " + REPLACEMENT_CHAR
    for raw in by_type.values():
        raw.encode("utf-8")


class _FakeToolLLM:
    def __init__(self):
        self.calls: list[dict] = []

    def supports_native_tools(self, model: str) -> bool:
        return True

    def call_with_tools(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return SimpleNamespace(
                text="calling tool",
                tool_calls=[ToolCallRequest("toolu_1", "leaky", {})],
                raw_assistant_message={
                    "role": "assistant",
                    "content": [{
                        "type": "tool_use", "id": "toolu_1",
                        "name": "leaky", "input": {},
                    }],
                },
                stop_reason="tool_use",
                cost_usd=0.0,
                input_tokens=1,
                output_tokens=1,
                model="m",
                _cost_recorded=True,
            )
        return SimpleNamespace(
            text="done " + HIGH + LOW + FAMILY,
            tool_calls=[],
            raw_assistant_message={"role": "assistant", "content": "done"},
            stop_reason="end_turn",
            cost_usd=0.0,
            input_tokens=1,
            output_tokens=1,
            model="m",
            _cost_recorded=True,
        )


def test_tool_result_with_surrogates_completes_and_stores_utf8(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=str(workspace), check=True)

    chunks = [
        "high=" + HIGH,
        " low=" + "\udc00",
        " pair=" + HIGH,
        LOW,
        " family=" + FAMILY + " skin=" + SKIN,
    ]
    leaky = FunctionTool(
        name="leaky",
        description="returns cut web text",
        parameters={"type": "object", "properties": {}},
        side_effect=SideEffect.READ,
        func=lambda args, ctx: "".join(chunks),
    )
    llm = _FakeToolLLM()
    runner = NativeRunner(
        model="claude-x",
        llm_client=llm,
        registry=ToolRegistry([leaky]),
    )
    result = runner.start("read web", workspace, HarnessCaps(max_turns=4))

    assert result.exit_status == "success"
    assert result.final_text == "done \U0001f600" + FAMILY
    assert result.final_text.encode("utf-8")

    tool_result = llm.calls[1]["messages"][-1]["content"][0]["content"]
    assert tool_result == (
        "high=" + REPLACEMENT_CHAR + " low=" + REPLACEMENT_CHAR
        + " pair=\U0001f600 family=" + FAMILY + " skin=" + SKIN
    )
    tool_result.encode("utf-8")

    transcript = (
        workspace / ".native-session" / f"{result.session_id}.jsonl"
    ).read_bytes().decode("utf-8")
    assert "pair=\U0001f600" in transcript
    assert "skin=" + SKIN in transcript
    for line in transcript.splitlines():
        json.loads(line)
    transcript.encode("utf-8")
