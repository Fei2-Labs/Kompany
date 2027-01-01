"""Kompany REST API — FastAPI interface to the engine."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import time
from pathlib import Path
from secrets import compare_digest
from typing import Any, AsyncIterator

from fastapi import BackgroundTasks, Body, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from kompany.core.engine import KompanyEngine
from kompany.core.event_hub import get_event_hub
from kompany.interfaces.mcp_bridge import router as mcp_bridge_router
from kompany.interfaces.web import render_dashboard
from kompany.remote import request_from_telegram_update

app = FastAPI(
    title="Kompany API",
    description="Autonomous business operating system for solo founders.",
    version="0.1.0",
)
app.include_router(mcp_bridge_router)

# Access guard (security audit 2026-09-04): origin/CSRF check on every
# request, token gate on every route when web_dashboard_token is set. Added
# first so it wraps the CORS middleware below (outermost layer).
from kompany.interfaces.api_guard import ApiAccessGuard  # noqa: E402

app.add_middleware(ApiAccessGuard)


class _MaintenanceGate:
    """While a restore runs (and until the restart): 503 for new requests; count running ones."""

    _LONG_LIVED = ("/events",)  # streams are not waited for

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.inner(scope, receive, send)
        from kompany.core import maintenance

        path = scope.get("path", "")
        if maintenance.active() and path != "/health":
            # After a restore the banner still reads /status (only the restart flag); during the
            # restore and its wait /status stays closed, and the old login cookie may no longer fit.
            if path == "/status":
                from kompany.core.restart_needed import pending_text

                if pending_text() is not None:
                    from fastapi.responses import JSONResponse

                    return await JSONResponse({"restart_required": True})(scope, receive, send)
            from fastapi.responses import JSONResponse

            return await JSONResponse({"detail": maintenance.text()}, status_code=503)(scope, receive, send)
        if path.startswith(self._LONG_LIVED):
            return await self.inner(scope, receive, send)
        maintenance.request_started()
        try:
            return await self.inner(scope, receive, send)
        finally:
            maintenance.request_finished()


app.add_middleware(_MaintenanceGate)


from kompany.core.approval_identity import ApprovalRefused  # noqa: E402


@app.exception_handler(ApprovalRefused)
async def _approval_refused(_request, exc: ApprovalRefused):  # noqa: ANN001
    """The engine refused this entrance: 403, the card stays as it was."""
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": f"refused: {exc}"}, status_code=403)


from kompany.core.data_folder import FolderBusy, FolderInUse  # noqa: E402


@app.exception_handler(FolderInUse)
@app.exception_handler(FolderBusy)
async def _folder_not_free(_request, exc: Exception):  # noqa: ANN001
    """A restore could not hold the data folder: 409 with the reason; nothing changed."""
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": str(exc)}, status_code=409)


from kompany.state.credentials import CredentialDoesNotOpen  # noqa: E402


@app.exception_handler(CredentialDoesNotOpen)
async def _credential_does_not_open(_request, exc: CredentialDoesNotOpen):  # noqa: ANN001
    """The feature needs a stored credential the vault key does not open: 409 with the command to set it."""
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": str(exc)}, status_code=409)


# CORS (07-14 cloud-deploy): when the engine runs on a VPS, the
# kompany-world UI and other browser clients need cross-origin access.
# Opt-in via KOMPANY_CORS_ORIGINS (comma-separated). Default off —
# local sidecar mode serves UI from the same origin, no CORS needed.
_cors_origins = os.environ.get("KOMPANY_CORS_ORIGINS", "").strip()
if _cors_origins:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in _cors_origins.split(",") if o.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

_engine: KompanyEngine | None = None


def get_engine() -> KompanyEngine:
    global _engine
    if _engine is None:
        _engine = KompanyEngine()
    return _engine


def reset_engine() -> None:
    """Drop the cached engine instance.

    Used by the onboarding REST endpoint after a fresh install so the
    next ``get_engine()`` call picks up the just-written ``kompany.db``.
    Also handy for tests that swap out data dirs across requests.
    """
    global _engine
    _engine = None


@app.on_event("startup")
async def _start_background_workers() -> None:
    """Start engine background workers (watchdog scanner + daemon ticker).

    ``KompanyEngine.start()`` existed but nothing ever awaited it in a
    server boot, so the watchdog's proactive scanner and the tick loop
    only ran in tests (which call ``scan_once``/``tick_once`` directly).
    Live-verification finding, 06-12-daemon-tick-loop.

    getattr-guarded: tests stub ``_engine`` with minimal fakes that have
    no worker surface, and the hook must not force every fake to grow one.
    """
    start = getattr(get_engine(), "start", None)
    if start is not None:
        await start()


@app.on_event("shutdown")
async def _stop_background_workers() -> None:
    stop = getattr(_engine, "stop", None)
    if stop is not None:
        await stop()


# Domain routers (ADR-0003 split). Include order preserves the original
# in-file route registration order; routers are imported after ``app`` and
# the engine accessors exist, and resolve them lazily via api_parts.deps.
from kompany.interfaces.api_parts import (  # noqa: E402
    alerts as _alerts,
    channel as _channel,
    dashboard as _dashboard,
    evolution as _evolution,
    extensions as _extensions,
    integrations as _integrations,
    lifecycle as _lifecycle,
    models as _models,
    onboarding as _onboarding,
    onboarding_ping as _onboarding_ping,
    ops as _ops,
    projects as _projects,
    project_targets as _project_targets,
    runtime as _runtime,
    settings as _settings,
    system as _system,
    update as _update,
    reports as _reports,
    timing as _timing,
)

_API_PART_MODULES = (
    _onboarding,
    _onboarding_ping,
    _models,
    _settings,
    _integrations,
    _channel,
    _lifecycle,
    _ops,
    _dashboard,
    _runtime,
    _projects,
    _project_targets,
    _alerts,
    _system,
    _extensions,
    _evolution,
    _update,
    _reports,
    _timing,
)

for _part in _API_PART_MODULES:
    _router = getattr(_part, "router", None)
    if _router is not None:
        app.include_router(_router)

# Re-export every part-level name (routes, models, helpers) so existing
# imports and monkeypatch targets like ``kompany.interfaces.api.list_projects``
# keep working. Engine accessors are skipped: the canonical ``get_engine`` /
# ``reset_engine`` live in this module.
_PART_EXPORT_SKIP = {"app", "router", "get_engine", "reset_engine"}
for _part in _API_PART_MODULES:
    for _name, _value in vars(_part).items():
        if _name.startswith("__") or _name in _PART_EXPORT_SKIP:
            continue
        if _name not in globals():
            globals()[_name] = _value

def _web_ui_dir() -> Path:
    """Resolve the bundled ``web_ui/`` directory inside the installed package."""
    return Path(__file__).resolve().parent.parent / "web_ui"


def _board_ui_dir() -> Path:
    """Resolve the built operations-board SPA inside the installed package.

    Source lives in ``kompany-core/board-ui/``; ``vite build`` emits into
    ``src/kompany/board_ui/dist/`` so the wheel / PyInstaller bundle ships
    it. May be absent in a dev checkout that hasn't run a board build yet —
    callers must guard for ``is_dir()`` being False.
    """
    return Path(__file__).resolve().parent.parent / "board_ui" / "dist"


# Clean URL alias for the onboarding page so callers can link to
# ``/ui/onboarding`` instead of the bare ``.html`` file. Must be
# registered before the StaticFiles mount so it wins over the static
# router. Returns a 307 so the WebView updates its location bar to the
# canonical static path (preserves relative asset resolution).
@app.get("/ui/onboarding", include_in_schema=False)
def onboarding_alias() -> RedirectResponse:
    return RedirectResponse(url="/ui/onboarding.html", status_code=307)


# Mount the cyberpunk SPA at /ui. ``html=True`` tells StaticFiles to serve
# ``index.html`` for the directory root, so ``/ui/`` works without a list view.
_WEB_UI_DIR = _web_ui_dir()
if _WEB_UI_DIR.is_dir():
    app.mount("/ui", StaticFiles(directory=str(_WEB_UI_DIR), html=True), name="ui")

# Kompany World (Phaser office visualization) at /world/. The built
# SPA lives in ``world_ui/dist/`` — deploy it there on the VPS. When
# absent (local dev without the world UI), the mount is skipped.
_WORLD_UI_DIR = Path(__file__).resolve().parent.parent / "world_ui" / "dist"
if _WORLD_UI_DIR.is_dir():
    app.mount("/world", StaticFiles(directory=str(_WORLD_UI_DIR), html=True), name="world")


# ---------------------------------------------------------------------
# Operations board SPA at ``/`` (the new default landing).
#
# The React/Vite board is built into ``board_ui/dist/`` and served at the
# site root. The old cyberpunk terminal stays reachable at ``/ui/`` (mount
# above). This block is the LAST thing registered in the module so every
# API router wins over the SPA catch-all — only paths no router claimed
# fall through to ``index.html`` (client-side routing).
#
# When the board hasn't been built yet (dev checkout, no ``npm run build``),
# ``board_ui/dist/`` is absent: fall back to the old ``/ui/`` redirect so
# startup never crashes.
_BOARD_UI_DIR = _board_ui_dir()
_BOARD_INDEX = _BOARD_UI_DIR / "index.html"

# Non-SPA URL prefixes that must NEVER be rewritten to the board's
# ``index.html`` — they belong to API routers, the old UI, docs, or health.
_NON_SPA_PREFIXES = (
    "ui",
    "dashboard",
    "observability",
    "events",
    "agents",
    "health",
    "docs",
    "redoc",
    "openapi.json",
    "assets",
)

BOARD_AVAILABLE = _BOARD_INDEX.is_file()


def board_file_response(dist: Path, full_path: str) -> FileResponse:
    """Resolve a board catch-all path to a real dist/ file or the SPA shell.

    PWA shell files (manifest, service worker, icons) sit at the top level of
    dist/. They are served as files: answering ``/sw.js`` with HTML makes the
    browser reject the worker. Only single-segment, non-dot names qualify, so
    a request can never reach outside dist/.
    """
    index = dist / "index.html"
    if full_path and "/" not in full_path and not full_path.startswith("."):
        candidate = dist / full_path
        if candidate.is_file() and candidate != index:
            headers = {"Cache-Control": "no-cache"} if full_path.endswith((".js", ".webmanifest")) else None
            return FileResponse(str(candidate), headers=headers)
    return FileResponse(str(index))

if BOARD_AVAILABLE:
    # Serve the hashed JS/CSS bundle. ``base: '/'`` in vite.config.ts makes
    # the SPA request ``/assets/*``, so mount the assets dir there.
    _BOARD_ASSETS = _BOARD_UI_DIR / "assets"
    if _BOARD_ASSETS.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=str(_BOARD_ASSETS)),
            name="board-assets",
        )

    @app.get("/", include_in_schema=False)
    def board_root() -> FileResponse:
        """Serve the operations board at the site root."""
        return FileResponse(str(_BOARD_INDEX))

    @app.get("/{full_path:path}", include_in_schema=False)
    def board_spa(full_path: str) -> FileResponse:
        """SPA catch-all: return ``index.html`` for client-side routes.

        Registered after every API router, so real endpoints win. Only
        unknown, non-API GET paths reach here; they get the board shell and
        React Router resolves the route in the browser. API/UI/docs prefixes
        are excluded so a stray miss 404s instead of masking a real route.
        """
        first = full_path.split("/", 1)[0]
        if first in _NON_SPA_PREFIXES:
            raise HTTPException(status_code=404)
        return board_file_response(_BOARD_UI_DIR, full_path)

else:  # pragma: no cover - depends on build artifacts being present

    @app.get("/", include_in_schema=False)
    def root_redirect() -> RedirectResponse:
        """Board not built yet — fall back to the cyberpunk terminal."""
        return RedirectResponse(url="/ui/", status_code=307)
