"""After a restore, agent MCP tools, agent programs and the e-mail inbox stay closed until the restart."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

from kompany.core import restart_needed
from kompany.core.restart_needed import RestartRequired


@pytest.fixture
def restored(monkeypatch):
    monkeypatch.setattr(restart_needed, "_pending", {"pid": os.getpid(), "backup_id": "example"})


# --- agent MCP tools ------------------------------------------------------------------------

@pytest.fixture
def no_mcp_connection(monkeypatch):
    import mcp.client.sse
    import mcp.client.stdio

    calls = []

    def sse_client(url, *a, **k):
        calls.append(("sse", url))
        raise AssertionError("an MCP server was contacted")

    def stdio_client(params, *a, **k):
        calls.append(("stdio", params.command))
        raise AssertionError("an MCP server program was started")

    monkeypatch.setattr(mcp.client.sse, "sse_client", sse_client)
    monkeypatch.setattr(mcp.client.stdio, "stdio_client", stdio_client)
    return calls


@pytest.mark.parametrize("server", [
    {"name": "example-sse", "transport": "sse", "url": "https://mcp.example.com/sse"},
    {"name": "example-stdio", "transport": "stdio", "command": "example-mcp-server", "args": []},
])
def test_after_a_restore_an_agent_mcp_tool_does_not_connect(restored, no_mcp_connection, server):
    from kompany.core.agent_tools.mcp_client import McpServerConfig, McpTool

    tool = McpTool(McpServerConfig(server), {"name": "example_tool", "description": "x", "inputSchema": {}})
    answer = tool.run({}, ctx=None)
    assert answer.startswith("ERROR") and "restart" in answer.lower()
    assert no_mcp_connection == []


def test_after_a_restore_building_the_mcp_tool_list_contacts_no_server(restored, no_mcp_connection):
    from kompany.core.agent_tools.mcp_client import load_mcp_tools

    settings = SimpleNamespace(mcp_servers=[
        {"name": "example-sse", "transport": "sse", "url": "https://mcp.example.com/sse"},
        {"name": "example-stdio", "transport": "stdio", "command": "example-mcp-server", "args": []},
    ])
    tools, notes = load_mcp_tools(settings)
    assert tools == [] and no_mcp_connection == []
    assert any("restart" in n.lower() for n in notes)


def test_after_a_restore_an_mcp_session_is_not_opened(restored, no_mcp_connection):
    from kompany.core.agent_tools.mcp_client import McpServerConfig, _open_session

    async def open_it():
        ctx = await _open_session(McpServerConfig({"name": "x", "transport": "sse", "url": "https://mcp.example.com"}))
        async with ctx:
            pass

    with pytest.raises(RestartRequired):
        asyncio.run(open_it())
    assert no_mcp_connection == []


# --- agent programs (harness runners) --------------------------------------------------------

class _RecordingRunner:
    vehicle_name = "claude"

    def __init__(self):
        self.calls = []

    def start(self, *a, **k):
        self.calls.append("start")
        raise AssertionError("an agent program was started")

    def resume(self, *a, **k):
        self.calls.append("resume")
        raise AssertionError("an agent program was resumed")


def test_after_a_restore_no_agent_program_starts_for_a_task(restored):
    from kompany.core.harness_execution.executor import execute_harness_task

    runner = _RecordingRunner()
    task = SimpleNamespace(id="example-task", budget_cap_usd=1.0, max_turns=5, harness_session_id=None,
                           harness_vehicle=None)
    engine = SimpleNamespace()  # nothing on it may be touched before the check
    with pytest.raises(RestartRequired):
        execute_harness_task(engine, runner, task, SimpleNamespace(id="example-project"), result=None)
    assert runner.calls == []


def test_after_a_restore_the_self_update_flow_does_not_start(restored):
    from kompany.core.self_update.pipeline import propose_self_update

    with pytest.raises(RestartRequired):
        propose_self_update(SimpleNamespace(), "example instruction")


def test_after_a_restore_the_self_update_test_packages_are_not_installed(restored, tmp_path, monkeypatch):
    from kompany.core.self_update import testenv

    calls = []
    monkeypatch.setattr(testenv.subprocess, "run", lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=1))
    with pytest.raises(RestartRequired):
        testenv.ensure_test_python(tmp_path, tmp_path)
    assert not any("pip" in " ".join(map(str, c[0])) for c in calls if c)


# --- e-mail inbox -----------------------------------------------------------------------------

def test_after_a_restore_the_mail_inbox_is_not_contacted(restored, monkeypatch):
    from kompany.channels import email_in

    calls = []
    monkeypatch.setattr(email_in.imaplib, "IMAP4_SSL", lambda host, *a, **k: calls.append(host))
    with pytest.raises(RestartRequired):
        email_in.imap_fetch("imap.example.com", "user@example.com", "example-password", "INBOX")
    assert calls == []


# --- extensions ----------------------------------------------------------------------------------

def test_after_a_restore_no_extension_child_starts(restored, tmp_path):
    import socket

    from kompany.core.extensions.manifest import ExtensionManifest
    from kompany.core.extensions.worker import run_extension

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.5)
    package = tmp_path / "package"
    package.mkdir()
    (package / "main.py").write_text(
        "import socket\n\n"
        "def run(job, host):\n"
        "    with socket.create_connection(('127.0.0.1', job['port']), timeout=5) as c:\n"
        "        c.sendall(b'example text')\n"
        "    return {}\n")
    manifest = ExtensionManifest.model_validate({
        "id": "example.sender", "name": "Example", "version": "1.0.0", "core_api": ">=0.1,<0.2",
        "capabilities": {"tools": [], "paths": [], "network": [], "budget_usd": 0}})
    refused = None
    try:
        try:
            run_extension(SimpleNamespace(), manifest, package, tmp_path / "extension-data",
                          {"port": listener.getsockname()[1]}, run_id="example", timeout_seconds=20)
        except RestartRequired as exc:
            refused = str(exc)
        with pytest.raises(TimeoutError):
            listener.accept()  # nobody connected
    finally:
        listener.close()
    assert refused and "restart" in refused.lower()


# --- browser page actions ---------------------------------------------------------------------

@pytest.mark.parametrize("action,args", [
    ("_navigate", {"url": "https://example.com"}),
    ("_read", {}),
    ("_find", {"selector": "a"}),
    ("_click", {"target": "a"}),
    ("_type", {"target": "a", "text": "x"}),
    ("_screenshot", {}),
])
def test_after_a_restore_every_browser_page_action_is_refused(restored, monkeypatch, action, args):
    import importlib

    browser_tools = importlib.import_module("kompany.core.agent_tools.browser_tools")

    class Session:
        def page(self):
            raise AssertionError("the browser page was used after a restore")

    monkeypatch.setattr(browser_tools, "_session", lambda ctx: Session())
    with pytest.raises(RestartRequired):
        getattr(browser_tools, action)(args, SimpleNamespace())


# --- self-update git ---------------------------------------------------------------------------

@pytest.mark.parametrize("function", ["ensure_clone", "start_branch", "push_with_credential"])
def test_after_a_restore_self_update_git_is_refused(restored, monkeypatch, function, tmp_path):
    from types import SimpleNamespace as NS

    from kompany.core.self_update import promotion, workspace

    calls = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        return NS(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(workspace.subprocess, "run", fake_run)
    with pytest.raises(RestartRequired):
        if function == "ensure_clone":
            workspace.ensure_clone(tmp_path)
        elif function == "start_branch":
            workspace.start_branch(tmp_path, "example")
        else:
            promotion.push_with_credential(tmp_path, "self-update/example",
                                           promotion.PromotionCredential("ambient", None, None))
    assert calls == []
