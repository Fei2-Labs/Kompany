"""``kompany doctor`` — one health tree that says what is broken and how to fix it.

Read-only, offline (no LLM or network calls), cheap enough to run from a
REST handler. Every check is isolated: a check that raises becomes a
``warn`` node carrying the exception instead of failing the whole report,
so the founder always gets a tree.

Node shape (stable, additive-only)::

    {"id", "label", "status": "ok" | "warn" | "fail" | "info",
     "detail": str, "fix": str | None, "children": [node, ...]}

Roll-up: a parent's status is the worst of its children (fail > warn > ok);
``info`` never affects the roll-up. The root carries ``summary`` counts.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Callable

_RANK = {"ok": 0, "info": 0, "warn": 1, "fail": 2}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def node(id_: str, label: str, status: str, detail: str = "", fix: str | None = None,
         children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    kids = children or []
    if kids:
        worst = max((k["status"] for k in kids), key=lambda s: _RANK.get(s, 0))
        if _RANK.get(worst, 0) > _RANK.get(status, 0):
            status = worst
    return {"id": id_, "label": label, "status": status, "detail": detail, "fix": fix, "children": kids}


def _guard(id_: str, label: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — a broken check is itself a finding
        return node(id_, label, "warn", f"check could not run: {type(exc).__name__}: {exc}",
                    "Run `kompany doctor --json` and attach the output to a bug report.")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_database(engine: Any) -> dict[str, Any]:
    row = engine.db.execute("PRAGMA quick_check").fetchone()
    verdict = str(row[0]) if row else "no result"
    ok = verdict.lower() == "ok"
    size = engine.db.db_path.stat().st_size if engine.db.db_path.exists() else 0
    return node("database", "SQLite database", "ok" if ok else "fail",
                f"{engine.db.db_path.name} quick_check={verdict}, {size / 1024:.0f} KiB",
                None if ok else "Restore the latest verified backup: `kompany backups` then `kompany restore <id>`.")


def check_folder_lock(engine: Any) -> dict[str, Any]:
    """Whether other programs are seen through the data folder's lock file."""
    folder = engine._data_folder()
    folder.hold()
    if folder.lock_problem:
        return node("folder_lock", "Data folder lock", "warn", folder.lock_problem,
                    "Stop every other program that uses this data folder before a restore.")
    return node("folder_lock", "Data folder lock", "ok", f"{folder.lock_path} held by this process")


def check_restart_needed(engine: Any) -> dict[str, Any]:
    """A process that restored a backup and was not restarted since."""
    from kompany.core.restart_needed import RESTART_TEXT, pending_here, status_on_disk

    record = pending_here() or status_on_disk(engine.settings.data_dir)
    if record:
        return node("restart_needed", "Restart after restore", "fail",
                    f"backup {record.get('backup_id')} was restored by process {record.get('pid')}: "
                    f"{RESTART_TEXT}", "Restart Kompany (the engine or the app).")
    return node("restart_needed", "Restart after restore", "ok", "no restore waits for a restart")


def check_restore_files(engine: Any) -> dict[str, Any]:
    """The mark of a cut-off restore, and the space the raw copies of command-line restores take."""
    from pathlib import Path

    from kompany.core.restore_cli import RAW_PREFIX, read_mark, rescue_command

    data_dir = Path(engine.settings.data_dir)
    mark = read_mark(data_dir)
    raws = sorted((data_dir / "backups").glob(RAW_PREFIX + "*"))
    size = sum(f.stat().st_size for d in raws for f in d.iterdir() if f.is_file())
    space = f"{len(raws)} raw copies before restores, {size / 1024 / 1024:.1f} MiB (never removed automatically)"
    if mark is not None:
        return node("restore_files", "Restore files", "fail",
                    f"a restore was cut off and is not checked yet; {space}", f"Run `{rescue_command(mark)}`.")
    return node("restore_files", "Restore files", "ok", space)


def _login_closed(engine: Any, unopened: list[str]) -> bool:
    """The dashboard token in use is the stand-in for a stored one that does not open."""
    return ("web_dashboard_token" in unopened
            and "web_dashboard_token" in getattr(engine.settings, "_unopened_credentials", ()))


def check_stored_credentials(engine: Any) -> dict[str, Any]:
    """Stored credentials the current key does not open (after a restore, CISO 6.3 point 7)."""
    from kompany.core.restore_cli import key_check
    from kompany.state.credentials import CLOSED_LOGIN_TEXT

    keys = key_check(engine.db, engine.settings.vault_key)
    if not keys["unopened"]:
        return node("stored_credentials", "Stored credentials", "ok",
                    f"{keys['total']} stored credentials, all open with the current key")
    status = "warn" if keys["passes"] else "fail"
    return node("stored_credentials", "Stored credentials", status,
                f"{len(keys['unopened'])} of {keys['total']} stored credentials do not open with the current key: "
                + ", ".join(keys["unopened"]) + "; the features that use them report an error"
                + (f"; {CLOSED_LOGIN_TEXT}" if _login_closed(engine, keys["unopened"]) else ""),
                "Set each again with `kompany credential-set <name>`.")


def check_file_rights(engine: Any) -> dict[str, Any]:
    """Data folder 0700 and database 0600; existing installs are not changed, only shown."""
    import stat
    from pathlib import Path

    data_dir = Path(engine.settings.data_dir)
    db = data_dir / "kompany.db"
    loose = []
    if data_dir.exists() and stat.S_IMODE(data_dir.stat().st_mode) & 0o077:
        loose.append(f"chmod 700 {data_dir}")
    if db.exists() and stat.S_IMODE(db.stat().st_mode) & 0o077:
        loose.append(f"chmod 600 {db}")
    if loose:
        return node("file_rights", "File rights", "warn",
                    "the data folder or the database can be read by other users of this computer",
                    "Run: " + " && ".join(loose))
    return node("file_rights", "File rights", "ok", "data folder 0700, database 0600")


def check_workspace_logins(engine: Any) -> dict[str, Any]:
    """Which workspaces need a login for local approvals, and which could not be checked."""
    from kompany.config.workspaces import login_seen_record, machine_login_state, marked_folders_not_in_list

    # With the engine's own folder: opening its live database a second time in this process and
    # closing it again would drop the engine's SQLite locks.
    state = machine_login_state(engine.settings.data_dir)
    record = login_seen_record()
    if state["problem"]:
        return node("workspace_logins", "Workspace logins", "warn", state["problem"],
                    "Repair or remove the workspace list; until then local approval without login is off.")
    parts = []
    if record or state["seen"]:
        parts.append("a login was set on this computer"
                     + (f" (in {', '.join(state['seen'])})" if state["seen"] else "")
                     + ": every workspace needs a login for approvals")
    if state["unknown"]:
        parts.append("could not be checked: " + ", ".join(f"{u['workspace']} ({u['why']})" for u in state["unknown"]))
    if state.get("marked"):
        parts.append("marked after a create or switch (a login is needed there): " + ", ".join(state["marked"]))
    left = marked_folders_not_in_list()
    if left:
        parts.append("folders with the mark that are not in the workspace list (a create that stopped): "
                     + ", ".join(left) + "; create the workspace again with the same name, or remove the folder")
    if not parts:
        return node("workspace_logins", "Workspace logins", "ok",
                    "no login was ever set on this computer; set one before you approve anything important")
    return node("workspace_logins", "Workspace logins", "warn" if state["unknown"] or left else "ok",
                "; ".join(parts))


def check_runtime(engine: Any) -> dict[str, Any]:
    state = engine.get_runtime_state() or {}
    st = str(state.get("state") or "unknown")
    ticker = getattr(engine, "ticker", None)
    ticks = None
    try:
        ticks = engine.daemon_ticks.count() if hasattr(engine, "daemon_ticks") and hasattr(engine.daemon_ticks, "count") else None
    except Exception:  # noqa: BLE001
        ticks = None
    if st == "suspended":
        return node("runtime", "Runtime", "warn", f"suspended since {state.get('since')}: {state.get('reason') or 'no reason'}",
                    "Resume with `kompany runtime resume` once the cause is fixed.")
    detail = f"state={st}"
    if ticker is not None:
        detail += f", tick interval {getattr(ticker, 'tick_interval_seconds', '?')}s"
    if ticks is not None:
        detail += f", {ticks} ticks recorded"
    return node("runtime", "Runtime", "ok" if st == "running" else "info", detail)


def check_llm(engine: Any) -> dict[str, Any]:
    s = engine.settings
    keys = {name: bool(getattr(s, name, "")) for name in (
        "anthropic_api_key", "openai_api_key", "gemini_api_key", "glm_api_key", "kimi_api_key", "custom_api_key")}
    source = None
    try:
        from kompany.core.model_source_ops import get_model_source
        source = get_model_source(engine)
    except Exception:  # noqa: BLE001
        source = None
    tiers = {t: s.get_model_for_tier(t) for t in ("apex", "primary", "economy")}
    has_key = any(keys.values())
    detail = "models " + ", ".join(f"{t}={m}" for t, m in tiers.items())
    if source:
        detail += f"; model source {source.get('provider') or source.get('kind') or 'configured'}"
    if has_key:
        detail += "; keys: " + ", ".join(k.replace("_api_key", "") for k, v in keys.items() if v)
    if has_key or source:
        return node("llm", "LLM provider", "ok", detail)
    return node("llm", "LLM provider", "fail", detail + "; no API key and no model source",
                "Connect a provider in Settings → Model, or `kompany credentials set <provider>_api_key`.")


def check_health_events(engine: Any) -> dict[str, Any]:
    kinds = engine.health_events.open_by_kind()
    if not kinds:
        return node("health_events", "Watchdog events", "ok", "no open events")
    children = [node(f"health.{k}", k, "fail" if k in ("runway_alert", "retry_exhausted", "stranded_in_progress") else "warn",
                     f"{v['count']} open, newest {v['newest']} UTC",
                     "Resolve in NEEDS YOU (continue / snooze / dismiss).") for k, v in kinds.items()]
    return node("health_events", "Watchdog events", "warn", f"{sum(v['count'] for v in kinds.values())} open", None, children)


def check_work(engine: Any) -> dict[str, Any]:
    projects = engine.projects.list_active()
    blocked: list[str] = []
    for p in projects:
        for t in engine.projects.list_tasks(p.id):
            if str(getattr(t.status, "value", t.status)) == "blocked":
                ask = (t.result or {}).get("founder_action") if isinstance(t.result, dict) else None
                blocked.append(f"{p.name}: {t.title} — {ask or 'needs a connection or approval'}")
    pending = len(engine.approvals.list_pending())
    children = [
        node("work.projects", "Active projects", "ok" if projects else "info", f"{len(projects)} active"),
        node("work.blocked", "Blocked tasks", "warn" if blocked else "ok",
             "; ".join(blocked)[:600] if blocked else "none",
             "Each blocked task names the connection or approval it needs — see NEEDS YOU." if blocked else None),
        node("work.approvals", "Pending approvals", "info" if pending else "ok", f"{pending} waiting for you"),
    ]
    return node("work", "Work", "ok", "", None, children)


def check_integrations(engine: Any) -> dict[str, Any]:
    from kompany.core.tool_actions import integrations_list
    rows = integrations_list(engine)
    children = []
    for r in rows:
        connected = bool(r.get("connected"))
        children.append(node(f"integration.{r['integration_id']}", r.get("display_name") or r["integration_id"],
                             "ok" if connected else "info",
                             "connected" if connected else "not connected (" + ", ".join(r.get("required_credentials") or []) + ")",
                             None if connected else "Connect it in Settings → Integrations when the team needs it."))
    return node("integrations", "Integrations", "ok", f"{sum(1 for c in children if c['status'] == 'ok')}/{len(children)} connected", None, children)


def check_backups(engine: Any) -> dict[str, Any]:
    rows = engine.backups.list_backups()
    if not rows:
        return node("backups", "Backups", "warn", "no backups yet", "Run `kompany backup` (or enable remote backup).")
    latest = rows[0]
    created = latest.get("created_at") or ""
    age_days = None
    try:
        age_days = (datetime.now(UTC) - datetime.fromisoformat(created)).days
    except ValueError:
        pass
    stale = age_days is not None and age_days > 7
    detail = f"{len(rows)} snapshot(s); latest {latest.get('id')}"
    if age_days is not None:
        detail += f" ({age_days}d old)"
    if not latest.get("sha256"):
        detail += "; latest has no integrity digest"
    return node("backups", "Backups", "warn" if stale else "ok", detail,
                "Take a fresh snapshot: `kompany backup`." if stale else None)


def check_access(engine: Any) -> dict[str, Any]:
    from kompany.core.restore_cli import key_check
    from kompany.state.credentials import CLOSED_LOGIN_TEXT

    if _login_closed(engine, key_check(engine.db, engine.settings.vault_key)["unopened"]):
        return node("access", "API access", "fail", CLOSED_LOGIN_TEXT,
                    "Run `kompany credential-set web_dashboard_token`, restart Kompany, log in with the new token.")
    token = bool(getattr(engine.settings, "web_dashboard_token", ""))
    return node("access", "API access", "ok" if token else "info",
                "dashboard token set — every route requires it" if token
                else "no dashboard token — API is open on loopback only (public binds are refused)",
                None if token else "Set WEB_DASHBOARD_TOKEN before exposing the API beyond this machine.")


def check_build(engine: Any) -> dict[str, Any]:
    info: dict[str, Any] = {}
    try:
        from kompany.interfaces.api_parts.system import build_info
        info = build_info(engine) or {}
    except Exception:  # noqa: BLE001
        info = {}
    stale = bool(info.get("stale"))
    release = info.get("release") or {}
    drift = info.get("drift") or {}
    parts = [f"{k}={v}" for k, v in info.items() if v and k in ("version", "commit", "repo_head", "newer_commits")]
    if release.get("source"):
        parts.append(f"source={release['source']}")
    if drift.get("drift"):
        return node("build", "Build", "fail",
                    "deployment drift: " + ", ".join(parts), drift.get("hint"))
    return node("build", "Build", "warn" if stale else "info",
                ", ".join(parts) or "build info unavailable",
                info.get("hint") if stale else None)


def check_installation_role(engine: Any) -> dict[str, Any]:
    from kompany.core.installation_role import resolve_installation_role
    r = resolve_installation_role()
    detail = f"role={r.role}, source={r.source}, {r.reason}"
    if not r.trusted:
        return node("installation_role", "Installation role", "warn", detail,
                    f"Fix the role file {r.path}: root-owned, not group/world-writable, one of customer|contributor|maintainer "
                    "(e.g. `sudo kompany daemon install --role maintainer`).")
    return node("installation_role", "Installation role", "info", detail)


def check_extensions(engine: Any) -> dict[str, Any]:
    rows = engine.extensions.list() if getattr(engine, "extensions", None) is not None else []
    if not rows:
        return node("extensions", "Extensions", "info", "no customer extensions installed")
    blocked = [r for r in rows if r["status"] == "blocked"]
    pending = [r for r in rows if r["status"] == "installed"]
    detail = f"{len(rows)} installed, {sum(1 for r in rows if r['status'] == 'active')} active, {len(pending)} awaiting approval, {len(blocked)} blocked"
    if blocked:
        return node("extensions", "Extensions", "warn", detail,
                    "Blocked by Core version: " + "; ".join(f"{r['id']}: {r['block_reason']}" for r in blocked)
                    + ". Update the extension or roll Core back — nothing was deleted.")
    return node("extensions", "Extensions", "info", detail)


def _evo_checks() -> tuple[tuple[str, str, Callable[[Any], dict[str, Any]]], ...]:
    from kompany.core import doctor_checks as dc

    return (
        ("souls", "Souls", dc.check_souls),
        ("workflows", "Workflows", dc.check_workflows),
        ("plugins", "Plugins", dc.check_plugins),
        ("ledger", "Ledger", dc.check_ledger),
        ("artifacts", "Artifact workspace", dc.check_artifact_workspace),
        ("evolution_flip", "Evolution flip-rate", dc.check_evolution_flip),
    )


def check_update(engine: Any) -> dict[str, Any]:
    """Offline: reports the cached release check; warns when behind or a switch is unverified."""
    from kompany.core.updater.install import layout
    from kompany.core.updater.state import load_state

    st = load_state(engine.settings.data_dir)
    lay = layout(engine.settings.data_dir)
    from kompany import __version__

    detail = f"installed {__version__}"
    latest = (st.latest or {}).get("kompany", {}).get("version")
    if latest:
        detail += f", latest release {latest} (checked {str(st.last_check_at)[:10]})"
    detail += ", release layout" if lay["running_from_release"] else (", desktop bundle" if lay["frozen"] else ", checkout/venv install")
    if st.phase in ("failed", "rolled_back") and st.error:
        return node("update", "Update", "warn", detail + f"; last update {st.phase}", st.error)
    if st.update_available:
        return node("update", "Update", "warn", detail + " — update available",
                    "Settings → Update, or `kompany update apply`." if lay["running_from_release"]
                    else "Reinstall the desktop app." if lay["frozen"] else "Run ops/bootstrap_release.sh once, then `kompany update apply`.")
    return node("update", "Update", "info", detail)


CHECKS: tuple[tuple[str, str, Callable[[Any], dict[str, Any]]], ...] = (
    ("database", "SQLite database", check_database),
    ("folder_lock", "Data folder lock", check_folder_lock),
    ("restart_needed", "Restart after restore", check_restart_needed),
    ("restore_files", "Restore files", check_restore_files),
    ("stored_credentials", "Stored credentials", check_stored_credentials),
    ("file_rights", "File rights", check_file_rights),
    ("workspace_logins", "Workspace logins", check_workspace_logins),
    ("runtime", "Runtime", check_runtime),
    ("llm", "LLM provider", check_llm),
    ("health_events", "Watchdog events", check_health_events),
    ("work", "Work", check_work),
    ("integrations", "Integrations", check_integrations),
    ("backups", "Backups", check_backups),
    ("access", "API access", check_access),
    ("build", "Build", check_build),
    ("installation_role", "Installation role", check_installation_role),
    ("extensions", "Extensions", check_extensions),
    ("update", "Update", check_update),
)


KIND_DOCTOR_FAILED = "doctor_failed"
DOCTOR_DIR = "doctor"
_HISTORY_CAP = 200


def run_doctor(engine: Any, *, persist: bool = True) -> dict[str, Any]:
    """Run every check; return the health tree with a summary.

    Self-test gate (08-29 R1): the report is also persisted to
    ``<data_dir>/doctor/last.json`` (+ ``history.jsonl``) and mirrored as one
    open ``doctor_failed`` health event while any node fails — resolved
    automatically on the next clean run. ``persist=False`` for pure reads.
    """
    children = [_guard(id_, label, lambda fn=fn: fn(engine)) for id_, label, fn in CHECKS + _evo_checks()]
    root = node("kompany", "Kompany", "ok", "", None, children)
    flat = _flatten(root)[1:]  # counts exclude the root roll-up itself
    root["summary"] = {
        "status": root["status"],
        "ok": sum(1 for n in flat if n["status"] == "ok"),
        "warn": sum(1 for n in flat if n["status"] == "warn"),
        "fail": sum(1 for n in flat if n["status"] == "fail"),
        "fixes": [f"{n['label']}: {n['fix']}" for n in flat if n.get("fix") and n["status"] in ("warn", "fail")],
        "checked_at": datetime.now(UTC).isoformat(),
    }
    if persist:
        persist_report(engine, root)
    return root


# Nodes that report the COMPANY's state, not the installed code: an open
# watchdog alarm or a missing LLM key must never fail a release gate or file a
# second doctor_failed event on top of itself.
# Stored credentials that do not open (also the dashboard login) are data too:
# they must not roll an update back.
GATE_IGNORED_NODES: frozenset[str] = frozenset({"kompany", "llm", "health_events", "access", "stored_credentials"})


def gate_failures(root: dict[str, Any]) -> list[str]:
    """Ids of failing nodes that indicate broken code/config (release gate)."""
    return [n["id"] for n in _flatten(root)
            if n["status"] == "fail" and n["id"] not in GATE_IGNORED_NODES and not n["id"].startswith("health.")]


def persist_report(engine: Any, root: dict[str, Any]) -> None:
    """Write last.json + history.jsonl; keep exactly one open doctor_failed event while failing."""
    import json

    try:
        data_dir = getattr(engine.settings, "data_dir", None)
        if data_dir:
            d = data_dir / DOCTOR_DIR
            d.mkdir(parents=True, exist_ok=True)
            (d / "last.json").write_text(json.dumps(root, indent=2, default=str), encoding="utf-8")
            hist = d / "history.jsonl"
            s = root["summary"]
            line = json.dumps({"checked_at": s["checked_at"], "status": s["status"], "ok": s["ok"], "warn": s["warn"],
                               "fail": s["fail"], "fixes": s["fixes"]})
            lines = hist.read_text(encoding="utf-8").splitlines() if hist.exists() else []
            lines.append(line)
            hist.write_text("\n".join(lines[-_HISTORY_CAP:]) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — persistence is advisory
        pass
    try:
        he = getattr(engine, "health_events", None)
        if he is None:
            return
        open_ = he.list(status="open", kind=KIND_DOCTOR_FAILED, limit=10)
        ids = set(gate_failures(root))
        failing = [n for n in _flatten(root)[1:] if n["id"] in ids]
        if failing and not open_:
            he.record(kind=KIND_DOCTOR_FAILED, detail={
                "nodes": [{"id": n["id"], "label": n["label"], "detail": n["detail"], "fix": n.get("fix")} for n in failing[:10]],
                "checked_at": root["summary"]["checked_at"],
                "hint": "Run `kompany doctor` for the tree; the event resolves itself on the next clean run."})
        elif not failing and open_:
            for ev in open_:
                he.resolve(ev["id"], "continue", resolved_by="system")
    except Exception:  # noqa: BLE001
        pass
    try:
        # R7 flip-rate watchdog: one open evolution_rubber_stamp event while
        # either lane sits at 0; resolved automatically when it recovers.
        from kompany.core.artifact_evolution.flip_stats import reconcile_rubber_stamp
        reconcile_rubber_stamp(engine)
    except Exception:  # noqa: BLE001 — advisory, like doctor_failed
        pass


def _flatten(n: dict[str, Any]) -> list[dict[str, Any]]:
    out = [n]
    for c in n.get("children", []):
        out.extend(_flatten(c))
    return out


def render_tree(root: dict[str, Any]) -> str:
    """Plain-text tree for terminals without rich."""
    glyph = {"ok": "✓", "info": "·", "warn": "!", "fail": "✗"}
    lines: list[str] = []

    def walk(n: dict[str, Any], depth: int) -> None:
        pad = "  " * depth
        line = f"{pad}{glyph.get(n['status'], '?')} {n['label']}"
        if n.get("detail"):
            line += f" — {n['detail']}"
        lines.append(line)
        if n.get("fix") and n["status"] in ("warn", "fail"):
            lines.append(f"{pad}    fix: {n['fix']}")
        for c in n.get("children", []):
            walk(c, depth + 1)

    walk(root, 0)
    return "\n".join(lines)


__all__ = ["CHECKS", "GATE_IGNORED_NODES", "KIND_DOCTOR_FAILED", "gate_failures", "node", "persist_report", "render_tree", "run_doctor"]
