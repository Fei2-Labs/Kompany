"""``kompany timing`` commands: preview an imported Markdown timing table.

The preview opens the database through a read-only ``file:...?mode=ro`` URI
and never goes through :class:`kompany.state.database.Database`, which runs
migrations on open. It writes nothing: no rows and no tables.
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

timing_app = typer.Typer(
    name="timing",
    help="Task timing: preview imported timing tables.",
    no_args_is_help=True,
)
console = Console()


def _db_path(db: str | None) -> Path:
    if db:
        return Path(db).expanduser()
    from kompany.config.workspaces import resolve_data_dir

    return resolve_data_dir() / "kompany.db"


@timing_app.command("import")
def import_timing(
    file: str = typer.Argument(..., help="Path to the Markdown timing table"),
    db: str = typer.Option(
        None,
        "--db",
        help="Database path (default: kompany.db in the active data dir)",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--no-dry-run",
        help="Preview only; writes nothing (default)",
    ),
):
    """Preview a timing table against the rows already stored."""
    from kompany.core.timing_import import TimingImportError, preview_timing_file

    if not dry_run:
        console.print("[red]Writing is not enabled yet; run the preview with --dry-run.[/red]")
        raise typer.Exit(code=2)
    try:
        lines = preview_timing_file(file, _db_path(db))
    except TimingImportError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    for line in lines:
        console.print(line)
