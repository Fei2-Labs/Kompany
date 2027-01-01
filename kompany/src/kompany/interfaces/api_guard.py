"""API access guard — origin (CSRF) check, token gate, public-bind refusal.

Security posture before this module: only ``/dashboard/*`` checked the
``web_dashboard_token``; every other route (credentials, directives, tool
proposals, remote commands, SSE) was open to whoever could reach the socket.
On loopback that still meant any website the founder visits could POST
cross-site (a ``text/plain`` body needs no CORS preflight), and a
``--host 0.0.0.0`` deployment was fully open.

Three layers, all in one ASGI middleware:

1. **Origin guard (always on).** A request carrying a browser ``Origin``
   header must come from the server's own origin, a configured
   ``KOMPANY_CORS_ORIGINS`` entry, or the Tauri WebView origin. Anything
   else is refused with 403 — this is what stops cross-site requests from
   a malicious page against the loopback API.
2. **Token gate (on when ``web_dashboard_token`` is configured).** Every
   route except the exempt list must present the token as
   ``Authorization: Bearer``, ``?token=``, or the ``kompany_dashboard_session``
   cookie issued by ``/dashboard/login``. Browsers asking for HTML are
   redirected to the login page; API clients get 401. Only the exact paths
   in ``TOKEN_EXEMPT_PATHS`` stay reachable: ``/health``, the login flow and
   routes that check a credential themselves.
3. **Public-bind refusal.** :func:`assert_bind_allowed` refuses to bind a
   non-loopback address without a configured token unless the operator
   sets ``KOMPANY_ALLOW_OPEN_BIND=1`` explicitly.

Optional: ``KOMPANY_ALLOWED_HOSTS`` (comma list) enables a Host-header
allowlist against DNS rebinding for exposed deployments.
"""

from __future__ import annotations

import os
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "0:0:0:0:0:0:0:1"})
# Host names a request may use when no dashboard token is configured.
LOCAL_HOST_NAMES: frozenset[str] = frozenset({"127.0.0.1", "localhost", "[::1]"})

# Routes that carry their own authentication or must stay reachable so the
# founder can log in / the supervisor can probe liveness. Exact paths only: a
# prefix would also open every route added below it later.
TOKEN_EXEMPT_PATHS: frozenset[str] = frozenset({
    "/health",
    "/dashboard",  # the handler runs _dashboard_auth_error itself
    "/dashboard/action",  # same
    "/dashboard/login",  # checks the submitted token
    "/dashboard/session",  # checks the token in the URL
    "/dashboard/logout",  # only clears the caller's own cookie
    "/remote/command",  # mobile bearer in engine; telegram source needs the dashboard token
    "/intake",  # intake_token checked by the handler
    "/onboarding/ping",  # liveness probe used by the installer shell
})

# Tauri WebView origins (macOS / Linux use the custom scheme, Windows the
# http alias). The desktop shell loads the board from the sidecar URL, so in
# practice its Origin matches Host — these are a safety net.
_TAURI_ORIGINS: frozenset[str] = frozenset({"tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"})


def _cors_origins() -> set[str]:
    raw = os.environ.get("KOMPANY_CORS_ORIGINS", "")
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}


_ANY_BIND = {"0.0.0.0", "::", "[::]", ""}


def _allowed_hosts() -> set[str]:
    """Explicit ``KOMPANY_ALLOWED_HOSTS``; else, when the server was bound to a
    concrete non-loopback address (``KOMPANY_BIND_HOST`` set by run_server),
    that address alone. A wildcard bind (0.0.0.0 / ::) cannot be defaulted —
    the operator must list the hostnames clients use."""
    explicit = _explicit_hosts()
    if explicit:
        return set(explicit)
    bind = os.environ.get("KOMPANY_BIND_HOST", "").strip().lower()
    if bind and bind not in _ANY_BIND and not is_loopback_host(bind):
        return {bind}
    return set()


def _explicit_hosts() -> frozenset[str]:
    """Exact names from ``KOMPANY_ALLOWED_HOSTS``; a broken list counts as empty."""
    from kompany.core.approval_identity import allowed_host_names

    names, errors = allowed_host_names(os.environ.get("KOMPANY_ALLOWED_HOSTS", ""))
    return frozenset() if errors else names


def _host_only(netloc: str) -> str:
    """``example.com:8000`` -> ``example.com``; keeps IPv6 brackets."""
    netloc = netloc.strip().lower()
    if netloc.startswith("["):
        return netloc.split("]")[0] + "]"
    return netloc.rsplit(":", 1)[0] if ":" in netloc else netloc


def is_loopback_host(host: str) -> bool:
    return _host_only(host) in LOOPBACK_HOSTS


def local_host_ok(request: Request, extra: frozenset[str] = frozenset()) -> bool:
    """Exactly one Host header, naming this machine (any port) or ``extra``."""
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    name = _host_only(hosts[0])
    return name in LOCAL_HOST_NAMES or name in extra


def origin_allowed(origin: str, host_header: str) -> bool:
    """Same-origin (by Host header), configured CORS origin, or Tauri shell."""
    origin = (origin or "").strip().rstrip("/")
    if not origin or origin == "null":
        return False
    if origin in _cors_origins() or origin in _TAURI_ORIGINS:
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    if parts.netloc.lower() == (host_header or "").strip().lower():
        return True
    # Same loopback machine on a different port is still "us" (dev server,
    # docs). Any non-loopback mismatch is cross-site.
    return is_loopback_host(parts.netloc) and is_loopback_host(host_header or "")


def _is_exempt(path: str) -> bool:
    return path in TOKEN_EXEMPT_PATHS


def _supplied_ok(request: Request, expected: str) -> bool:
    from kompany.interfaces.api_parts.dashboard import _dashboard_auth_error

    settings = _settings()
    return _dashboard_auth_error(
        settings, request.headers.get("authorization"), request.query_params.get("token", ""), request
    ) is None


def _settings() -> Any:
    from kompany.interfaces import api

    try:
        return api.get_engine().settings
    except Exception:  # noqa: BLE001 — no engine yet (first boot): gate on env only
        return None


def _settings_if_loaded() -> Any:
    """Settings of an engine that already exists; never creates one."""
    from kompany.interfaces import api

    engine = getattr(api, "_engine", None)
    return getattr(engine, "settings", None) if engine is not None else None


def _configured_token(settings: Any) -> str:
    if settings is None:
        return os.environ.get("WEB_DASHBOARD_TOKEN", "") or ""
    return str(getattr(settings, "web_dashboard_token", "") or "")


def dashboard_token_ok(request: Request) -> bool:
    """True when no token is configured (local mode) or the caller supplied it."""
    expected = _configured_token(_settings())
    return not expected or _supplied_ok(request, expected)


def request_actor(request: Request) -> Any:
    """The entrance an HTTP request came through, said truthfully.

    ``dashboard`` only for the login cookie with no token in the request;
    anything carrying a Bearer header or ``?token=`` is ``api``, also when a
    cookie comes along. The engine decides what each entrance may do.
    """
    from kompany.core.approval_identity import API, DASHBOARD, DASHBOARD_LOCAL, Actor
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_valid

    settings = _settings()
    if settings is None:
        return Actor(API)  # settings unreadable: never treat that as "no token"
    # Whatever else it carries, a request with a token is a token caller.
    if request.headers.get("authorization") or request.query_params.get("token"):
        return Actor(API)
    expected = _configured_token(settings)
    if not expected:
        return Actor(DASHBOARD_LOCAL) if local_browser_request(request) else Actor(API)
    _remember_token()
    session = request.cookies.get("kompany_dashboard_session", "")
    ttl = getattr(settings, "dashboard_session_ttl_seconds", 30 * 24 * 60 * 60)
    if session and _dashboard_session_valid(expected, session, ttl):
        return Actor(DASHBOARD)
    return Actor(API)


FORWARDING_HEADERS = ("forwarded", "x-real-ip", "via")


def _has_forwarding_header(request: Request) -> bool:
    for name in request.headers.keys():
        low = name.lower()
        if low in FORWARDING_HEADERS or low.startswith("x-forwarded-"):
            return True
    return False


def local_browser_request(request: Request) -> bool:
    """A browser on this machine talking to this engine directly.

    All must hold: the connection comes from a loopback address and carries
    no forwarding header; exactly one Host header naming this machine; and
    exactly one Origin equal to this engine's own address (scheme, host and
    port) or the desktop app's fixed origin. ``KOMPANY_CORS_ORIGINS`` does not
    count. A local program can still send all of this, so it is a record,
    not proof of who approved.
    """
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1"):
        return False
    if _has_forwarding_header(request):
        return False
    if not local_host_ok(request):
        return False
    origins = request.headers.getlist("origin")
    if len(origins) != 1:
        return False
    origin = origins[0].strip().rstrip("/").lower()
    if origin in _TAURI_ORIGINS:
        return True
    host = request.headers["host"].strip().lower()
    return origin == f"{request.url.scheme}://{host}"


def _remember_token() -> None:
    try:
        from kompany.interfaces import api

        engine = api._engine
        if engine is not None and hasattr(engine, "remember_dashboard_token"):
            engine.remember_dashboard_token()
    except Exception:  # noqa: BLE001 — a note must never block a request
        pass


def _wants_html(request: Request) -> bool:
    return request.method == "GET" and "text/html" in (request.headers.get("accept") or "")


class ApiAccessGuard:
    """Pure ASGI middleware (keeps SSE streaming untouched)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        denial = self.check(request)
        if denial is not None:
            await denial(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def check(self, request: Request) -> Response | None:
        host_header = request.headers.get("host", "")
        loaded_token = _configured_token(_settings_if_loaded())
        if not loaded_token and not local_host_ok(request, _explicit_hosts()):
            return JSONResponse({"detail": "host not allowed"}, status_code=421)
        if loaded_token:
            _remember_token()
        allowed_hosts = _allowed_hosts()
        if allowed_hosts and _host_only(host_header) not in allowed_hosts and not is_loopback_host(host_header):
            return JSONResponse({"detail": "host not allowed"}, status_code=421)
        origin = request.headers.get("origin")
        if origin and not origin_allowed(origin, host_header):
            return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        if request.method == "OPTIONS":
            return None  # CORS preflight — CORSMiddleware answers or 405s
        path = request.url.path
        if _is_exempt(path):
            return None
        if dashboard_token_ok(request):  # also local, unconfigured mode: loopback + origin guard only
            return None
        if _wants_html(request):
            from urllib.parse import quote

            wanted = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/dashboard/login?next={quote(wanted, safe='/?=&#')}", status_code=303)
        return JSONResponse(
            {"detail": "authentication required: dashboard token (Bearer / ?token= / login cookie)"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )


def assert_bind_allowed(host: str, settings: Any = None) -> None:
    """Refuse to start open to other machines without a token.

    Refused without a dashboard token: a non-loopback bind, or a
    ``KOMPANY_ALLOWED_HOSTS`` entry that names another host (a proxy in
    front cannot be detected, so a name of our own proves no login). Override
    with ``KOMPANY_ALLOW_OPEN_BIND=1`` only when something in front really
    checks who calls. A broken ``KOMPANY_ALLOWED_HOSTS`` always refuses.
    """
    from kompany.core.approval_identity import LOCAL_NAMES, allowed_host_names

    names, errors = allowed_host_names(os.environ.get("KOMPANY_ALLOWED_HOSTS", ""))
    if errors:
        raise SystemExit(
            "Refusing to start: KOMPANY_ALLOWED_HOSTS has " + "; ".join(errors)
            + ". List exact host names separated by commas (no wildcards, no leading dot)."
        )
    token = _configured_token(settings)
    open_ok = os.environ.get("KOMPANY_ALLOW_OPEN_BIND", "").strip() == "1"
    outside = sorted(n for n in names if n not in LOCAL_NAMES)
    if outside and not token and not open_ok:
        raise SystemExit(
            f"Refusing to start: KOMPANY_ALLOWED_HOSTS names {', '.join(outside)} but no dashboard "
            "token is set. Set WEB_DASHBOARD_TOKEN, web_dashboard_token in config.yaml, or keep it in the "
            "vault with `kompany credential-set web_dashboard_token`; behind "
            "any proxy a token is needed. Set KOMPANY_ALLOW_OPEN_BIND=1 only if the proxy itself "
            "checks who calls."
        )
    if is_loopback_host(host):
        return
    if token:
        return
    if open_ok:
        return
    raise SystemExit(
        f"Refusing to bind {host!r} without authentication. Set WEB_DASHBOARD_TOKEN "
        "(or web_dashboard_token in config.yaml) so every route requires the token, "
        "or set KOMPANY_ALLOW_OPEN_BIND=1 to accept an open API on purpose."
    )


__all__ = [
    "ApiAccessGuard", "assert_bind_allowed", "dashboard_token_ok", "is_loopback_host", "origin_allowed",
    "request_actor",
]
