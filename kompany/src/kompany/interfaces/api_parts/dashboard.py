"""Observability snapshot + HTML dashboard (login, actions).

Split out of api.py per ADR-0003 (06-12-adr3-splits). Handler bodies are
verbatim moves onto a domain ``APIRouter``; route paths are unchanged.
"""

from __future__ import annotations

import html

import asyncio  # noqa: F401
import hmac  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import time  # noqa: F401
from pathlib import Path  # noqa: F401
from secrets import compare_digest  # noqa: F401
from typing import Any, AsyncIterator  # noqa: F401

from fastapi import (  # noqa: F401
    APIRouter,
    BackgroundTasks,
    Body,
    Form,
    Header,
    HTTPException,
    Request,
)
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, StreamingResponse  # noqa: F401
from pydantic import BaseModel, ConfigDict, Field  # noqa: F401

from kompany.core.event_hub import get_event_hub  # noqa: F401
from kompany.interfaces.api_parts.deps import get_engine, reset_engine  # noqa: F401
from kompany.interfaces.api_parts.models import *  # noqa: F401,F403
from kompany.interfaces.web import render_dashboard  # noqa: F401

router = APIRouter()


@router.get("/observability")
def observability() -> dict[str, Any]:
    """Return an operational observability/RPG snapshot."""
    engine = get_engine()
    return engine.observability_snapshot()


@router.get("/dashboard", response_class=HTMLResponse)
def web_dashboard(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str = "",
) -> HTMLResponse:
    engine = get_engine()
    auth_error = _dashboard_auth_error(engine.settings, authorization, token, request)
    if auth_error is not None:
        if auth_error.status_code == 401 and not authorization and not token:
            return HTMLResponse(_render_dashboard_login(), status_code=401)
        raise auth_error
    return HTMLResponse(render_dashboard(engine.observability_snapshot()))


# Where a fresh login lands. Landing-page requests (the shell's probe paths)
# go to the founder's start page; a real deep link is honoured as-is.
_LANDING_PATHS = {"", "/", "/ui", "/ui/", "/dashboard", "/dashboard/", "/dashboard/login"}


def _safe_next(raw: str | None) -> str | None:
    """Same-origin relative path only — never an absolute URL or //host."""
    if not raw:
        return None
    nxt = raw.strip()
    if not nxt.startswith("/") or nxt.startswith("//") or "://" in nxt or "\\" in nxt:
        return None
    return nxt


# Board panes (board-ui/src/App.tsx). The board uses a HashRouter, so a bare
# `/needs-you?approval=x` would hit the API, not the pane; rewrite it to the
# hash route. Exact paths only, so API sub-paths (`/projects/abc`) pass as-is.
_BOARD_PANES = {
    "/activity", "/agents", "/autopilot", "/board", "/live", "/needs-you", "/projects",
    "/reports", "/runtimes", "/settings", "/talk", "/usage",
}


def after_login_path(engine: Any, raw_next: str | None) -> str:
    nxt = _safe_next(raw_next)
    if nxt and nxt.split("?", 1)[0] not in _LANDING_PATHS:  # a hash route (/#/x) is a deep link
        if "#" not in nxt and nxt.split("?", 1)[0] in _BOARD_PANES:
            return "/#" + nxt
        return nxt
    try:
        from kompany.interfaces.api import BOARD_AVAILABLE
        from kompany.state.ui_preferences import start_path

        return start_path(engine.get_ui_preferences(), board_available=BOARD_AVAILABLE)
    except Exception:  # noqa: BLE001 — never block a login on a preference read
        return "/"


@router.get("/dashboard/login", response_class=HTMLResponse)
def dashboard_login(next: str | None = None) -> HTMLResponse:
    engine = get_engine()
    if not getattr(engine.settings, "web_dashboard_token", ""):
        raise HTTPException(status_code=503, detail="web dashboard auth is not configured")
    return HTMLResponse(_render_dashboard_login(next=_safe_next(next)))


@router.post("/dashboard/login")
def dashboard_login_submit(
    request: Request,
    dashboard_token: str = Form(...),
    next: str | None = Form(None),
) -> RedirectResponse:
    engine = get_engine()
    expected = getattr(engine.settings, "web_dashboard_token", "")
    if not expected:
        raise HTTPException(status_code=503, detail="web dashboard auth is not configured")
    if not compare_digest(dashboard_token, expected):
        raise HTTPException(status_code=401, detail="invalid dashboard token")

    response = RedirectResponse(after_login_path(engine, next), status_code=303)
    _set_session_cookie(response, request, engine, expected)
    return response


@router.get("/dashboard/session")
def dashboard_session(request: Request, token: str = "", next: str | None = None) -> RedirectResponse:
    """Exchange a dashboard token for the login cookie in one GET.

    The desktop shell in remote mode opens this URL at launch with the token it
    stored in Settings → Desktop Connection, so the founder never sees the
    login form. The token lives in the URL for exactly one hop; the redirect
    target never carries it.
    """
    engine = get_engine()
    expected = getattr(engine.settings, "web_dashboard_token", "")
    if not expected:
        raise HTTPException(status_code=503, detail="web dashboard auth is not configured")
    if not token or not compare_digest(token, expected):
        return RedirectResponse(
            "/dashboard/login" + (f"?next={_safe_next(next)}" if _safe_next(next) else ""), status_code=303
        )
    response = RedirectResponse(after_login_path(engine, next), status_code=303)
    _set_session_cookie(response, request, engine, expected)
    return response


def _set_session_cookie(response: RedirectResponse, request: Request, engine: Any, expected: str) -> None:
    ttl = getattr(engine.settings, "dashboard_session_ttl_seconds", 30 * 24 * 60 * 60)
    try:
        value = _dashboard_session_value(expected)
    except SessionSecretUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Login is not available: the session secret cannot be read. Check the engine log.",
        ) from exc
    response.set_cookie(
        "kompany_dashboard_session",
        value,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=ttl,
    )


@router.get("/dashboard/logout")
def dashboard_logout() -> RedirectResponse:
    response = RedirectResponse("/dashboard/login", status_code=303)
    response.delete_cookie(
        "kompany_dashboard_session",
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/dashboard/logout-everywhere")
def dashboard_logout_everywhere(request: Request) -> JSONResponse:
    """End every login session (this one too): all cookies stop working."""
    from kompany.interfaces.api_guard import request_actor

    get_engine().end_all_dashboard_sessions(actor=request_actor(request))
    response = JSONResponse({"status": "ended"})
    response.delete_cookie("kompany_dashboard_session", httponly=True, samesite="lax")
    return response


@router.post("/dashboard/action")
def dashboard_action(
    req: DashboardActionRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    token: str = "",
) -> dict[str, Any]:
    engine = get_engine()
    auth_error = _dashboard_auth_error(engine.settings, authorization, token, request)
    if auth_error is not None:
        raise auth_error
    action = req.action.strip().lower().replace("_", "-")
    if action == "runtime-status":
        result = engine.get_runtime_state()
    elif action == "heartbeat":
        result = engine.heartbeat_once()
    elif action == "approvals":
        result = {"approvals": engine.list_approvals()}
    elif action == "replay-cleanup":
        result = engine.cleanup_remote_replays()
    elif action == "approve":
        if not req.approval_id:
            raise HTTPException(status_code=400, detail="approval_id is required")
        from kompany.interfaces.api_guard import request_actor

        approval = engine.approve_request(req.approval_id, actor=request_actor(request))
        if approval is None:
            raise HTTPException(status_code=404, detail="approval not found")
        from kompany.core.approval_effects import nothing_booked

        if message := nothing_booked(approval):
            raise HTTPException(status_code=409, detail=message)
        result = {"approval": approval}
    elif action == "reject":
        if not req.approval_id:
            raise HTTPException(status_code=400, detail="approval_id is required")
        from kompany.interfaces.api_guard import request_actor

        approval = engine.reject_request(
            req.approval_id, actor=request_actor(request), reason=req.reason or "dashboard rejection"
        )
        if approval is None:
            raise HTTPException(status_code=404, detail="approval not found")
        result = {"approval": approval}
    elif action == "runtime-suspend":
        result = engine.suspend(reason=req.reason or "dashboard request")
    elif action == "runtime-resume":
        result = engine.resume()
        if result.get("status") == "handoff_required":
            raise HTTPException(status_code=409, detail=result["message"])
    else:
        raise HTTPException(status_code=400, detail="unsupported dashboard action")
    return {"status": "ok", "action": action, "result": result}


def _dashboard_auth_error(
    settings: Any,
    authorization: str | None,
    token: str,
    request: Request | None = None,
) -> HTTPException | None:
    expected = getattr(settings, "web_dashboard_token", "")
    if not expected:
        return HTTPException(status_code=503, detail="web dashboard auth is not configured")

    supplied = token
    if not supplied and authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = value

    if supplied and compare_digest(supplied, expected):
        return None
    if request is not None:
        session = request.cookies.get("kompany_dashboard_session", "")
        ttl = getattr(settings, "dashboard_session_ttl_seconds", 30 * 24 * 60 * 60)
        if session and _dashboard_session_valid(expected, session, ttl):
            return None
    return HTTPException(status_code=401, detail="invalid dashboard token")


def _dashboard_session_value(token: str) -> str:
    issued_at = str(int(time.time()))
    return f"{issued_at}.{_dashboard_session_signature(token, issued_at)}"


class SessionSecretUnavailable(RuntimeError):
    """The server-side session secret cannot be read: no cookie is valid."""


def _session_secret() -> str:
    """The server-side session secret of the running engine; fails closed."""
    try:
        from kompany.interfaces import api

        engine = api._engine
        secret = engine.dashboard_session_secret() if engine is not None else ""
    except Exception as exc:  # noqa: BLE001 — no secret: no valid cookie
        raise SessionSecretUnavailable(str(exc)) from exc
    if not secret:
        raise SessionSecretUnavailable("no engine")
    return secret


def _dashboard_session_valid(token: str, session: str, ttl_seconds: int) -> bool:
    issued_at, separator, signature = session.partition(".")
    if not separator or not issued_at.isdigit():
        return False
    if int(issued_at) + max(0, ttl_seconds) < int(time.time()):
        return False
    try:
        expected = _dashboard_session_signature(token, issued_at)
    except SessionSecretUnavailable:
        return False
    return compare_digest(signature, expected)


def _dashboard_session_signature(token: str, issued_at: str) -> str:
    # Keyed by the token and a random secret kept on the server, so a cookie
    # cannot be computed from the token alone and all of them can be ended.
    return hmac.new(
        (token + ":" + _session_secret()).encode("utf-8"),
        f"kompany-dashboard-session:{issued_at}".encode("utf-8"),
        "sha256",
    ).hexdigest()


def _render_dashboard_login(next: str | None = None) -> str:
    return _render_dashboard_login_html().replace("__NEXT__", html.escape(next or "", quote=True))


def _render_dashboard_login_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Kompany Dashboard Login</title>
  <style>
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, sans-serif; background: radial-gradient(circle at top left, #26345f, #10131a 46%, #080a10); color: #f6f7fb; }
    main { width: min(440px, calc(100vw - 32px)); background: rgba(24, 29, 41, .9); border: 1px solid #2a3347; border-radius: 22px; padding: 28px; box-shadow: 0 20px 60px rgba(0, 0, 0, .3); }
    .label { color: #a8b3cf; font-size: 12px; text-transform: uppercase; letter-spacing: .08em; }
    h1 { margin: 8px 0 12px; }
    p { color: #c7d2ef; }
    label { display: grid; gap: 8px; margin: 20px 0; }
    input { width: 100%; border: 1px solid #3a4b6d; border-radius: 12px; padding: 12px; background: #10131a; color: #f6f7fb; font: inherit; }
    button { width: 100%; border: 0; border-radius: 12px; padding: 12px; background: linear-gradient(135deg, #78ffd6, #80d8ff); color: #10131a; font-weight: 800; cursor: pointer; }
  </style>
</head>
<body>
  <main>
    <div class="label">Kompany Dashboard</div>
    <h1>Enter dashboard token</h1>
    <p>Use the configured dashboard token to start a private browser session.</p>
    <form method="post" action="/dashboard/login">
      <input type="hidden" name="next" value="__NEXT__">
      <label>
        Dashboard token
        <input name="dashboard_token" type="password" autocomplete="current-password" autofocus required>
      </label>
      <button type="submit">Open dashboard</button>
    </form>
  </main>
</body>
</html>"""

