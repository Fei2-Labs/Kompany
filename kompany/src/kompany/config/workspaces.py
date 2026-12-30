"""Workspace registry — one isolated data dir per brand (issue #15).

Decision A: a workspace IS a data dir. Each brand keeps its own DB,
credential vault, ledger, and integration credentials — hard isolation,
nothing is ever shared across workspaces. This module only manages the
*registry* (which dirs exist + which one is active); it never touches
the data inside a workspace.

Registry file: ``~/.kompany-workspaces.json`` — deliberately OUTSIDE any
workspace data dir so switching never moves the registry itself. Shape::

    {
      "active": "default",
      "workspaces": {
        "default": {"data_dir": "~/.kompany", "label": "Default",
                     "created_at": "..."}
      }
    }

Precedence contract (must match ``KompanySettings.load``):

1. ``KOMPANY_DATA_DIR`` env — explicit override, registry is BYPASSED
   entirely (the daemon plist pins a brand this way; one plist per
   brand for multi-brand daemons, future work).
2. The active workspace's ``data_dir`` from this registry.
3. ``~/.kompany`` default.

A ``data_dir`` key inside the chosen workspace's ``config.yaml`` still
applies after step 2/3 (issue #21 behaviour is unchanged).

Tests override the registry location via ``KOMPANY_WORKSPACES_FILE``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REGISTRY_FILE = "~/.kompany-workspaces.json"
DEFAULT_WORKSPACES_ROOT = "~/.kompany-workspaces"
DEFAULT_WORKSPACE_NAME = "default"
DEFAULT_DATA_DIR = "~/.kompany"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class WorkspaceError(ValueError):
    """Invalid workspace operation (unknown name, duplicate, bad name)."""


def registry_path() -> Path:
    """Registry file location (``KOMPANY_WORKSPACES_FILE`` overrides)."""
    override = os.environ.get("KOMPANY_WORKSPACES_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(DEFAULT_REGISTRY_FILE).expanduser()


def _seed_registry() -> dict[str, Any]:
    """Fresh registry: the legacy single data dir becomes ``default``."""
    return {
        "active": DEFAULT_WORKSPACE_NAME,
        "workspaces": {
            DEFAULT_WORKSPACE_NAME: {
                "data_dir": DEFAULT_DATA_DIR,
                "label": "Default",
                "created_at": datetime.now(UTC).isoformat(),
            },
        },
    }


def load_registry() -> dict[str, Any]:
    """Read the registry, seeding the default migration when missing.

    Read-only: the seed is returned in memory; the file is only written
    by mutating ops (register/set_active/remove). A corrupt registry
    file also falls back to the seed rather than crashing engine boot.
    """
    path = registry_path()
    if not path.exists():
        return _seed_registry()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return _seed_registry()
    if not isinstance(data, dict) or not isinstance(data.get("workspaces"), dict):
        return _seed_registry()
    if not data["workspaces"]:
        return _seed_registry()
    if data.get("active") not in data["workspaces"]:
        data["active"] = next(iter(data["workspaces"]))
    return data


def _save_registry(data: dict[str, Any]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def _entry_payload(name: str, entry: dict[str, Any], active: str) -> dict[str, Any]:
    return {
        "name": name,
        "label": entry.get("label") or name,
        "data_dir": str(Path(str(entry.get("data_dir", ""))).expanduser()),
        "created_at": entry.get("created_at"),
        "active": name == active,
    }


def workspaces_list() -> dict[str, Any]:
    """Canonical list payload — identical across CLI/REST/MCP/SDK.

    ``env_override`` flags that ``KOMPANY_DATA_DIR`` is set, i.e. the
    registry's active entry is currently being bypassed.
    """
    data = load_registry()
    active = data["active"]
    return {
        "active": active,
        "env_override": bool(os.environ.get("KOMPANY_DATA_DIR", "").strip()),
        "workspaces": [
            _entry_payload(name, entry, active)
            for name, entry in sorted(data["workspaces"].items())
        ],
    }


def register(name: str, data_dir: str | Path, label: str = "") -> dict[str, Any]:
    """Add a workspace entry pointing at ``data_dir``. Does not mkdir."""
    if not _NAME_RE.match(name):
        raise WorkspaceError(
            f"Invalid workspace name {name!r}: use lowercase letters, "
            "digits, '-' or '_' (max 64 chars)."
        )
    data = load_registry()
    if name in data["workspaces"]:
        raise WorkspaceError(f"Workspace {name!r} already exists.")
    entry = {
        "data_dir": str(data_dir),
        "label": label or name,
        "created_at": datetime.now(UTC).isoformat(),
    }
    data["workspaces"][name] = entry
    _save_registry(data)
    return _entry_payload(name, entry, data["active"])


#: Written into a workspace's data folder when it is created or switched to.
#: While no dashboard login is set up there, nothing can be approved in that
#: workspace from this machine without a login (``_local_mode_refusal``).
NEEDS_LOGIN_FILENAME = ".local-approval-needs-login"
_NEEDS_LOGIN_TEXT = (
    "This workspace was created or switched to on this machine. Local approval without a "
    "dashboard login is off here until a login is set up in this workspace.\n"
)


def mark_needs_login(data_dir: str | Path, *, doing: str = "switched") -> None:
    """Turn local approval without login off for ``data_dir``; raises when it cannot."""
    folder = Path(str(data_dir)).expanduser()
    try:
        from kompany.core.data_folder import create_data_folder

        create_data_folder(folder)
        (folder / NEEDS_LOGIN_FILENAME).write_text(_NEEDS_LOGIN_TEXT)
    except OSError as exc:
        raise WorkspaceError(
            f"Could not prepare the workspace folder {folder}: {exc}. Nothing was {doing}."
        ) from exc


def needs_login(data_dir: str | Path) -> bool:
    return (Path(str(data_dir)).expanduser() / NEEDS_LOGIN_FILENAME).exists()


def effective_data_dir(folder: str | Path) -> Path:
    """The folder the engine really uses for a workspace folder.

    ``KOMPANY_DATA_DIR`` wins; otherwise a ``data_dir`` key in the folder's
    ``config.yaml`` redirects it (as ``KompanySettings.load`` does).
    """
    env = os.environ.get("KOMPANY_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    base = Path(str(folder)).expanduser()
    config = base / "config.yaml"
    try:
        import yaml

        data = yaml.safe_load(config.read_text()) if config.is_file() else None
    except Exception:  # noqa: BLE001 — an unreadable config: the folder itself
        data = None
    if isinstance(data, dict) and data.get("data_dir"):
        return Path(str(data["data_dir"])).expanduser()
    return base


def set_active(name: str) -> dict[str, Any]:
    """Mark ``name`` as the active workspace and persist the registry.

    The registered folder and the folder really used (a ``data_dir`` in its
    ``config.yaml``) are marked first (:func:`mark_needs_login`).
    """
    data = load_registry()
    if name not in data["workspaces"]:
        known = ", ".join(sorted(data["workspaces"]))
        raise WorkspaceError(f"Unknown workspace {name!r}. Known: {known}.")
    folder = data["workspaces"][name]["data_dir"]
    mark_needs_login(folder)
    redirected = effective_data_dir(folder) if not os.environ.get("KOMPANY_DATA_DIR") else None
    if redirected is not None and redirected != Path(str(folder)).expanduser():
        mark_needs_login(redirected)
    data["active"] = name
    _save_registry(data)
    return _entry_payload(name, data["workspaces"][name], name)


# -- the whole computer: was a login ever set here? (part B) --------------------------

LOGIN_SEEN_FILENAME = ".kompany-login-seen.json"


def login_seen_path() -> Path:
    """Next to the workspace list; holds when and where, never a token."""
    return registry_path().parent / LOGIN_SEEN_FILENAME


def registry_problem() -> str | None:
    """What is wrong with an existing workspace list; ``None`` when it is sound or absent."""
    path = registry_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return f"the workspace list {path} cannot be read ({type(exc).__name__})"
    if not isinstance(data, dict) or not isinstance(data.get("workspaces"), dict) or not data["workspaces"]:
        return f"the workspace list {path} has a wrong shape"
    if not all(isinstance(v, dict) and v.get("data_dir") for v in data["workspaces"].values()):
        return f"the workspace list {path} has an entry without a data folder"
    if data.get("active") not in data["workspaces"]:
        return f"the workspace list {path} names an active workspace ({data.get('active')!r}) that is not in it"
    return None


def _folder_login(folder: Path) -> str:
    """``seen``, ``none`` or ``unknown: <why>`` for one data folder; reads only, never migrates."""
    import sqlite3

    if not folder.is_dir():
        return "unknown: the folder is not there (not mounted?)"
    config = folder / "config.yaml"
    try:
        if config.is_file():
            import yaml

            data = yaml.safe_load(config.read_text())
            if isinstance(data, dict) and data.get("web_dashboard_token"):
                return "seen"
    except Exception:  # noqa: BLE001
        return "unknown: its config.yaml cannot be read"
    db = folder / "kompany.db"
    if not db.exists():
        return "none"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "company_config" in tables and conn.execute(
                    "SELECT 1 FROM company_config WHERE key = 'dashboard_token_seen'").fetchone():
                return "seen"
            if "credential_vault" in tables and conn.execute(
                    "SELECT 1 FROM credential_vault WHERE name = 'web_dashboard_token'").fetchone():
                return "seen"
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return f"unknown: its database cannot be read ({exc})"
    return "none"


def machine_login_state() -> dict[str, Any]:
    """Look at every registered workspace (both folders): where a login was seen, what cannot be read."""
    state: dict[str, Any] = {"seen": [], "unknown": [], "problem": registry_problem()}
    if os.environ.get("WEB_DASHBOARD_TOKEN", "").strip():
        state["seen"].append("the start settings (WEB_DASHBOARD_TOKEN)")
    if state["problem"] or not registry_path().exists():
        return state
    data = json.loads(registry_path().read_text())
    for name, entry in sorted(data["workspaces"].items()):
        registered = Path(str(entry["data_dir"])).expanduser()
        for folder in dict.fromkeys([registered, effective_data_dir(registered)]):
            verdict = _folder_login(folder)
            if verdict == "seen":
                state["seen"].append(name)
            elif verdict.startswith("unknown"):
                state["unknown"].append({"workspace": name, "folder": str(folder), "why": verdict[9:]})
    state["seen"] = list(dict.fromkeys(state["seen"]))
    return state


def record_login_seen(where: str) -> bool:
    """Remember for the whole computer that a login was set (once; 0600; no token). True when new."""
    path = login_seen_path()
    if path.exists():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return False
    with os.fdopen(fd, "w") as fh:
        json.dump({"since": datetime.now(UTC).isoformat(), "workspace": where}, fh)
    return True


def login_seen_record() -> dict | None:
    try:
        return json.loads(login_seen_path().read_text())
    except (OSError, ValueError):
        return {"workspace": "unknown"} if login_seen_path().exists() else None


def local_approval_blocker(effective_dir: str | Path, login_steps: str) -> str | None:
    """Why local approval without a login is off for this folder; ``None`` when it may go on.

    Cheap: reads the workspace list, a small file, and the registered
    folders' databases read-only. What cannot be read counts as unknown,
    never as "no login".
    """
    here = Path(str(effective_dir)).expanduser()
    set_here = (f"Set a login in this workspace: {login_steps} "
                f"(for this data folder run the command with KOMPANY_DATA_DIR={here}).")
    problem = registry_problem()
    if problem:
        return (f"{problem}; until it is repaired, nothing can be approved here without a login. Log in, "
                f"or repair or remove the workspace list. {set_here}")
    folders = {here}
    if registry_path().exists():
        data = json.loads(registry_path().read_text())
        active = data["workspaces"][data["active"]]["data_dir"]
        folders |= {Path(str(active)).expanduser(), effective_data_dir(active)}
    if any(needs_login(f) for f in folders):
        return ("this workspace was created or switched to on this machine, so nothing can be approved here "
                f"without a login until one is set up in this workspace. {set_here}")
    record = login_seen_record()
    if record is not None:
        return (f"a login has been set on this computer (in workspace {record.get('workspace')}), so nothing "
                f"can be approved without a login in any workspace here. {set_here}")
    state = machine_login_state()
    if state["seen"]:
        record_login_seen(state["seen"][0])
        return (f"a login has been set on this computer (in workspace {state['seen'][0]}), so nothing can be "
                f"approved without a login in any workspace here. {set_here}")
    if state["unknown"]:
        first = state["unknown"][0]
        return (f"workspace {first['workspace']} ({first['folder']}) cannot be checked: {first['why']}. Until it "
                "is clear whether a login was set there, nothing can be approved here without a login. Mount "
                f"the folder, set a login, or remove the workspace from the list. {set_here}")
    return None


def remove(name: str) -> dict[str, Any]:
    """Remove the registry ENTRY only — the data dir is never deleted.

    The active workspace cannot be removed (switch away first); the
    brand's vault/ledger/DB stay on disk for re-registration.
    """
    data = load_registry()
    if name not in data["workspaces"]:
        known = ", ".join(sorted(data["workspaces"]))
        raise WorkspaceError(f"Unknown workspace {name!r}. Known: {known}.")
    if name == data["active"]:
        raise WorkspaceError(
            f"Workspace {name!r} is active — switch to another workspace "
            "before removing it."
        )
    entry = data["workspaces"].pop(name)
    _save_registry(data)
    payload = _entry_payload(name, entry, data["active"])
    payload["removed"] = True
    payload["data_kept"] = True
    return payload


def create(name: str, label: str = "") -> dict[str, Any]:
    """Create a fresh workspace dir under ``~/.kompany-workspaces/<name>``
    and register it. Onboarding then runs against it after a switch."""
    root = Path(
        os.environ.get("KOMPANY_WORKSPACES_ROOT", DEFAULT_WORKSPACES_ROOT)
    ).expanduser()
    target = root / name
    if not _NAME_RE.match(name):
        register(name, str(target), label=label)  # raises the plain name error
    # The folder and its mark first; only then the list: all or nothing.
    mark_needs_login(target, doing="created")
    try:
        payload = register(name, str(target), label=label)
    except WorkspaceError:
        raise
    payload["created"] = True
    return payload


def active_data_dir() -> Path | None:
    """Active workspace's data dir, or ``None`` when env bypasses it.

    Returns ``None`` when ``KOMPANY_DATA_DIR`` is set (explicit override
    wins — the registry is not consulted at all in that case).
    """
    if os.environ.get("KOMPANY_DATA_DIR", "").strip():
        return None
    data = load_registry()
    entry = data["workspaces"][data["active"]]
    return Path(str(entry["data_dir"])).expanduser()


def resolve_data_dir() -> Path:
    """Full chain: env ``KOMPANY_DATA_DIR`` > active workspace > default.

    Single helper for surfaces that need the engine's data dir without
    booting an engine (sidecar discovery, onboarding status).
    """
    env = os.environ.get("KOMPANY_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    ws = active_data_dir()
    if ws is not None:
        return ws
    return Path(DEFAULT_DATA_DIR).expanduser()
