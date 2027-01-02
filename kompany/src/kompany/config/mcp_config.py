"""Role-scoped external MCP server configuration (issue #154).

Pure helpers only: no MCP SDK import, no network, no secrets. Server
definitions live in ``settings.mcp_servers`` (a list of dicts) and each
role's allowlist in ``settings.role_mcp_servers`` (role -> server names).
A server definition is shared; a role list only selects which configured
servers that role may use.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "DEFAULT_ROLE_MCP_SERVERS",
    "default_role_mcp_servers",
    "normalize_mcp_servers",
    "normalize_role_mcp_servers",
    "resolve_role_servers",
]

# Same role -> capability split as the Kiro Crew bot MCP setup. These are
# defaults only: a named server is used only when it is also defined in
# ``mcp_servers``, and an explicit ``role_mcp_servers`` in config.yaml
# replaces the whole mapping.
DEFAULT_ROLE_MCP_SERVERS: dict[str, tuple[str, ...]] = {
    "cto": ("context7", "vercel"),
    "cmo": ("context7", "gmail", "aihot"),
    "cro": ("context7", "gmail"),
    "cfo": ("gmail",),
    "cos": ("gmail",),
}


def default_role_mcp_servers() -> dict[str, list[str]]:
    """Fresh copy of the default role -> server-name mapping."""
    return {role: list(names) for role, names in DEFAULT_ROLE_MCP_SERVERS.items()}


def normalize_mcp_servers(raw: Any) -> list[dict[str, Any]]:
    """Keep valid dict server definitions; ignore malformed entries."""
    if not isinstance(raw, list):
        return []
    return [dict(entry) for entry in raw if isinstance(entry, dict)]


def normalize_role_mcp_servers(raw: Any) -> dict[str, list[str]]:
    """Normalize a role -> server-names mapping.

    Role keys are lowercased and trimmed; a single string is accepted as a
    one-element list; names are trimmed and deduplicated in order. Non-dict
    input yields an empty mapping.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for raw_role, raw_names in raw.items():
        role = str(raw_role).strip().lower()
        if not role:
            continue
        if isinstance(raw_names, str):
            names = [raw_names]
        elif isinstance(raw_names, (list, tuple)):
            names = list(raw_names)
        else:
            continue
        clean: list[str] = []
        for item in names:
            name = str(item).strip()
            if name and name not in clean:
                clean.append(name)
        if clean:
            out.setdefault(role, [])
            for name in clean:
                if name not in out[role]:
                    out[role].append(name)
    return out


def resolve_role_servers(
    settings: Any, role: str | None
) -> tuple[list[dict[str, Any]], list[str]]:
    """Select the configured MCP server definitions available to ``role``.

    Returns ``(server_defs, health_notes)``. Rules:

    - ``role is None`` keeps the original behavior: every configured server.
    - No ``role_mcp_servers`` mapping (absent or empty) means no restriction:
      every role gets every configured server.
    - With a non-empty mapping, a role gets exactly its listed servers plus
      the optional ``"*"`` list. An unlisted role gets no servers.
    - A listed name missing from ``mcp_servers`` is skipped with a note.
    """
    raw_servers = normalize_mcp_servers(getattr(settings, "mcp_servers", None))
    if not raw_servers:
        return [], []
    if role is None:
        return raw_servers, []
    mapping = normalize_role_mcp_servers(
        getattr(settings, "role_mcp_servers", None)
    )
    if not mapping:
        return raw_servers, []
    role_key = str(role).strip().lower()
    if not role_key:
        return raw_servers, []

    wanted: list[str] = []
    for key in (role_key, "*"):
        for name in mapping.get(key, ()):
            if name not in wanted:
                wanted.append(name)

    by_name: dict[str, dict[str, Any]] = {}
    for entry in raw_servers:
        name = str(entry.get("name") or "").strip()
        if name and name not in by_name:
            by_name[name] = entry

    selected: list[dict[str, Any]] = []
    notes: list[str] = []
    for name in wanted:
        entry = by_name.get(name)
        if entry is None:
            notes.append(
                f"role {role_key!r} lists MCP server {name!r}, which is not "
                "defined in mcp_servers; skipped."
            )
            continue
        selected.append(entry)
    return selected, notes
