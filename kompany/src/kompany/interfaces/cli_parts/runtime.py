"""Runtime, heartbeat, tool policy, credential and backup commands.

Split out of cli.py per ADR-0003 (06-12-adr3-splits). Command bodies are
verbatim moves; they register on the shared ``app`` from ``common``.
"""

from __future__ import annotations

import time  # noqa: F401

import typer
from rich.console import Console  # noqa: F401
from rich.panel import Panel  # noqa: F401
from rich.table import Table  # noqa: F401

from kompany.core.debate import DebateEngine  # noqa: F401

from kompany.interfaces.cli_parts.common import (  # noqa: F401
    app,
    console,
    _get_engine,
    _emit_json,
)


from kompany.interfaces.cli_parts.delegation import AS_HELP, WORDS_HELP, cli_actor  # noqa: E402

def _cli_actor():
    from kompany.core.approval_identity import CLI, Actor

    return Actor(CLI)

@app.command("runtime")
def runtime(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Show engine runtime state."""
    engine = _get_engine(config)
    payload = engine.get_runtime_state()
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"State: {payload['state']}\n"
        f"Reason: {payload.get('reason') or '-'}\n"
        f"Since: {payload.get('since') or '-'}",
        title="Runtime",
    ))


@app.command("heartbeat")
def heartbeat(
    dispatch_notifications: bool = typer.Option(False, "--dispatch-notifications"),
    adapter: str = typer.Option("dry-run", "--adapter"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Run one heartbeat check."""
    engine = _get_engine(config)
    payload = engine.heartbeat_once(dispatch=dispatch_notifications, adapter=adapter)
    if as_json:
        _emit_json(payload)
        return
    notes = "\n".join(f"- {n['summary']}" for n in payload["notifications"])
    console.print(Panel(
        f"Runtime: {payload['runtime']['state']}\n"
        f"Pending approvals: {payload['pending_approvals']}\n"
        f"Active projects: {payload['active_projects']}\n"
        f"Notifications:\n{notes or '-'}",
        title="Heartbeat",
    ))


@app.command("heartbeat-loop")
def heartbeat_loop(
    interval: float = typer.Option(30.0, "--interval", min=0.0),
    once: bool = typer.Option(False, "--once"),
    max_ticks: int | None = typer.Option(None, "--max-ticks"),
    dispatch_notifications: bool = typer.Option(False, "--dispatch-notifications"),
    adapter: str = typer.Option("dry-run", "--adapter"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Run the heartbeat loop."""
    engine = _get_engine(config)
    ticks = 1 if once else max_ticks
    completed = 0
    while ticks is None or completed < ticks:
        payload = engine.heartbeat_once(
            dispatch=dispatch_notifications,
            adapter=adapter,
        )
        completed += 1
        if as_json:
            _emit_json(payload)
        else:
            console.print(Panel(
                f"Runtime: {payload['runtime']['state']}\n"
                f"Notifications: {len(payload['notifications'])}",
                title=f"Heartbeat #{completed}",
            ))
        if ticks is not None and completed >= ticks:
            break
        time.sleep(interval)


@app.command("tool-policies")
def tool_policies(
    agent_role: str | None = typer.Option(None, "--agent-role"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List tool authorization policies."""
    engine = _get_engine(config)
    payload = engine.list_tool_policies(agent_role=agent_role)
    if as_json:
        _emit_json(payload)
        return
    table = Table(title="Tool Authorization Policies")
    table.add_column("Agent", style="cyan")
    table.add_column("Tool")
    table.add_column("Allowed", style="green")
    table.add_column("Requires Approval", style="yellow")
    table.add_column("Reason")
    for policy in payload:
        table.add_row(
            policy["agent_role"],
            policy["tool_name"],
            str(policy["allowed"]),
            str(policy.get("requires_approval", False)),
            policy.get("reason") or "",
        )
    console.print(table)


@app.command("set-tool-policy")
def set_tool_policy(
    agent_role: str = typer.Argument(...),
    tool_name: str = typer.Argument(...),
    allowed: bool = typer.Option(..., "--allowed/--denied"),
    requires_approval: bool = typer.Option(False, "--requires-approval"),
    reason: str = typer.Option("", "--reason"),
    as_role: str = typer.Option(None, "--as", help=AS_HELP),
    owner_words_file: str = typer.Option(None, "--owner-words-file", help=WORDS_HELP),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Create or update a tool authorization policy.

    Tightening needs nothing. Loosening (allowing a tool or dropping its
    approval step) needs --as <role> --owner-words-file <file> here; it is
    recorded as that role acting for the founder, unsigned, the founder is
    notified, and `kompany tool-policy-undo` puts it back.
    """
    from kompany.core.approval_identity import ApprovalRefused

    actor = cli_actor(as_role, owner_words_file)
    engine = _get_engine(config)
    try:
        payload = engine.set_tool_policy(
            agent_role,
            tool_name,
            allowed,
            reason=reason,
            requires_approval=requires_approval,
            actor=actor,
        )
    except (ApprovalRefused, ValueError) as exc:
        console.print(f"[red]Policy not changed: {exc}[/red]")
        raise typer.Exit(1) from exc
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"{agent_role} -> {tool_name}: {payload['allowed']}\n"
        f"Requires approval: {payload.get('requires_approval', False)}",
        title="Tool Policy Updated",
    ))


@app.command("dashboard-logout-everywhere")
def dashboard_logout_everywhere(
    as_role: str = typer.Option(None, "--as", help=AS_HELP),
    owner_words_file: str = typer.Option(None, "--owner-words-file", help=WORDS_HELP),
    config: str = typer.Option(None, "--config", "-c"),
):
    """End every dashboard login session (needs --as and the founder's words here)."""
    from kompany.core.approval_identity import ApprovalRefused

    actor = cli_actor(as_role, owner_words_file)
    try:
        _get_engine(config).end_all_dashboard_sessions(actor=actor)
    except ApprovalRefused as exc:
        console.print(f"[red]Refused: {exc}[/red]")
        raise typer.Exit(1) from exc
    console.print("All dashboard sessions ended. Log in again with the token.")


@app.command("tool-policy-loosened")
def tool_policy_loosened(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List tool policies loosened for the founder by a named role."""
    rows = _get_engine(config).list_loosened_policies()
    if as_json:
        _emit_json(rows)
        return
    if not rows:
        console.print("[dim]No loosened policies are open.[/dim]")
        return
    table = Table(title="Policies loosened for the founder")
    for col in ("Role", "Tool", "By", "Before", "After", "At"):
        table.add_column(col)
    for r in rows:
        table.add_row(r["agent_role"], r["tool_name"], f"{r['by']} (unsigned)",
                      str(r["before"]), str(r["after"]), str(r["at"]))
    console.print(table)


@app.command("tool-policy-undo")
def tool_policy_undo(
    agent_role: str = typer.Argument(...),
    tool_name: str = typer.Argument(...),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Put a policy loosened for the founder back to what it was."""
    try:
        payload = _get_engine(config).undo_policy_loosening(agent_role, tool_name, actor=_cli_actor())
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(f"{agent_role} -> {tool_name}: back to allowed={payload['allowed']}, "
                        f"requires approval={payload.get('requires_approval', False)}", title="Tool Policy"))


@app.command("authorize-tool")
def authorize_tool(
    agent_role: str = typer.Argument(...),
    tool_name: str = typer.Argument(...),
    purpose: str = typer.Option("", "--purpose"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Check whether an agent may use a tool."""
    engine = _get_engine(config)
    payload = engine.authorize_tool(agent_role, tool_name, purpose=purpose)
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"Status: {payload['status']}\nReason: {payload.get('reason') or '-'}",
        title="Tool Authorization",
    ))


@app.command("use-tool")
def use_tool(
    agent_role: str = typer.Argument(...),
    tool_name: str = typer.Argument(...),
    purpose: str = typer.Option("", "--purpose"),
    approval_id: str | None = typer.Option(None, "--approval-id"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Authorize a tool use through the engine gate."""
    engine = _get_engine(config)
    payload = engine.use_tool(
        agent_role,
        tool_name,
        purpose=purpose,
        approval_id=approval_id,
    )
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"Status: {payload['status']}\n"
        f"Reason: {payload.get('reason') or '-'}\n"
        f"Approval ID: {payload.get('approval_id') or '-'}",
        title="Tool Use",
    ))


@app.command("suspend")
def suspend(
    reason: str = typer.Option("manual", "--reason", "-r"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Suspend the engine."""
    engine = _get_engine(config)
    payload = engine.suspend(reason=reason)
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"State: {payload['state']}\nReason: {payload.get('reason') or '-'}",
        title="Suspend",
    ))


@app.command("resume")
def resume(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Resume the engine."""
    engine = _get_engine(config)
    payload = engine.resume()
    if payload.get("status") == "handoff_required":
        if as_json:
            _emit_json(payload)
        else:
            console.print(payload["message"], markup=False)
        raise typer.Exit(1)
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(f"State: {payload['state']}", title="Resume"))


@app.command("drain")
def drain(
    reason: str = typer.Option("deployment", "--reason", "-r"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Begin a deployment drain (suspend + report initial drain status).

    Poll ``kompany runtime drain-status`` until ``ready_for_restart`` is
    true before restarting the process (Stage A deployment plan, step 6)."""
    engine = _get_engine(config)
    payload = engine.drain(reason=reason)
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"State: {payload['state']}\n"
        f"Active operations: {payload.get('active_operations')}\n"
        f"Ready for restart: {payload.get('ready_for_restart')}",
        title="Drain",
    ))


@app.command("drain-status")
def drain_status(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Poll drain progress without changing runtime state."""
    engine = _get_engine(config)
    payload = engine.drain_status()
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"State: {payload['state']}\n"
        f"Active operations: {payload.get('active_operations')}\n"
        f"Ready for restart: {payload.get('ready_for_restart')}",
        title="Drain status",
    ))


@app.command("credentials")
def credentials(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List configured encrypted credential names."""
    engine = _get_engine(config)
    payload = engine.list_credentials()
    if as_json:
        _emit_json(payload)
        return
    if not payload:
        console.print("[dim]No credentials configured.[/dim]")
        return
    table = Table(title="Credential Vault")
    table.add_column("Name", style="cyan")
    table.add_column("Configured", style="green")
    table.add_column("Updated", style="dim")
    for item in payload:
        table.add_row(
            item["name"],
            str(item.get("configured", True)),
            (item.get("updated_at") or "")[:19],
        )
    console.print(table)


@app.command("credential-set")
def credential_set(
    name: str = typer.Argument(...),
    value: str = typer.Option(..., "--value", prompt=True, hide_input=True),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Set an encrypted credential value."""
    engine = _get_engine(config)
    payload = engine.set_credential(name, value, actor=_cli_actor())
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(f"Credential configured: {payload['name']}", title="Credential Vault"))


@app.command("credential-delete")
def credential_delete(
    name: str = typer.Argument(...),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Delete an encrypted credential value."""
    engine = _get_engine(config)
    payload = engine.delete_credential(name, actor=_cli_actor())
    if as_json:
        _emit_json(payload)
        return
    console.print(Panel(
        f"Credential deleted: {payload['name']} ({payload['deleted']})",
        title="Credential Vault",
    ))


@app.command("credential-rotate-key", context_settings={"allow_extra_args": True,
                                                       "ignore_unknown_options": True})
def credential_rotate_key(ctx: typer.Context):
    """Replaced by `kompany vault rotate-key` (Kompany stopped). Does nothing."""
    console.print(
        "This command no longer changes anything. Rotate the vault key with every Kompany program stopped: "
        "`kompany vault rotate-key` (after a leak: `kompany vault rotate-key --compromised`). If you typed a "
        "key on the command line, it is exposed (shell history, process list): do not use that key."
    )
    raise typer.Exit(1)


@app.command("backup")
def backup(
    label: str = typer.Option("manual", "--label", "-l"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Create a labeled SQLite snapshot."""
    engine = _get_engine(config)
    result = engine.create_backup(label=label)
    if as_json:
        _emit_json(result)
        return
    console.print(Panel(
        f"ID: {result['id']}\nLabel: {result['label']}\n"
        f"Path: {result['path']}\nSize: {result['size_bytes']} bytes",
        title="Backup",
    ))


@app.command("backups")
def backups(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List SQLite snapshots, newest first."""
    engine = _get_engine(config)
    payload = engine.list_backups()
    if as_json:
        _emit_json(payload)
        return
    if not payload:
        console.print("[dim]No backups.[/dim]")
        return
    table = Table(title="Backups")
    table.add_column("ID", style="cyan")
    table.add_column("Kind", style="yellow")
    table.add_column("Label")
    table.add_column("Created", style="dim")
    table.add_column("Size", style="green")
    for r in payload:
        table.add_row(
            r["id"], r.get("kind", ""), r.get("note") or r.get("label", ""),
            r.get("created_at", "")[:19], str(r.get("size_bytes", 0)),
        )
    console.print(table)


@app.command("restore")
def restore(
    backup_id: str = typer.Argument(None, help="Backup id"),
    config: str = typer.Option(None, "--config", "-c"),
    after_failed_restore: bool = typer.Option(
        False, "--after-failed-restore",
        help="Write back the automatic backup named in the mark of a restore that was cut off"),
    keep_current: bool = typer.Option(
        False, "--keep-current",
        help="Keep the database as it is after a restore that was written but not checked (typed confirmation)"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Restore a SQLite snapshot, with Kompany stopped. Auto-creates a pre-restore backup.

    Copies the database files as they are first (backups/raw-<time>/), then
    holds the database alone and writes the backup in one transaction. It
    succeeds completely or leaves the data as it was; refused while another
    program uses the data folder.
    """
    from kompany.config.settings import KompanySettings
    from kompany.core.data_folder import FolderBusy, FolderInUse
    from kompany.core.engine_parts.ops import RESTORE_RESTART_NOTE
    from kompany.core.restore_cli import RestoreRefused, RestoreUnverified, restore_from_command_line
    from kompany.state.backup import BackupIntegrityError, BackupUnderOtherKey
    from kompany.state.db_guard import DescriptorCheckFailed, GuardedFileOpened

    # Nothing may open the database before the raw copy and the lock: no engine here.
    import sys

    settings = KompanySettings.load(config)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    confirm = None
    if interactive:
        # Only a person at a terminal confirms; the sentence itself says what is confirmed and why.
        def confirm(sentence: str) -> str:
            console.print("[yellow]To go on, type this sentence exactly (it says what will be done):[/yellow]")
            console.print(sentence)
            return input("> ")

    if keep_current:
        from kompany.core.restore_cli import keep_current as keep

        try:
            kept = keep(settings.data_dir, confirm=confirm, interactive=interactive)
        except (FolderInUse, FolderBusy, RestoreRefused, DescriptorCheckFailed, GuardedFileOpened) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
        except Exception as exc:  # noqa: BLE001 -- one plain sentence, no traceback
            console.print(f"[red]Keeping the current data stopped with an error ({type(exc).__name__}: {exc}). "
                          "Run `kompany doctor` to see whether the mark of the restore is still there.[/red]")
            raise typer.Exit(1) from exc
        if as_json:
            _emit_json(kept)
            return
        console.print(Panel(f"Kept the database after restore {kept['restore_id']}.\n"
                            f"Its state is also in backup {kept['safety_backup_id']} (never removed automatically)."
                            + (f"\n{kept['unopened_note']}" if kept.get("unopened_note") else ""),
                            title="Restore"))
        return
    if not backup_id:
        console.print("[red]Name the backup to restore (see `kompany backups`).[/red]")
        raise typer.Exit(1)
    try:
        result = restore_from_command_line(settings.data_dir, backup_id, interactive=interactive,
                                           after_failed_restore=after_failed_restore, confirm=confirm)
    except (FileNotFoundError, FolderInUse, FolderBusy, BackupIntegrityError, BackupUnderOtherKey,
            RestoreRefused, RestoreUnverified, DescriptorCheckFailed, GuardedFileOpened) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    except Exception as exc:  # noqa: BLE001 -- one plain sentence, no traceback
        from kompany.core.engine_parts.ops import RestoreNotDone

        if isinstance(exc, RestoreNotDone):
            console.print(f"[red]{exc}[/red]")  # it says that the data is unchanged and names the extra backup
        else:
            # Everything after the commit is reported inside the answer, so an error here came before it.
            console.print(f"[red]The restore did not happen ({type(exc).__name__}: {exc}); your data is unchanged."
                          "[/red]")
        raise typer.Exit(1) from exc
    result["note"] = RESTORE_RESTART_NOTE
    if as_json:
        _emit_json(result)
        return
    lines = [f"Restored: {result['id']}"]
    if result.get("auto_pre_restore_id"):
        lines.append(f"Automatic backup made before: {result['auto_pre_restore_id']}")
    if result.get("safety_raw_copy"):
        lines.append("The database did not pass its own check, so no checked backup of it was possible; its files "
                     f"as they were are kept in {result['safety_raw_copy']}")
    if result.get("safety_backup_id"):
        lines.append(f"The database as it was before this rescue is kept in backup {result['safety_backup_id']}")
    from kompany.core.restore_cli import unopened_text

    for label, key in (("In the database as it was", "safety_unopened_credentials"),
                       ("In the backup written back", "backup_unopened_credentials"),
                       ("In the restored database", "unopened_credentials")):
        if result.get(key):
            lines.append(f"{label}, {unopened_text(result[key])}")
    if result.get("raw_copy"):
        lines.append(f"Files as they were before: {result['raw_copy']}")
    if result.get("changed_protected_settings") is not None:
        lines.append(result["protected_note"])
    if not result.get("checkpoint", {}).get("complete", False):
        lines.append("The checkpoint did not finish; SQLite completes it the next time it opens the database.")
    if result["other_programs"].get("note"):
        lines.append(result["other_programs"]["note"])
    lines.append(result["note"])
    if result.get("after_restore_error"):
        lines.append(result["after_restore_error"])
        console.print(Panel("\n".join(lines), title="Restore (restored, but not fully checked)"))
        raise typer.Exit(2)
    console.print(Panel("\n".join(lines), title="Restore"))


