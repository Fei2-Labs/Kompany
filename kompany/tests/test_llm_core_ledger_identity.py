"""Cost booking is unchanged by the provider layer living in ``fei2-agent-core``.

A fixed set of calls — Anthropic (text + native tools), OpenAI-compatible (text + native
tools, a prefix-fallback model) and the CLI providers (claude, codex, opencode) — runs
through the real ``LLMClient`` → ``CostTracker`` → ``Ledger`` path. The ledger rows,
totals, balance and per-call responses are compared to values captured from the code
**before** the provider layer moved (``GOLDEN``). The numbers are exactly what
``estimate_cost`` yields for the reported usage; nothing here is derived from the code
under test. The codex fixture carries ``cached_input_tokens`` on purpose: cache tokens
are not part of the booked usage today, and must stay out of it.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from kompany.llm.client import LLMClient
from kompany.llm.client_parts._types import ToolSpec
from kompany.llm.cost_tracker import CostTracker
from kompany.llm.providers import Provider
from kompany.state.database import Database
from kompany.state.ledger import Ledger
from kompany.state.models import LedgerCategory


class _Settings:
    anthropic_api_key = "sk-ant-test"
    openai_api_key = "sk-openai-test"
    custom_api_key = ""
    custom_base_url = ""
    model_source = None

    def get_api_key_for_provider(self, provider: str) -> str:
        return "k"


class _Anthropic:
    def __init__(self, in_tok: int, out_tok: int, blocks):
        self.messages = SimpleNamespace(create=lambda **kw: SimpleNamespace(
            content=blocks,
            usage=SimpleNamespace(input_tokens=in_tok, output_tokens=out_tok),
            stop_reason="end_turn",
        ))


class _OpenAI:
    def __init__(self, in_tok: int, out_tok: int, text: str):
        msg = SimpleNamespace(content=text, tool_calls=None)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=in_tok, completion_tokens=out_tok),
        )))


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["cli"], returncode=0, stdout=stdout, stderr="")


CLAUDE_JSON = json.dumps({"result": "claude says hi", "usage": {
    "input_tokens": 3100, "output_tokens": 420,
    "cache_creation_input_tokens": 900, "cache_read_input_tokens": 12000}})
CODEX_JSONL = "\n".join([
    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "codex says hi"}}),
    json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 24763, "cached_input_tokens": 24448, "output_tokens": 122}}),
])
OPENCODE_JSONL = "\n".join([
    json.dumps({"type": "text", "part": {"text": "opencode says hi"}}),
    json.dumps({"type": "step_finish", "part": {"cost": 0.0021, "tokens": {
        "input": 4000, "output": 700, "cache": {"read": 10, "write": 20}}}}),
])

# (action, model, description-prefix) → expected (text, in, out, cost_usd) and ledger amount
# Costs are USD per the PRICING table: tokens * rate / 1e6, summed for in + out.
GOLDEN_CALLS = [
    ("anthropic text", "claude-sonnet-4-20250514", "hello anthropic", "anthropic ok", 1200, 340, 0.0087),
    ("anthropic tools", "claude-opus-4-20250514", "use a tool", "thinking", 2000, 500, 0.0675),
    ("openai text", "gpt-4o", "hello openai", "openai ok", 1000, 250, 0.005),
    ("openai tools", "gpt-4o-mini", "use a tool", "done", 4000, 800, 0.00108),
    ("gemini text", "gemini-2.5-flash", "hello gemini", "gemini ok", 5000, 1000, 0.00135),
    ("unknown-model fallback", "mystery-model-1", "hello", "fallback ok", 1000, 1000, 0.018),
    ("claude-code cli", "claude-code:sonnet", "hello claude", "claude says hi", 3100, 420, 0.0156),
    ("codex cli", "codex:gpt-5", "hello codex", "codex says hi", 24763, 122, 0.032173750000000004),
    ("opencode cli", "opencode:openai/gpt-5", "hello opencode", "opencode says hi", 4000, 700, 0.012),
]
GOLDEN_TOTAL = sum(c[-1] for c in GOLDEN_CALLS)


def _run_fixture_calls(client: LLMClient) -> list:
    tool = ToolSpec(name="t", description="d")
    msgs = [{"role": "user", "content": "use a tool"}]
    out = []

    client._anthropic_client = _Anthropic(1200, 340, [SimpleNamespace(type="text", text="anthropic ok")])
    out.append(client.call("claude-sonnet-4-20250514", "sys", "hello anthropic", agent_name="CEO"))

    client._anthropic_client = _Anthropic(2000, 500, [SimpleNamespace(type="text", text="thinking")])
    out.append(client.call_with_tools("claude-opus-4-20250514", "sys", msgs, [tool], agent_name="CEO"))

    client._openai_clients[Provider.OPENAI] = _OpenAI(1000, 250, "openai ok")
    out.append(client.call("gpt-4o", "sys", "hello openai", agent_name="CEO"))

    client._openai_clients[Provider.OPENAI] = _OpenAI(4000, 800, "done")
    out.append(client.call_with_tools("gpt-4o-mini", "sys", msgs, [tool], agent_name="CEO"))

    client._openai_clients[Provider.GEMINI] = _OpenAI(5000, 1000, "gemini ok")
    out.append(client.call("gemini-2.5-flash", "sys", "hello gemini", agent_name="CEO"))

    # not in PRICING and no prefix match → default fallback pricing; falls back to Anthropic routing
    client._anthropic_client = _Anthropic(1000, 1000, [SimpleNamespace(type="text", text="fallback ok")])
    out.append(client.call("mystery-model-1", "sys", "hello", agent_name="CEO"))

    for model, stdout, prompt in (
        ("claude-code:sonnet", CLAUDE_JSON, "hello claude"),
        ("codex:gpt-5", CODEX_JSONL, "hello codex"),
        ("opencode:openai/gpt-5", OPENCODE_JSONL, "hello opencode"),
    ):
        with mock.patch("subprocess.run", return_value=_completed(stdout)):
            out.append(client.call(model, "sys", prompt, agent_name="CEO"))
    return out


@pytest.fixture
def world(tmp_path):
    ledger = Ledger(Database(tmp_path))
    ledger.record(amount=100.0, description="Capital", category=LedgerCategory.INCOME)
    tracker = CostTracker(ledger, settings=SimpleNamespace(model_source=None))
    return ledger, tracker, LLMClient(settings=_Settings(), cost_tracker=tracker)


def test_fixture_calls_book_identical_ledger_entries_and_totals(world):
    ledger, tracker, client = world
    responses = _run_fixture_calls(client)

    for resp, (label, model, _prompt, text, in_tok, out_tok, cost) in zip(responses, GOLDEN_CALLS):
        assert (resp.text, resp.input_tokens, resp.output_tokens) == (text, in_tok, out_tok), label
        assert resp.cost_usd == pytest.approx(cost, abs=1e-12), label

    rows = [r for r in reversed(ledger.get_recent(limit=50)) if r["category"] == LedgerCategory.AI_COST.value]
    assert len(rows) == len(GOLDEN_CALLS)
    for row, (label, _m, _p, _t, _i, _o, cost) in zip(rows, GOLDEN_CALLS):
        assert row["amount"] == pytest.approx(-cost, abs=1e-12), label
        assert row["description"].startswith("AI: ")
        assert row["approved_by"] == "auto"

    assert tracker.session_total == pytest.approx(GOLDEN_TOTAL, abs=1e-12)
    assert ledger.get_totals()[LedgerCategory.AI_COST.value] == pytest.approx(-GOLDEN_TOTAL, abs=1e-12)
    assert ledger.get_balance() == pytest.approx(100.0 - GOLDEN_TOTAL, abs=1e-12)
