"""``kompany review`` — standalone C-suite review of existing outward text.

Issue #94. Logic lives in ``core/standalone_review.py``; this module reads
the text (file or stdin), runs the review, and renders the persisted record.
Sibling of ``cli.py`` because that file is over the 500-line cap.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from kompany.interfaces.cli_parts.common import _emit_json, _get_engine, app

console = Console()


def _read_text(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    return Path(source).read_text(encoding="utf-8")


@app.command("review")
def review(
    source: str = typer.Argument(..., metavar="FILE", help="Text file to review, or - for stdin"),
    deliverable_class: str = typer.Option(
        ..., "--class", help="Deliverable class (published_content, external_communication, ...)"
    ),
    surface: str = typer.Option(..., "--surface", help="Where it will ship (x, medium, landing, ...)"),
    project: str = typer.Option(None, "--project", help="Attribute the review LLM cost to this project"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
    config: str = typer.Option(None, "--config", help="Path to config.yaml"),
):
    """Review existing outward text and persist the verdict record."""
    from kompany.core import standalone_review

    try:
        text = _read_text(source)
    except OSError as exc:
        console.print(f"[red]cannot read {source}: {exc}[/red]")
        raise typer.Exit(1) from exc
    try:
        record = standalone_review.review_text(
            _get_engine(config),
            text,
            deliverable_class,
            surface,
            project_id=project,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc

    if as_json:
        _emit_json(record)
        return

    verdict = record["verdict"]
    color = "green" if verdict == "PASS" else "yellow"
    console.print(Panel(
        f"Verdict: [{color}]{verdict}[/{color}]\n"
        f"Review ID: {record['id']}\n"
        f"Class: {record['deliverable_class']} · Surface: {record['surface']}\n"
        f"Roles: {', '.join(record['roles']) or '—'}\n"
        f"Cost: ${record['cost_usd']:.6f}\n"
        f"Content hash: {record['content_hash']}\n"
        f"Project: {record.get('project_id') or '—'}",
        title="C-suite review",
    ))
    rows = [
        (f["role"], f.get("verdict", ""), "; ".join(f.get("defects") or []))
        for f in record.get("findings") or []
    ]
    if rows:
        table = Table(title="Findings")
        table.add_column("Role", style="cyan")
        table.add_column("Verdict")
        table.add_column("Defects")
        for role, f_verdict, defects in rows:
            table.add_row(str(role), str(f_verdict), defects or "—")
        console.print(table)


__all__ = ["review"]
