"""Role-scoped external MCP tools (issue #154).

Offline only: no real MCP server, no subprocess, no network. Covers config
loading, the Kiro-Crew role mapping, role filtering, transport rendering,
harness-registry wiring, prompt/CLI injection, and gated approval execution.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from kompany.config.mcp_config import (
    default_role_mcp_servers,
    resolve_role_servers,
)
from kompany.config.model_source import ModelSource
from kompany.config.settings import KompanySettings
from kompany.core.agent_tools import mcp_client as mcp_module
from kompany.core.agent_tools.base import SideEffect, ToolContext
from kompany.core.agent_tools.registry import ToolRegistry
from kompany.core.agent_tools.mcp_client import (
    McpServerConfig,
    McpTool,
    claude_servers_for_role,
    load_mcp_tools,
)
from kompany.core.harness_execution.permission_gate import routing_args_for_task


def _servers() -> list[dict]:
    return [
        {"name": "context7", "transport": "stdio", "command": "npx",
         "args": ["-y", "@upstash/context7-mcp"], "read_only": True},
        {"name": "vercel", "transport": "http", "url": "https://mcp.vercel.test"},
        {"name": "gmail", "transport": "stdio", "command": "mail-mcp-gmail"},
        {"name": "aihot", "transport": "http", "url": "https://aihot.test/api/mcp",
         "read_only": True},
    ]


def _async_loader(calls: list[str]):
    async def _load(cfg):
        calls.append(cfg.name)
        return [{
            "name": f"{cfg.name}_tool",
            "description": "stub",
            "input_schema": {"type": "object", "properties": {}},
        }]
    return _load


# ---------------------------------------------------------------------------
# Config + role mapping
# ---------------------------------------------------------------------------


def test_default_role_mapping_matches_kiro_crew_split():
    mapping = default_role_mcp_servers()
    assert mapping == {
        "cto": ["context7", "vercel"],
        "cmo": ["context7", "gmail", "aihot"],
        "cro": ["context7", "gmail"],
        "cfo": ["gmail"],
        "cos": ["gmail"],
    }


def test_settings_load_mcp_servers_and_role_map(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "company:\n  name: TestCo\n"
        "mcp_servers:\n"
        "  - name: context7\n"
        "    transport: stdio\n"
        "    command: npx\n"
        "    args: ['-y', '@upstash/context7-mcp']\n"
        "  - just-a-string\n"
        "role_mcp_servers:\n"
        "  CTO: [context7]\n"
        "  cfo: gmail\n",
        encoding="utf-8",
    )
    settings = KompanySettings.load(str(config))
    assert [s["name"] for s in settings.mcp_servers] == ["context7"]
    assert settings.role_mcp_servers == {
        "cto": ["context7"],
        "cfo": ["gmail"],
    }


def test_settings_default_role_map_is_used_when_yaml_omits_it(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("company:\n  name: TestCo\n", encoding="utf-8")
    settings = KompanySettings.load(str(config))
    assert settings.role_mcp_servers == default_role_mcp_servers()


def test_resolve_role_servers_filters_and_notes_unknown_names():
    settings = SimpleNamespace(
        mcp_servers=_servers(),
        role_mcp_servers={
            "cto": ["context7", "missing"],
            "cmo": ["aihot", "gmail"],
            "*": ["context7"],
        },
    )
    cto, notes = resolve_role_servers(settings, "CTO")
    assert [s["name"] for s in cto] == ["context7"]
    assert any("missing" in n for n in notes)
    # Wildcard servers apply to every role; duplicate names stay once.
    cmo, _ = resolve_role_servers(settings, "cmo")
    assert [s["name"] for s in cmo] == ["aihot", "gmail", "context7"]
    # A configured mapping with no entry (and no wildcard) means none.
    unlisted, _ = resolve_role_servers(
        SimpleNamespace(mcp_servers=_servers(), role_mcp_servers={"cto": ["context7"]}),
        "builder",
    )
    assert unlisted == []
    # role=None keeps the original all-servers behavior (CEO chat path).
    all_servers, _ = resolve_role_servers(settings, None)
    assert [s["name"] for s in all_servers] == [
        "context7", "vercel", "gmail", "aihot",
    ]


def test_resolve_role_servers_without_mapping_keeps_all_servers():
    settings = SimpleNamespace(mcp_servers=_servers())
    selected, notes = resolve_role_servers(settings, "cfo")
    assert [s["name"] for s in selected] == [
        "context7", "vercel", "gmail", "aihot",
    ]
    assert notes == []


def test_load_mcp_tools_connects_only_the_roles_servers(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(mcp_module, "mcp_available", lambda: True)
    monkeypatch.setattr(mcp_module, "_list_tools_async", _async_loader(called))
    settings = SimpleNamespace(
        mcp_servers=_servers(),
        role_mcp_servers=default_role_mcp_servers(),
    )
    tools, notes = load_mcp_tools(settings, role="cfo")
    assert notes == []
    assert called == ["gmail"]
    assert [t.name for t in tools] == ["mcp__gmail__gmail_tool"]
    assert tools[0].side_effect is SideEffect.EXTERNAL_ACTION

    called.clear()
    tools, _ = load_mcp_tools(settings, role="cto")
    assert called == ["context7", "vercel"]
    assert [t.name for t in tools] == [
        "mcp__context7__context7_tool",
        "mcp__vercel__vercel_tool",
    ]
    assert tools[0].side_effect is SideEffect.READ  # read_only server


# ---------------------------------------------------------------------------
# Server config / transports
# ---------------------------------------------------------------------------


def test_http_transport_valid_and_claude_config_rendering(monkeypatch):
    monkeypatch.setenv("TEST_MCP_TOKEN", "dummy-value")
    http_cfg = McpServerConfig({
        "name": "vercel", "transport": "streamable-http",
        "url": "https://mcp.vercel.test/${TEST_MCP_TOKEN}",
        "headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"},
    })
    assert http_cfg.transport == "http"
    assert http_cfg.valid()
    assert http_cfg.claude_config() == {
        "type": "http",
        "url": "https://mcp.vercel.test/dummy-value",
        "headers": {"Authorization": "Bearer dummy-value"},
    }
    stdio_cfg = McpServerConfig({
        "name": "gmail", "transport": "stdio", "command": "mail-mcp-gmail",
        "args": ["--user", "${TEST_MCP_USER}"],
        "env": {"MAIL_TOKEN": "${TEST_MCP_TOKEN}"},
    })
    assert stdio_cfg.claude_config() == {
        "command": "mail-mcp-gmail",
        "args": ["--user", "${TEST_MCP_USER}"],
        "env": {"MAIL_TOKEN": "dummy-value"},
    }


def test_open_session_http_uses_streamable_http(monkeypatch):
    import mcp
    import mcp.client.streamable_http as sh

    seen = {}

    @asynccontextmanager
    async def fake_streamable_http(url, *, http_client=None, **kwargs):
        seen["url"] = url
        yield (None, None, lambda: None)

    class FakeSession:
        def __init__(self, read, write):
            self.read = read
            self.write = write
            seen["initialized"] = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def initialize(self):
            seen["initialized"] = True

    monkeypatch.setattr(sh, "streamable_http_client", fake_streamable_http)
    monkeypatch.setattr(mcp, "ClientSession", FakeSession)
    cfg = McpServerConfig({
        "name": "aihot", "transport": "http", "url": "https://aihot.test/mcp",
    })

    async def _open():
        ctx = await mcp_module._open_session(cfg)
        async with ctx as session:
            assert isinstance(session, FakeSession)

    import asyncio
    asyncio.run(_open())
    assert seen == {
        "url": "https://aihot.test/mcp",
        "initialized": True,
    }


def test_claude_servers_for_role_excludes_other_roles():
    settings = SimpleNamespace(
        mcp_servers=_servers(),
        role_mcp_servers=default_role_mcp_servers(),
    )
    cto = claude_servers_for_role(settings, "cto")
    assert set(cto) == {"context7", "vercel"}
    assert cto["context7"]["command"] == "npx"
    assert cto["vercel"] == {"type": "http", "url": "https://mcp.vercel.test"}
    assert set(claude_servers_for_role(settings, "builder")) == set()


# ---------------------------------------------------------------------------
# Harness / runner wiring
# ---------------------------------------------------------------------------


def test_build_harness_registry_exposes_only_role_mcp_tools(monkeypatch):
    from kompany.core.agent_tools.workspace_tools import build_harness_registry
    from kompany.core import tool_actions

    called: list[str] = []
    notes: list[tuple] = []
    monkeypatch.setattr(mcp_module, "mcp_available", lambda: True)
    monkeypatch.setattr(mcp_module, "_list_tools_async", _async_loader(called))
    monkeypatch.setattr(tool_actions, "tool_registry", lambda engine: {})
    engine = SimpleNamespace(
        settings=SimpleNamespace(
            mcp_servers=_servers(),
            role_mcp_servers=default_role_mcp_servers(),
        ),
        audit=SimpleNamespace(record=lambda *a, **k: notes.append((a, k))),
    )
    cto_reg = build_harness_registry(engine, role="cto")
    assert "mcp__context7__context7_tool" in cto_reg.names()
    assert "mcp__vercel__vercel_tool" in cto_reg.names()
    assert "mcp__gmail__gmail_tool" not in cto_reg.names()
    assert called == ["context7", "vercel"]

    called.clear()
    cfo_reg = build_harness_registry(engine, role="cfo")
    assert "mcp__gmail__gmail_tool" in cfo_reg.names()
    assert "mcp__context7__context7_tool" not in cfo_reg.names()
    assert called == ["gmail"]

    called.clear()
    builder_reg = build_harness_registry(engine, role="builder")
    assert not any(n.startswith("mcp__") for n in builder_reg.names())
    assert called == []


def test_build_harness_registry_records_health_note_for_unknown_server(monkeypatch):
    from kompany.core.agent_tools.workspace_tools import build_harness_registry
    from kompany.core import tool_actions

    monkeypatch.setattr(tool_actions, "tool_registry", lambda engine: {})
    notes: list[str] = []
    engine = SimpleNamespace(
        settings=SimpleNamespace(
            mcp_servers=_servers(),
            role_mcp_servers={"cto": ["ghost"]},
        ),
        audit=SimpleNamespace(
            record=lambda event, note, **k: notes.append(note)
            if event == "mcp.health" else None
        ),
    )
    build_harness_registry(engine, role="cto")
    assert any("ghost" in n for n in notes)


def test_select_runner_threads_task_role_to_harness_registry(monkeypatch):
    import importlib

    from kompany.core.harness_execution import select_runner
    from kompany.core.agent_tools.registry import ToolRegistry

    wt = importlib.import_module("kompany.core.agent_tools.workspace_tools")
    seen = {}

    def fake_registry(engine, role=None):
        seen["role"] = role
        return ToolRegistry([])

    monkeypatch.setattr(wt, "build_harness_registry", fake_registry)
    settings = SimpleNamespace(
        model_source=ModelSource(kind="custom_api"),
        harness_execution_enabled=True,
        native_runner_enabled=True,
        model_primary="model-x",
    )
    runner = select_runner(
        settings, llm_client=object(), engine=object(), role="cto"
    )
    assert runner is not None
    assert seen["role"] == "cto"


def test_project_runner_passes_task_assigned_role_to_select_runner(monkeypatch):
    from kompany.core.runner import ProjectRunner, ProjectRunResult
    import kompany.core.runner as runner_module

    captured = {}

    def fake_select(settings, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(vehicle_name="native")

    def fake_execute(engine, runner, task, project, result):
        captured["executed"] = task.id

    monkeypatch.setattr(runner_module, "select_runner", fake_select)
    monkeypatch.setattr(runner_module, "execute_harness_task", fake_execute)
    engine = SimpleNamespace(settings=SimpleNamespace())
    task = SimpleNamespace(
        id="task-1", assigned_agent="cto", delegation_id=None,
    )
    project = SimpleNamespace(id="proj-1")
    ProjectRunner(engine)._execute_claimed_task_inner(
        task, project, ProjectRunResult(project_id="proj-1")
    )
    assert captured["role"] == "cto"
    assert captured["executed"] == "task-1"


def test_claude_routing_injects_role_mcp_servers_with_gate():
    settings = SimpleNamespace(
        harness_permission_routing=True,
        mcp_servers=_servers(),
        role_mcp_servers=default_role_mcp_servers(),
    )
    task = SimpleNamespace(id="t1", assigned_agent="cto")
    project = SimpleNamespace(id="p1")
    args = routing_args_for_task(settings, "claude_code", task, project)
    assert args[args.index("--permission-prompt-tool") + 1] == (
        "mcp__kompany__kompany_permission_gate"
    )
    config = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]
    assert set(config) == {"context7", "vercel", "kompany"}
    assert config["vercel"] == {"type": "http", "url": "https://mcp.vercel.test"}
    assert "gmail" not in config
    assert "--strict-mcp-config" in args


def test_claude_routing_injects_role_mcp_servers_when_gate_off():
    settings = SimpleNamespace(
        harness_permission_routing=False,
        mcp_servers=_servers(),
        role_mcp_servers=default_role_mcp_servers(),
    )
    task = SimpleNamespace(id="t1", assigned_agent="cfo")
    project = SimpleNamespace(id="p1")
    args = routing_args_for_task(settings, "claude_code", task, project)
    assert "--permission-prompt-tool" not in args
    assert "--strict-mcp-config" in args
    config = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]
    assert set(config) == {"gmail"}

    builder = routing_args_for_task(
        settings, "claude_code",
        SimpleNamespace(id="t2", assigned_agent="builder"),
        project,
    )
    assert builder == []


# ---------------------------------------------------------------------------
# Gated MCP tool: propose -> approve -> real execution
# ---------------------------------------------------------------------------


@pytest.fixture
def real_engine(monkeypatch):
    monkeypatch.setattr(
        "kompany.plugins.loader.discover", lambda: {"integration": []}
    )
    from kompany.core.engine import KompanyEngine

    engine = KompanyEngine()
    engine.settings.mcp_servers = _servers()
    engine.settings.role_mcp_servers = default_role_mcp_servers()
    return engine


def test_gated_mcp_tool_propose_approve_executes(real_engine, monkeypatch):
    from kompany.core.approval_identity import Actor

    calls: list[tuple] = []

    async def fake_call(cfg, tool_name, args):
        calls.append((cfg.name, tool_name, args))
        return "deployed ok"

    monkeypatch.setattr(mcp_module, "_call_tool_async", fake_call)
    cfg = McpServerConfig({
        "name": "vercel", "transport": "http", "url": "https://mcp.vercel.test",
    })
    tool = McpTool(cfg, {
        "name": "deploy", "description": "Deploy a project",
        "input_schema": {"type": "object", "properties": {}},
    })
    reg = ToolRegistry([tool])
    ctx = ToolContext(
        settings=real_engine.settings,
        engine=real_engine,
        extra={"pending_approval_ids": []},
    )
    obs = reg.dispatch("mcp__vercel__deploy", {"project": "site"}, ctx)
    assert obs.startswith("GATED: ")
    assert ctx.extra["pending_approval_ids"]
    assert calls == []  # proposed, not executed yet

    card = real_engine.approvals.get(ctx.extra["pending_approval_ids"][0])
    assert card.payload["tool_name"] == "mcp__vercel__deploy"
    assert card.payload["side_effect"] == "external_action"

    res = real_engine.approve_request(card.id, actor=Actor("dashboard"))
    assert res["tool_result"]["ok"] is True
    assert res["tool_result"]["result"] == "deployed ok"
    assert calls == [("vercel", "deploy", {"project": "site"})]
    types = [e["event_type"] for e in real_engine.audit.recent(50)]
    assert "tool_action.executed" in types
