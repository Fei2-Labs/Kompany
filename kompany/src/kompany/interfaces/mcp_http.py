"""Kompany MCP server over Streamable HTTP (for the MCP hub / ChatGPT).

The same tools and handlers as the stdio server in ``mcp_server`` (``kompany-mcp`` is unchanged); this module only
adds the HTTP transport and a bearer-token gate in front of it.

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

    from kompany.interfaces.mcp_server import server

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

    import uvicorn

    uvicorn.run(build_app(token, allowed or None, host), host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
