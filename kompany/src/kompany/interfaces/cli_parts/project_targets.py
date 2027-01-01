"""Per-project revenue target commands — ``kompany target-project ...``.

A project target is separate from the company target (``kompany target``)
and from a project's funding envelope (``target_amount`` / ``funded_amount``).
Writes go through the engine so they are audit-logged; the legacy commands
and status keys stay unchanged.
"""

from __future__ import annotations

import typer
from rich.table import Table

from kompany.interfaces.cli_parts.common import (
    app,
    console,
    _get_engine,
    _emit_json,
)
from kompany.state.project_targets import (
    ProjectRevenueScope,
    ProjectTarget,
    RevenueSourceRule,
)


project_target_app = typer.Typer(
    name="target-project",
    help="Set, show, list or delete per-project revenue targets.",
    no_args_is_help=True,
)
app.add_typer(project_target_app, name="target-project")


def _parse_source_list(raw: str | None, flag: str) -> list[str] | None:
    if raw is None:
        return None
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise typer.BadParameter(f"{flag} needs at least one ledger source value")
    return parts


def _fmt_progress(view: dict) -> str:
    return (
        f"{view['current_revenue']:.2f} / {view['amount']:.2f} "
        f"{view['currency']} ({view['progress_pct']:.1f}%)"
    )


def _fmt_scope(view: dict) -> str:
    scope = view["revenue_scope"]
    rules = scope["sources"]
    include = "all" if rules["include"] is None else ",".join(rules["include"])
    exclude = ",".join(rules["exclude"]) or "none"
    return f"{scope['kind']} · include={include} · exclude={exclude}"


def _fmt_period(view: dict) -> str:
    return f"{view['starts_at']} .. {view['deadline']} ({view['period_state']})"


@project_target_app.command("set")
def project_target_set(
    project_id: str = typer.Argument(..., help="Project ID the target belongs to"),
    name: str = typer.Option(..., "--name", help="Target name"),
    owner: str = typer.Option(..., "--owner", help="Owner accountable for the target"),
    amount: float = typer.Option(..., "--amount", help="Target amount (> 0)"),
    currency: str = typer.Option(
        ..., "--currency", help="Explicit 3-letter ISO currency code (no FX)"
    ),
    starts_at: str = typer.Option(
        ..., "--starts-at", help="Period start (ISO date/datetime, inclusive)"
    ),
    deadline: str = typer.Option(
        ..., "--deadline", help="Period end (ISO date/datetime, inclusive)"
    ),
    revenue_model: str = typer.Option(
        ..., "--revenue-model", help="Revenue definition model (only 'net_income')"
    ),
    all_sources: bool = typer.Option(
        False, "--all-sources", help="Count income from every ledger source"
    ),
    include_sources: str = typer.Option(
        None, "--include-sources", help="Comma-separated ledger sources to include"
    ),
    exclude_sources: str = typer.Option(
        None, "--exclude-sources", help="Comma-separated ledger sources to exclude"
    ),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Create or replace one project's revenue target."""
    if all_sources and include_sources is not None:
        raise typer.BadParameter("use either --all-sources or --include-sources")
    if not all_sources and include_sources is None:
        raise typer.BadParameter("pass --all-sources or --include-sources")
    include = None if all_sources else _parse_source_list(include_sources, "--include-sources")
    exclude = _parse_source_list(exclude_sources, "--exclude-sources") or []
    try:
        target = ProjectTarget(
            project_id=project_id,
            name=name,
            owner=owner,
            amount=amount,
            currency=currency,
            starts_at=starts_at,
            deadline=deadline,
            revenue_scope=ProjectRevenueScope(
                kind=revenue_model,
                sources=RevenueSourceRule(include=include, exclude=exclude),
            ),
        )
        view = _get_engine(config).set_project_target(target)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(view)
        return
    console.print(
        f"Set project target: {view['name']} ({view['project_id']})\n"
        f"Owner: {view['owner']}\n"
        f"Target: {_fmt_progress(view)}\n"
        f"Period: {_fmt_period(view)}\n"
        f"Revenue scope: {_fmt_scope(view)}"
    )


@project_target_app.command("list")
def project_target_list(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List every configured per-project target with its progress."""
    engine = _get_engine(config)
    views = engine.list_project_targets()
    if as_json:
        _emit_json(views)
        return
    if not views:
        console.print("No per-project targets (no_project_target).")
        return
    table = Table(title="Per-project Revenue Targets")
    table.add_column("Project", style="cyan")
    table.add_column("Target")
    table.add_column("Progress", style="green")
    table.add_column("Period")
    table.add_column("Owner")
    for view in views:
        table.add_row(
            f"{view['project_name']} ({view['project_id']})",
            f"{view['name']} · {view['amount']:.2f} {view['currency']}",
            _fmt_progress(view),
            _fmt_period(view),
            view["owner"],
        )
    console.print(table)


@project_target_app.command("show")
def project_target_show(
    project_id: str = typer.Argument(..., help="Project ID"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Show one project's revenue target and its progress."""
    view = _get_engine(config).get_project_target(project_id)
    if view is None:
        payload = {
            "project_id": project_id,
            "state": "no_project_target",
            "revenue_target": None,
        }
        if as_json:
            _emit_json(payload)
        else:
            console.print(
                f"No per-project target for project {project_id} (no_project_target)."
            )
        raise typer.Exit(1)
    if as_json:
        _emit_json(view)
        return
    console.print(
        f"Project target: {view['name']} ({view['project_name']} · {view['project_id']})\n"
        f"Owner: {view['owner']}\n"
        f"Progress: {_fmt_progress(view)}\n"
        f"Period: {_fmt_period(view)}\n"
        f"Revenue scope: {_fmt_scope(view)}"
    )


@project_target_app.command("delete")
def project_target_delete(
    project_id: str = typer.Argument(..., help="Project ID"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Remove one project's revenue target (idempotent)."""
    deleted = _get_engine(config).delete_project_target(project_id)
    payload = {"project_id": project_id, "deleted": deleted}
    if as_json:
        _emit_json(payload)
        return
    if deleted:
        console.print(f"Deleted per-project target for project {project_id}.")
    else:
        console.print(
            f"No per-project target for project {project_id} (nothing to delete)."
        )
