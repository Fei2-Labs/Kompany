"""Kompany MCP server over Streamable HTTP (read-only remote access).

It offers only the read tools in :data:`READ_ONLY_TOOLS`, a fixed list in this file: a tool added to the engine stays
closed here until someone adds it to the list on purpose. Every call is forwarded to the running engine; when the
engine cannot be reached the call fails, and this service never opens the database itself. It refuses to start when
its version differs from the engine's, and files an alert. ``kompany-mcp`` (stdio) is unchanged.

    KOMPANY_MCP_TOKEN=<32+ chars> kompany-mcp-http

Environment (values are never printed):
  KOMPANY_MCP_TOKEN          required, at least 32 characters. The hub sends it as ``Authorization: Bearer``.
  KOMPANY_MCP_HOST           bind address, default 127.0.0.1 (use a private address, e.g. Tailscale, for the hub).
  KOMPANY_MCP_PORT           default 18736.
  KOMPANY_MCP_ALLOWED_HOSTS  optional comma list of Host header values (e.g. "100.64.0.5:*"). Unset on a
                             non-loopback bind turns the SDK's Host check off; the token still gates every call.

Run one process: tool calls run one at a time, like the stdio server.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import sys
import time
from collections import defaultdict, deque

MIN_TOKEN_LENGTH = 32
FAILED_PER_MINUTE = 20  # per client address

# The only tools this service offers. All of them read; none approves, spends,
# changes settings or starts work. Add a tool here only on purpose.
READ_ONLY_TOOLS: tuple[str, ...] = (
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
)

# Tools that save something as a side effect when called locally; the
# remote service always calls them with persist=False, so nothing is written.
PERSIST_OFF_TOOLS = frozenset({"kompany_doctor", "kompany_observability", "kompany_anima_state"})


def forward_arguments(name: str, arguments: dict | None) -> dict:
    """The arguments the remote service forwards for ``name``."""
    args = dict(arguments or {})
    if name in PERSIST_OFF_TOOLS:
        args["persist"] = False
    return args


ENGINE_UNREACHABLE = "the Kompany engine is not reachable; this service does not open the database itself"


def build_server():
    """An MCP server that lists and forwards only :data:`READ_ONLY_TOOLS`."""
    from mcp.server import Server
    from mcp.types import TextContent

    from kompany.interfaces import mcp_proxy, mcp_server

    srv = Server("kompany")
    allowed = frozenset(READ_ONLY_TOOLS)

    @srv.list_tools()
    async def list_tools():
        return [t for t in mcp_server.TOOLS if t.name in allowed]

    @srv.call_tool()
    async def call_tool(name: str, arguments: dict):
        if name not in allowed:
            raise ValueError(f"{name} is not available on this read-only service")
        engine = mcp_proxy.discover_sidecar()
        if engine is None:
            raise RuntimeError(ENGINE_UNREACHABLE)
        try:
            result = mcp_proxy.proxy_tool_call(
                engine.get("port", 0), name, forward_arguments(name, arguments), base_url=engine.get("url"),
            )
        except mcp_proxy.SidecarProxyError as exc:
            raise RuntimeError(f"engine call failed: {exc}") from exc
        return [TextContent(type="text", text=json.dumps(result, indent=2, default=str))]

    return srv


def _engine_get(path: str, payload: dict | None = None) -> dict | None:
    """GET (or POST ``payload``) one engine endpoint with the engine token; None on any failure."""
    import urllib.request

    from kompany.interfaces import mcp_proxy

    engine = mcp_proxy.discover_sidecar()
    if engine is None:
        return None
    base = engine.get("url") or f"http://127.0.0.1:{engine.get('port', 0)}"
    headers = {"Accept": "application/json"}
    token = mcp_proxy._proxy_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        from kompany.core.text import clean_value

        data = json.dumps(
            clean_value(payload, where="mcp_http.request")
        ).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — any failure means "not reachable"
        return None
    return body if isinstance(body, dict) else None


def _engine_version() -> str | None:
    body = _engine_get("/version")
    version = (body or {}).get("version")
    return str(version) if version else None


def _post_alert(alert: dict) -> None:
    """File a system alert in the engine (best effort)."""
    _engine_get("/alerts", alert)


class BearerGate:
    """ASGI middleware: constant-time token check before any MCP parsing; failed attempts are rate-limited."""

    def __init__(self, app, token: str):
        if len(token or "") < MIN_TOKEN_LENGTH:
            raise ValueError(f"KOMPANY_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")
        self.app = app
        self._token = token.encode()
        self._failures: dict[str, deque] = defaultdict(deque)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        client = (scope.get("client") or ("?",))[0]
        scheme, _, supplied = headers.get(b"authorization", b"").partition(b" ")
        if scheme.lower() == b"bearer" and hmac.compare_digest(supplied.strip(), self._token):
            return await self.app(scope, receive, send)

        now = time.monotonic()
        window = self._failures[client]
        while window and now - window[0] > 60:
            window.popleft()
        window.append(now)
        limited = len(window) > FAILED_PER_MINUTE
        body = json.dumps({"error": "rate_limited" if limited else "unauthorized"}).encode()
        response_headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        if not limited:
            response_headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": 429 if limited else 401, "headers": response_headers})
        await send({"type": "http.response.body", "body": body})


def build_app(token: str, allowed_hosts: list[str] | None = None, host: str = "127.0.0.1"):
    """The Streamable HTTP ASGI app (endpoint ``/mcp``) behind the bearer gate."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.routing import Route

    server = build_server()

    security = None
    if allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=[]
        )
    elif host not in ("127.0.0.1", "localhost", "::1"):
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    # Stateless + JSON replies: one request, one answer, nothing held between calls (what the hub expects).
    manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True, security_settings=security)

    class Handle:  # a class instance, so Starlette routes it as a raw ASGI app (a function would get a Request)
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    return BearerGate(Starlette(routes=[Route("/mcp", endpoint=Handle(), methods=["GET", "POST", "DELETE"])], lifespan=lifespan), token)


def main() -> int:
    token = os.environ.get("KOMPANY_MCP_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        print(f"KOMPANY_MCP_TOKEN is missing or shorter than {MIN_TOKEN_LENGTH} characters; not starting.", file=sys.stderr)
        return 2
    host = os.environ.get("KOMPANY_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("KOMPANY_MCP_PORT", "18736"))
    allowed = [h.strip() for h in os.environ.get("KOMPANY_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

    from kompany import __version__ as own_version

    engine_version = _engine_version()
    if engine_version is None:
        print(f"{ENGINE_UNREACHABLE}; not starting.", file=sys.stderr)
        return 3
    if engine_version != own_version:
        message = (
            f"kompany-mcp-http {own_version} does not match the engine {engine_version}; "
            "upgrade it together with the engine."
        )
        _post_alert({
            "source": "kompany-mcp-http:version",
            "severity": "high",
            "title": "Remote MCP service version differs from the engine",
            "message": message,
        })
        print(message + " Not starting.", file=sys.stderr)
        return 4

    # The service never opens the database, but it serves the engine's data
    # folder: it holds that folder for as long as it runs, so a restore is
    # refused meanwhile and names this program.
    from kompany.config.workspaces import resolve_data_dir
    from kompany.core.data_folder import data_folder

    data_folder(resolve_data_dir()).hold()

    import uvicorn

    uvicorn.run(build_app(token, allowed or None, host), host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
