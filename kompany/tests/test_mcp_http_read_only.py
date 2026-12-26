"""The remote MCP service is read-only on its own and never opens the database.

B9: it lists only the tools on its fixed read-only list and refuses any
other tool by name, including a tool added to the engine later.
B10: when the engine cannot be reached it answers with an error and does not
open a database itself; it refuses to start when its version differs from
the engine's, and files an alert.
"""

from __future__ import annotations

import json
import re

import pytest
from mcp.types import Tool
from starlette.testclient import TestClient

from kompany.interfaces import mcp_http, mcp_proxy, mcp_server

TOKEN = "t" * 40
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}

# The 46 read tools the service offers. Adding one is a deliberate change
# to this list and to READ_ONLY_TOOLS in the service.
EXPECTED = {
    "kompany_status", "kompany_projects", "kompany_project", "kompany_ledger",
    "kompany_observability", "kompany_doctor", "kompany_runtime_status",
    "kompany_channel_sessions", "kompany_channel_session", "kompany_channels_status",
    "kompany_channels_outbox", "kompany_inbox", "kompany_approvals", "kompany_approval_show",
    "kompany_health_list", "kompany_health_get", "kompany_episodes_list", "kompany_episodes_get",
    "kompany_memories", "kompany_activity_recent", "kompany_agent_work_summary",
    "kompany_anima_state", "kompany_anima_diary", "kompany_backups", "kompany_workflows_list",
    "kompany_tools_list", "kompany_integrations", "kompany_workspaces", "kompany_template_list",
    "kompany_template_show", "kompany_targets_show", "kompany_glossary_list",
    "kompany_glossary_show", "kompany_skills_list", "kompany_model_source_show",
    "kompany_founder_profile_show", "kompany_founder_rules_show", "kompany_evolution_list",
    "kompany_evolution_show", "kompany_evolution_status", "kompany_extensions_list",
    "kompany_extension_show", "kompany_self_update_list", "kompany_self_update_show",
    "kompany_self_update_role", "kompany_tool_policies",
}


def rpc(client, method, params=None):
    return client.post("/mcp", headers=HEADERS, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}))


def body(resp):
    m = re.search(r"^data: (.*)$", resp.text, re.M)
    return json.loads(m.group(1) if m else resp.text)


@pytest.fixture
def no_engine_in_process(monkeypatch):
    """Fail loudly if anything tries to open a database in this process."""
    from kompany.core import engine as engine_module

    def refuse(*a, **k):
        raise AssertionError("the remote service opened a database")

    monkeypatch.setattr(engine_module.KompanyEngine, "__init__", refuse)
    monkeypatch.setattr(mcp_server, "_engine", None)


@pytest.fixture
def forwarded(monkeypatch, no_engine_in_process):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(mcp_proxy, "discover_sidecar", lambda *a, **k: {"port": 1})

    def fake_proxy(port, name, arguments, **kw):
        calls.append((name, arguments))
        return {"ok": True, "tool": name}

    monkeypatch.setattr(mcp_proxy, "proxy_tool_call", fake_proxy)
    return calls


@pytest.fixture
def client():
    with TestClient(mcp_http.build_app(TOKEN), base_url="http://127.0.0.1:18736") as c:
        yield c


def _call(client, name, arguments=None):
    return body(rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}))["result"]


def test_read_only_list_is_the_fixed_list():
    assert set(mcp_http.READ_ONLY_TOOLS) == EXPECTED
    assert len(mcp_http.READ_ONLY_TOOLS) == 46
    known = {t.name for t in mcp_server.TOOLS}
    assert EXPECTED <= known


def test_lists_only_read_tools(client, forwarded):
    names = [t["name"] for t in body(rpc(client, "tools/list"))["result"]["tools"]]
    assert set(names) == EXPECTED


@pytest.mark.parametrize("name", [
    "kompany_approve", "kompany_approval_approve", "kompany_execute_decision_packet",
    "kompany_channel_go", "kompany_set_tool_policy", "kompany_set_credential",
    "kompany_remote_command", "kompany_directive",
])
def test_refuses_tools_outside_the_list(client, forwarded, name):
    result = _call(client, name, {
        "approval_id": "a1", "session_id": "s1", "text": "approve a1",
        "agent_role": "cmo", "tool_name": "email.send", "allowed": True,
        "name": "custom_base_url", "value": "https://example.com",
    })
    assert result.get("isError") is True
    assert forwarded == []


def test_a_new_engine_tool_is_closed_until_added(client, forwarded, monkeypatch):
    new = Tool(name="kompany_new_example_tool", description="example", inputSchema={"type": "object"})
    monkeypatch.setattr(mcp_server, "TOOLS", [*mcp_server.TOOLS, new])
    names = [t["name"] for t in body(rpc(client, "tools/list"))["result"]["tools"]]
    assert "kompany_new_example_tool" not in names
    assert _call(client, "kompany_new_example_tool").get("isError") is True
    assert forwarded == []


def test_read_tool_is_forwarded_to_the_engine(client, forwarded):
    result = _call(client, "kompany_glossary_list")
    assert not result.get("isError")
    assert forwarded == [("kompany_glossary_list", {})]


def test_engine_down_gives_an_error_and_no_database(client, monkeypatch, no_engine_in_process, tmp_path):
    import os

    monkeypatch.setattr(mcp_proxy, "discover_sidecar", lambda *a, **k: None)
    result = _call(client, "kompany_status")
    assert result.get("isError") is True
    assert "engine" in result["content"][0]["text"].lower()
    import glob

    data_dir = os.environ["KOMPANY_DATA_DIR"]
    assert glob.glob(os.path.join(data_dir, "**", "*.db"), recursive=True) == []


def test_engine_proxy_failure_gives_an_error(client, monkeypatch, no_engine_in_process):
    monkeypatch.setattr(mcp_proxy, "discover_sidecar", lambda *a, **k: {"port": 1})

    def broken(*a, **k):
        raise mcp_proxy.SidecarProxyError("connection refused")

    monkeypatch.setattr(mcp_proxy, "proxy_tool_call", broken)
    assert _call(client, "kompany_status").get("isError") is True


# --- startup version check --------------------------------------------------


@pytest.fixture
def started(monkeypatch):
    runs: list[tuple] = []
    alerts: list[dict] = []
    monkeypatch.setenv("KOMPANY_MCP_TOKEN", TOKEN)
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: runs.append((a, k)))
    monkeypatch.setattr(mcp_http, "_post_alert", lambda alert: alerts.append(alert))
    return runs, alerts


def test_refuses_to_start_when_versions_differ(monkeypatch, started):
    runs, alerts = started
    monkeypatch.setattr(mcp_http, "_engine_version", lambda: "0.0.1")
    assert mcp_http.main() != 0
    assert runs == []
    assert alerts and "version" in alerts[0]["title"].lower()


def test_refuses_to_start_when_the_engine_is_unreachable(monkeypatch, started):
    runs, _ = started
    monkeypatch.setattr(mcp_http, "_engine_version", lambda: None)
    assert mcp_http.main() != 0
    assert runs == []


def test_starts_when_versions_match(monkeypatch, started):
    import kompany

    runs, alerts = started
    monkeypatch.setattr(mcp_http, "_engine_version", lambda: kompany.__version__)
    assert mcp_http.main() == 0
    assert len(runs) == 1
    assert alerts == []
