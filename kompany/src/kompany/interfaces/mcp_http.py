"""Kompany MCP server over Streamable HTTP (for the MCP hub / ChatGPT).

The same tools and handlers as the stdio server in ``mcp_server`` (``kompany-mcp`` is unchanged); this module only
adds the HTTP transport and a bearer-token gate in front of it.

    KOMPANY_MCP_TOKEN=<32+ chars> kompany-mcp-http

Environment (values are never printed):
  KOMPANY_MCP_SECRETARY_TOKEN    optional separate credential; enables /mcp/secretary.
  KOMPANY_MCP_SECRETARY_DB_PATH  absolute path of the live database; required with the secretary token.
  KOMPANY_MCP_SECRETARY_ALLOWED_HOSTS  optional separate Host allowlist for the secretary endpoint.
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
from pathlib import Path

MIN_TOKEN_LENGTH = 32
FAILED_PER_MINUTE = 20  # per client address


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


def build_app(
    token: str,
    allowed_hosts: list[str] | None = None,
    host: str = "127.0.0.1",
    *,
    secretary_token: str | None = None,
    secretary_db_path: Path | None = None,
    secretary_allowed_hosts: list[str] | None = None,
):
    """The Streamable HTTP ASGI app (endpoint ``/mcp``) behind the bearer gate."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.routing import Route

    from kompany.interfaces.mcp_server import server

    security = None
    if allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=[]
        )
    elif host not in ("127.0.0.1", "localhost", "::1"):
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    def manager_for(registry, settings):
        return StreamableHTTPSessionManager(
            app=registry, json_response=True, stateless=True, security_settings=settings
        )

    class Handle:  # an ASGI instance, not a Request handler
        def __init__(self, manager):
            self.manager = manager

        async def __call__(self, scope, receive, send):
            await self.manager.handle_request(scope, receive, send)

    admin = manager_for(server, security)
    methods = ["GET", "POST", "DELETE"]
    admin_handler = Handle(admin)
    if (secretary_token is None) != (secretary_db_path is None):
        raise ValueError("Secretary token and database path must be configured together")
    secretary = None
    secretary_handler = None
    if secretary_token is not None and secretary_db_path is not None:
        if len(secretary_token) < MIN_TOKEN_LENGTH or secretary_token != secretary_token.strip():
            raise ValueError("Secretary token must have at least 32 characters and no surrounding whitespace")
        if hmac.compare_digest(token.encode(), secretary_token.encode()):
            raise ValueError("Secretary and admin credentials must be distinct")
        from kompany.interfaces.mcp_secretary import build_secretary_server

        # Give the secretary endpoint its own registry and enforce Host
        # checks even when the legacy admin endpoint does not.
        observer_hosts = secretary_allowed_hosts or allowed_hosts
        if not observer_hosts and host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Set KOMPANY_MCP_SECRETARY_ALLOWED_HOSTS for non-loopback secretary access")
        observer_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=observer_hosts, allowed_origins=[]
        ) if observer_hosts else None
        secretary = manager_for(build_secretary_server(secretary_db_path), observer_security)
        secretary_handler = BearerGate(Handle(secretary), secretary_token)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(admin.run())
            if secretary is not None:
                await stack.enter_async_context(secretary.run())
            yield

    if secretary_handler is None:
        # Keep the original app-wide bearer gate for existing installations.
        return BearerGate(
            Starlette(routes=[Route("/mcp", endpoint=admin_handler, methods=methods)], lifespan=lifespan),
            token,
        )
    return Starlette(
        routes=[
            Route("/mcp", endpoint=BearerGate(admin_handler, token), methods=methods),
            Route("/mcp/secretary", endpoint=secretary_handler, methods=methods),
        ],
        lifespan=lifespan,
    )


def main() -> int:
    token = os.environ.get("KOMPANY_MCP_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        print(f"KOMPANY_MCP_TOKEN is missing or shorter than {MIN_TOKEN_LENGTH} characters; not starting.", file=sys.stderr)
        return 2
    host = os.environ.get("KOMPANY_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("KOMPANY_MCP_PORT", "18736"))
    allowed = [h.strip() for h in os.environ.get("KOMPANY_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

    import uvicorn

    secretary_token = os.environ.get("KOMPANY_MCP_SECRETARY_TOKEN")
    secretary_path = os.environ.get("KOMPANY_MCP_SECRETARY_DB_PATH")
    secretary_hosts = [
        h.strip() for h in os.environ.get("KOMPANY_MCP_SECRETARY_ALLOWED_HOSTS", "").split(",") if h.strip()
    ]
    try:
        app = build_app(
            token, allowed or None, host,
            secretary_token=secretary_token,
            secretary_db_path=Path(secretary_path) if secretary_path is not None else None,
            secretary_allowed_hosts=secretary_hosts or None,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
