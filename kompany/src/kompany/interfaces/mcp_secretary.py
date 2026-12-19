"""Narrow observation tools for the founder's secretary, with no engine access."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from mcp.server import Server
from mcp.types import TextContent, Tool, ToolAnnotations

_PAGE = {
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
    "offset": {"type": "integer", "minimum": 0, "maximum": 100_000, "default": 0},
}


def _tool(name: str, description: str, *, project: bool = False) -> Tool:
    properties = dict(_PAGE)
    if project:
        properties["project_id"] = {"type": "string", "minLength": 1, "maxLength": 128}
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": ["project_id"] if project else [],
            "additionalProperties": False,
        },
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )


def build_secretary_server(db_path: Path) -> Server:
    """A distinct MCP registry, pointed explicitly at an existing live SQLite file."""
    if not db_path.is_absolute() or not db_path.is_file():
        raise ValueError("Secretary access requires an existing absolute database path")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    server = Server("kompany-secretary")
    tools = (
        _tool("secretary_projects", "List project IDs, names, types and states."),
        _tool(
            "secretary_project_tasks",
            "Read task IDs, owners, status and blockers for a single project. "
            "has_result indicates a stored result exists, not that it was verified.",
            project=True,
        ),
        _tool("secretary_pending_approvals", "List pending approval summaries, not payloads or comments."),
    )

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return list(tools)

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        # Check independently of the SDK's schema validation. Never forward a
        # name or arguments to the engine, admin MCP, or a generic SQL tool.
        if name not in {tool.name for tool in tools}:
            raise ValueError("Tool not available to the secretary")
        limit, offset = arguments.get("limit", 50), arguments.get("offset", 0)
        if type(limit) is not int or type(offset) is not int or not (1 <= limit <= 100 and 0 <= offset <= 100_000):
            raise ValueError("Invalid pagination")
        page = (limit + 1, offset)
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
                db.row_factory = sqlite3.Row
                if name == "secretary_projects":
                    rows = db.execute(
                        "SELECT id, name, type, status FROM projects ORDER BY id LIMIT ? OFFSET ?", page
                    ).fetchall()
                elif name == "secretary_project_tasks":
                    project_id = arguments.get("project_id")
                    if not isinstance(project_id, str) or not 1 <= len(project_id) <= 128:
                        raise ValueError("Invalid project ID")
                    if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                        raise ValueError("Project not found")
                    rows = db.execute(
                        "SELECT id, project_id, title, assigned_agent, status, block_reason, "
                        "updated_at, completed_at, "
                        "CASE WHEN result IS NOT NULL AND result != '' THEN 1 ELSE 0 END AS has_result "
                        "FROM tasks WHERE project_id = ? ORDER BY id LIMIT ? OFFSET ?",
                        (project_id, *page),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT id, project_id, action_type, summary, status, severity, created_at "
                        "FROM approval_requests WHERE status = 'pending' ORDER BY id LIMIT ? OFFSET ?", page
                    ).fetchall()
        except sqlite3.Error:
            # Do not leak a path or storage internals to remote consumers.
            raise RuntimeError("Secretary data is unavailable") from None
        items = [dict(row) for row in rows[:limit]]
        for item in items:
            if "has_result" in item:
                item["has_result"] = bool(item["has_result"])
        return [TextContent(
            type="text",
            text=json.dumps({"items": items, "next_offset": offset + limit if len(rows) > limit else None}),
        )]

    return server
