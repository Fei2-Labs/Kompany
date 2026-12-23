"""Error, retry and rate-limit behavior through the real core providers.

The older tests replace ``LLMClient._call_*``; these drive the same paths with fake SDK
clients and a mocked ``subprocess.run`` so the ``fei2_agent_core.llm`` providers are what
raises. Classification, ``ProviderErrorHandler`` payloads, the watchdog's single retry and
Kompany's timeout hint must be exactly what they were when the transports lived here.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from kompany.core.run_context import run_scope
from kompany.core.watchdog import Watchdog
from kompany.llm.client import LLMClient
from kompany.llm.cost_tracker import CostTracker
from kompany.state.audit import AuditLog
from kompany.state.database import Database
from kompany.state.health_events import HealthEvents
from kompany.state.ledger import Ledger
from kompany.state.projects import Projects


class _Settings:
    anthropic_api_key = "k"
    openai_api_key = ""
    custom_api_key = ""
    custom_base_url = ""
    model_source = None

    def get_api_key_for_provider(self, name):
        return ""


class _SdkRateLimit(Exception):
    status_code = 429


def _anthropic_client(outcomes: list):
    """Fake SDK client: each ``create`` pops an outcome (an exception is raised)."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    ok = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(input_tokens=5, output_tokens=2),
        stop_reason="end_turn",
    )
    outcomes[:] = [ok if o == "ok" else o for o in outcomes]
    return SimpleNamespace(messages=SimpleNamespace(create=create)), calls


def test_sdk_rate_limit_reaches_the_error_handler_and_propagates():
    seen: list[dict] = []
    client = LLMClient(_Settings(), cost_tracker=None, provider_error_handler=seen.append)
    client._anthropic_client, calls = _anthropic_client([_SdkRateLimit("slow down")])

    with pytest.raises(_SdkRateLimit):
        client.call("claude-sonnet-4-20250514", "s", "p", agent_name="CEO", directive_id="d1")

    assert len(calls) == 1
    assert seen == [{
        "reason": "quota_exhausted",
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "agent_name": "CEO",
        "directive_id": "d1",
        "error_type": "_SdkRateLimit",
        "error": "slow down",
    }]


def test_a_non_quota_sdk_error_does_not_reach_the_handler():
    seen: list[dict] = []
    client = LLMClient(_Settings(), cost_tracker=None, provider_error_handler=seen.append)
    client._anthropic_client, _ = _anthropic_client([RuntimeError("connection reset")])
    with pytest.raises(RuntimeError, match="connection reset"):
        client.call("claude-sonnet-4-20250514", "s", "p")
    assert seen == []


def test_watchdog_retries_an_sdk_rate_limit_once_and_recovers(tmp_path):
    db = Database(tmp_path)
    health = HealthEvents(db)
    watchdog = Watchdog(
        health_events=health, projects=Projects(db), audit=AuditLog(db),
        scan_interval_seconds=1, stale_threshold_seconds=1,
    )
    ledger = Ledger(db)
    client = LLMClient(
        _Settings(), cost_tracker=CostTracker(ledger), audit_log=AuditLog(db),
        watchdog=watchdog, silent_timeout_seconds=5,
    )
    client._anthropic_client, calls = _anthropic_client([_SdkRateLimit("429"), "ok"])

    with run_scope():
        resp = client.call(
            "claude-sonnet-4-20250514", "s", "p", agent_name="ceo", task_id="t1", project_id="p1"
        )

    assert (resp.text, len(calls)) == ("ok", 2)
    kinds = [e["kind"] for e in health.list()]
    assert "silent_run" in kinds and "recovered" in kinds
    assert db.execute("SELECT COUNT(*) AS n FROM ledger WHERE category = 'ai_cost'").fetchone()["n"] == 1


def test_cli_rate_limit_text_is_classified_as_quota_exhaustion():
    seen: list[dict] = []
    client = LLMClient(_Settings(), cost_tracker=None, provider_error_handler=seen.append)
    failed = subprocess.CompletedProcess(["codex"], 1, stdout="", stderr="Error: rate limit exceeded")
    with mock.patch("subprocess.run", return_value=failed):
        with pytest.raises(RuntimeError, match=r"codex CLI exited 1 \(model=gpt-5\): Error: rate limit exceeded"):
            client.call("codex:gpt-5", "s", "p", agent_name="CEO")
    assert [(e["reason"], e["provider"], e["error_type"]) for e in seen] == [
        ("quota_exhausted", "codex_cli", "RuntimeError")
    ]


def test_claude_code_silent_timeout_keeps_kompanys_hint():
    client = LLMClient(_Settings(), cost_tracker=None)

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 9)

    with mock.patch("subprocess.run", timeout):
        with pytest.raises(RuntimeError, match="no output at all.*stale kompany-mcp/claude.*KOMPANY_CLI_TIMEOUT_SECONDS"):
            client.call("claude-code:sonnet", "s", "p")


def test_cli_children_never_inherit_kompany_only_variables(monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", "/secret/data")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    seen = {}

    def run(cmd, **kw):
        seen.update(kw["env"])
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result": "x", "usage": {}}', stderr="")

    client = LLMClient(_Settings(), cost_tracker=CostTracker())
    with mock.patch("subprocess.run", run):
        client.call("claude-code:sonnet", "s", "p")
    assert "KOMPANY_DATA_DIR" not in seen and "OPENAI_API_KEY" not in seen
