"""External MCP *client* for the agentic loop (06-16 P4, issue #154).

Kompany ships an MCP *server* (``interfaces/mcp_server.py``); this is the
inverse: a client that attaches to founder-configured *external* MCP
servers (stdio, SSE, or streamable HTTP), lists their tools, and exposes
each as an in-loop :class:`Tool` named ``mcp__<server>__<tool>`` that
dispatches through the MCP session.

Role scoping (issue #154): ``settings.mcp_servers`` defines the servers
and ``settings.role_mcp_servers`` maps each role (cto, cmo, ...) to the
server names it may use. ``load_mcp_tools(settings, role=...)`` returns
only that role's servers; ``role=None`` keeps the original all-servers
behavior. The task executor builds the harness registry with the task's
role, so the ticker exposes each role only its own tools.

Design constraints:

- ``mcp`` is an OPTIONAL dependency (``[mcp]`` extra). Imports are guarded;
  with the package absent the loader yields no tools and a health note —
  it never crashes the loop.
- A server that is unreachable / errors during listing is SKIPPED with a
  health note; other servers still load.
- Classification default is SAFE: an unknown MCP tool is
  ``EXTERNAL_ACTION`` (gated through ``propose_action``) unless the server
  or tool is marked read-only in config (``read_only: true`` on the server,
  or a tool name listed in the server's ``read_only_tools``).
- The MCP Python SDK is async; tools are dispatched synchronously by the
  loop, so each call runs its own short-lived async session via
  ``asyncio.run`` in a worker thread (robust whether or not an event loop
  is already running).
- String values in ``command``, ``args``, ``env``, ``url`` and ``headers``
  may reference environment variables as ``${NAME}``. No secret is stored
  in config; an unset name stays literal so the health note shows it.

Config shape (``settings.mcp_servers`` — a list of dicts)::

    [
      {"name": "context7", "transport": "stdio",
       "command": "npx", "args": ["-y", "@upstash/context7-mcp"],
       "read_only": true},
      {"name": "aihot", "transport": "http",
       "url": "https://aihot.news/api/mcp", "read_only": true},
      {"name": "gmail", "transport": "stdio",
       "command": "mail-mcp-gmail",
       "env": {"GMAIL_ADDRESS": "${GMAIL_ADDRESS}"}},
    ]

and ``settings.role_mcp_servers``::

    {"cto": ["context7", "vercel"], "cmo": ["context7", "gmail", "aihot"]}
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
from typing import Any

from kompany.config.mcp_config import (
    normalize_mcp_servers,
    resolve_role_servers,
)
from kompany.core.agent_tools.base import SideEffect, ToolContext
from kompany.llm.client_parts._types import ToolSpec

__all__ = [
    "mcp_available",
    "load_mcp_tools",
    "register_mcp_tools",
    "claude_servers_for_role",
    "find_mcp_tool",
    "McpServerConfig",
    "McpTool",
    "MCP_TOOL_PREFIX",
]

MCP_TOOL_PREFIX = "mcp__"
_CALL_TIMEOUT_SECONDS = 30.0
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value: Any) -> str:
    """Expand ``${NAME}`` references from the environment; unset stay literal."""
    text = str(value)
    return _ENV_REF.sub(
        lambda m: os.environ.get(m.group(1), m.group(0)), text
    )


def mcp_available() -> bool:
    """Whether the optional ``mcp`` package is importable."""
    try:
        import mcp  # noqa: F401
        import mcp.client.session  # noqa: F401
        return True
    except Exception:  # noqa: BLE001 — optional dep
        return False


class McpServerConfig:
    """Normalized config for one external MCP server."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.name = str(raw.get("name") or "").strip()
        transport = str(raw.get("transport") or "stdio").strip().lower()
        if transport in {"streamable_http", "streamable-http", "streamablehttp"}:
            transport = "http"
        self.transport = transport
        command = raw.get("command")
        self.command = _expand(command) if command else None
        self.args = [_expand(a) for a in (raw.get("args") or [])]
        self.env = {
            str(k): _expand(v) for k, v in (raw.get("env") or {}).items()
        }
        url = raw.get("url")
        self.url = _expand(url) if url else None
        self.headers = {
            str(k): _expand(v) for k, v in (raw.get("headers") or {}).items()
        }
        self.read_only = bool(raw.get("read_only", False))
        self.read_only_tools = set(raw.get("read_only_tools") or [])

    def is_read_only(self, tool_name: str) -> bool:
        return self.read_only or tool_name in self.read_only_tools

    def valid(self) -> bool:
        if not self.name:
            return False
        if self.transport == "stdio":
            return bool(self.command)
        if self.transport in {"sse", "http"}:
            return bool(self.url)
        return False

    def claude_config(self) -> dict[str, Any]:
        """Render as a Claude Code ``--mcp-config`` server entry."""
        if self.transport == "stdio":
            entry: dict[str, Any] = {
                "command": str(self.command),
                "args": list(self.args),
            }
            if self.env:
                entry["env"] = dict(self.env)
            return entry
        entry = {"type": self.transport, "url": str(self.url)}
        if self.headers:
            entry["headers"] = dict(self.headers)
        return entry


def _run_async(coro):
    """Run an async coroutine to completion from sync code, robustly.

    Uses a dedicated thread + fresh event loop so it works even when the
    caller already runs inside an event loop (e.g. the API server).
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro)).result(
            timeout=_CALL_TIMEOUT_SECONDS + 5.0
        )


async def _open_session(cfg: McpServerConfig):
    """Async context manager yielding a connected ``ClientSession``.

    Returns an async context manager object the caller ``async with``-es.
    """
    from contextlib import AsyncExitStack, asynccontextmanager

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    @asynccontextmanager
    async def _ctx():
        from kompany.core.restart_needed import refuse_outbound

        # Before any connection or program start: after a restore nothing leaves until the restart.
        refuse_outbound(f"MCP server {cfg.name or '(unnamed)'}")
        async with AsyncExitStack() as stack:
            if cfg.transport in {"sse", "http"}:
                if cfg.transport == "sse":
                    from mcp.client.sse import sse_client

                    streams = await stack.enter_async_context(
                        sse_client(cfg.url, headers=cfg.headers or None)
                    )
                else:
                    from mcp.client.streamable_http import (
                        streamable_http_client,
                    )

                    http_client = None
                    if cfg.headers:
                        import httpx

                        http_client = await stack.enter_async_context(
                            httpx.AsyncClient(headers=cfg.headers)
                        )
                    streams = await stack.enter_async_context(
                        streamable_http_client(
                            cfg.url, http_client=http_client
                        )
                    )
                read, write = streams[0], streams[1]
                session = await stack.enter_async_context(
                    ClientSession(read, write)
                )
                await session.initialize()
                yield session
            else:
                params = StdioServerParameters(
                    command=str(cfg.command),
                    args=cfg.args,
                    env=cfg.env or None,
                )
                streams = await stack.enter_async_context(
                    stdio_client(params)
                )
                read, write = streams[0], streams[1]
                session = await stack.enter_async_context(
                    ClientSession(read, write)
                )
                await session.initialize()
                yield session

    return _ctx()


async def _list_tools_async(cfg: McpServerConfig) -> list[dict[str, Any]]:
    ctx = await _open_session(cfg)
    async with ctx as session:
        result = await session.list_tools()
        out = []
        for t in result.tools:
            out.append({
                "name": t.name,
                "description": t.description or "",
                "input_schema": getattr(t, "inputSchema", None)
                or {"type": "object", "properties": {}},
            })
        return out


async def _call_tool_async(cfg: McpServerConfig, tool_name: str, args: dict) -> str:
    ctx = await _open_session(cfg)
    async with ctx as session:
        result = await asyncio.wait_for(
            session.call_tool(tool_name, args or {}),
            timeout=_CALL_TIMEOUT_SECONDS,
        )
        return _stringify_result(result)


def _stringify_result(result: Any) -> str:
    """Flatten an MCP CallToolResult into an observation string."""
    parts: list[str] = []
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
        else:
            parts.append(json.dumps(_to_plain(item), ensure_ascii=False, default=str))
    if getattr(result, "isError", False):
        return "ERROR (mcp tool): " + ("\n".join(parts) or "(no detail)")
    return "\n".join(parts) or "(mcp tool returned no content)"


def _to_plain(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:  # noqa: BLE001
            pass
    return str(obj)


class McpTool:
    """In-loop tool backed by one tool on one external MCP server."""

    def __init__(self, cfg: McpServerConfig, spec: dict[str, Any]) -> None:
        self._cfg = cfg
        self._tool_name = spec["name"]
        self._description = spec.get("description", "")
        self._parameters = spec.get("input_schema") or {
            "type": "object", "properties": {}
        }
        self._side_effect = (
            SideEffect.READ if cfg.is_read_only(self._tool_name)
            else SideEffect.EXTERNAL_ACTION
        )

    @property
    def name(self) -> str:
        return f"{MCP_TOOL_PREFIX}{self._cfg.name}__{self._tool_name}"

    @property
    def dispatch_name(self) -> str:
        return self.name

    @property
    def description(self) -> str:
        tag = "" if self._side_effect is SideEffect.READ else " (SIDE EFFECT — gated)"
        return f"[MCP:{self._cfg.name}] {self._description}{tag}"

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def side_effect(self) -> SideEffect:
        return self._side_effect

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        """Inline path (read-only MCP tools). Gated ones never reach here."""
        from kompany.core.restart_needed import RestartRequired, refuse_outbound

        try:
            refuse_outbound(f"MCP tool {self.name}")
        except RestartRequired as exc:
            return f"ERROR: MCP tool {self.name} was not called: {exc}"
        try:
            return _run_async(_call_tool_async(self._cfg, self._tool_name, args))
        except Exception as exc:  # noqa: BLE001 — observation, never a crash
            return (
                f"ERROR: MCP tool {self.name} failed: "
                f"{type(exc).__name__}: {exc}"
            )

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )


def find_mcp_tool(settings: Any, full_name: str) -> McpTool | None:
    """Resolve an approved ``mcp__<server>__<tool>`` name without connecting.

    Used by the approval pipeline to describe and later run a gated MCP
    tool that is not in the plugin integration registry. The tool schema
    is unknown without a list call; the approval card executes with the
    stored inputs directly.
    """
    if not isinstance(full_name, str) or not full_name.startswith(MCP_TOOL_PREFIX):
        return None
    rest = full_name[len(MCP_TOOL_PREFIX):]
    best: tuple[McpServerConfig, str] | None = None
    for raw in normalize_mcp_servers(getattr(settings, "mcp_servers", None)):
        cfg = McpServerConfig(raw)
        if not cfg.valid():
            continue
        prefix = f"{cfg.name}__"
        if rest.startswith(prefix) and rest[len(prefix):]:
            if best is None or len(cfg.name) > len(best[0].name):
                best = (cfg, rest[len(prefix):])
    if best is None:
        return None
    cfg, tool_name = best
    return McpTool(
        cfg,
        {
            "name": tool_name,
            "description": f"External MCP tool {tool_name} on {cfg.name}",
            "input_schema": {"type": "object", "properties": {}},
        },
    )


def claude_servers_for_role(
    settings: Any, role: str | None
) -> dict[str, dict[str, Any]]:
    """Claude Code ``mcpServers`` entries for a role's configured servers."""
    raw_servers, _notes = resolve_role_servers(settings, role)
    out: dict[str, dict[str, Any]] = {}
    for raw in raw_servers:
        cfg = McpServerConfig(raw)
        if cfg.valid():
            out[cfg.name] = cfg.claude_config()
    return out


def register_mcp_tools(
    registry: Any, engine: Any, role: str | None = None
) -> list[str]:
    """Load a role's MCP tools into ``registry``; best-effort health notes."""
    settings = getattr(engine, "settings", None)
    try:
        tools, notes = load_mcp_tools(settings, role=role)
    except Exception as exc:  # noqa: BLE001 — MCP loading can't block the loop
        tools, notes = [], [
            f"External MCP servers failed to load: {type(exc).__name__}: {exc}"
        ]
    for tool in tools:
        registry.register(tool)
    for note in notes:
        _health_note(engine, note, role)
    return notes


def _health_note(engine: Any, note: str, role: str | None) -> None:
    """Record an MCP health note via the engine audit log, best-effort."""
    audit = getattr(engine, "audit", None)
    if audit is None or not hasattr(audit, "record"):
        return
    try:
        audit.record(
            "mcp.health",
            note,
            detail={},
            agent_role=str(role or "ceo"),
        )
    except Exception:  # noqa: BLE001 — note is best-effort
        pass


def load_mcp_tools(
    settings: Any, role: str | None = None
) -> tuple[list[McpTool], list[str]]:
    """Build :class:`McpTool` instances for the selected external servers.

    Returns ``(tools, health_notes)``. Never raises:

    - ``role`` selects only that role's servers from
      ``settings.role_mcp_servers``; ``None`` loads every configured server.
    - ``mcp`` package missing → no tools + a single note.
    - a server that is invalid / unreachable / errors on list → skipped + note.
    """
    from kompany.core.restart_needed import RestartRequired, refuse_outbound

    raw_servers, notes = resolve_role_servers(settings, role)
    if not raw_servers:
        return [], notes
    try:
        refuse_outbound("MCP servers (list of tools)")
    except RestartRequired as exc:
        notes.append(f"External MCP servers were not contacted: {exc}")
        return [], notes
    if not mcp_available():
        notes.append(
            "MCP client unavailable: the optional 'mcp' package is not "
            "installed; external MCP servers were skipped."
        )
        return [], notes

    tools: list[McpTool] = []
    for raw in raw_servers:
        try:
            cfg = McpServerConfig(raw)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"MCP server config invalid ({exc}); skipped.")
            continue
        if not cfg.valid():
            notes.append(
                f"MCP server {cfg.name or '(unnamed)'!r} has invalid "
                f"{cfg.transport!r} config; skipped."
            )
            continue
        try:
            specs = _run_async(_list_tools_async(cfg))
        except Exception as exc:  # noqa: BLE001 — unreachable server, skip
            notes.append(
                f"MCP server {cfg.name!r} unreachable "
                f"({type(exc).__name__}: {exc}); skipped."
            )
            continue
        for spec in specs:
            tools.append(McpTool(cfg, spec))
    return tools, notes
