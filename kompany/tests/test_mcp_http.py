"""Streamable HTTP MCP transport (kompany.interfaces.mcp_http): bearer gate, initialize, tools/list, a read call."""

from __future__ import annotations

import json
import re

import pytest
from starlette.testclient import TestClient

from kompany.interfaces import mcp_proxy
from kompany.interfaces.mcp_http import BearerGate, build_app
from kompany.interfaces.mcp_server import TOOLS, server

TOKEN = "t" * 40
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def rpc(client, method, params=None, headers=HEADERS):
    return client.post("/mcp", headers=headers, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}))


def body(resp):
    m = re.search(r"^data: (.*)$", resp.text, re.M)  # tolerate an SSE-framed reply
    return json.loads(m.group(1) if m else resp.text)


@pytest.fixture
def client(monkeypatch):
    # Never reach a real engine from a test: a fake engine answers forwarded calls.
    monkeypatch.setattr(mcp_proxy, "discover_sidecar", lambda *a, **k: {"port": 1})
    monkeypatch.setattr(mcp_proxy, "proxy_tool_call", lambda port, name, arguments, **k: {"tool": name, "terms": []})
    with TestClient(build_app(TOKEN), base_url="http://127.0.0.1:18736") as c:
        yield c


@pytest.mark.parametrize("auth", [None, "Bearer nope", "Basic " + TOKEN])
def test_missing_or_wrong_token_is_401_with_challenge(client, auth):
    headers = {k: v for k, v in HEADERS.items() if k != "Authorization"}
    if auth:
        headers["Authorization"] = auth
    r = rpc(client, "initialize", headers=headers)
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Bearer"
    assert TOKEN not in r.text


def test_initialize(client):
    r = rpc(client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert r.status_code == 200
    assert body(r)["result"]["serverInfo"]["name"] == "kompany"


def test_tools_list_is_the_read_only_part_of_the_stdio_server(client):
    from kompany.interfaces.mcp_http import READ_ONLY_TOOLS

    names = [t["name"] for t in body(rpc(client, "tools/list"))["result"]["tools"]]
    assert names == [t.name for t in TOOLS if t.name in READ_ONLY_TOOLS]  # stdio order, read tools only
    assert "kompany_status" in names and "kompany_approve" not in names


def test_read_tool_call(client):
    r = rpc(client, "tools/call", {"name": "kompany_glossary_list", "arguments": {}})
    result = body(r)["result"]
    assert not result.get("isError")
    json.loads(result["content"][0]["text"])  # tool output is JSON text, as over stdio


def test_failed_attempts_are_rate_limited():
    client = TestClient(BearerGate(lambda *a: None, TOKEN))
    codes = [client.post("/mcp", headers={"Authorization": "Bearer bad"}).status_code for _ in range(25)]
    assert codes[0] == 401
    assert codes[-1] == 429


def test_short_token_refused():
    with pytest.raises(ValueError):
        BearerGate(lambda *a: None, "short")


def test_stdio_entrypoint_still_registered():
    import kompany.interfaces.mcp_server as stdio

    assert stdio.server is server and callable(stdio.main)
