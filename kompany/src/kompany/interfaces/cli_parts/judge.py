"""``kompany judge`` — run a metered external judgment call (issue #95)."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.panel import Panel
from rich.table import Table

from kompany.interfaces.cli_parts.common import (
    _emit_json,
    _get_engine,
    app,
    console,
)


def _load_json_file(path: str, *, allow_text: bool = False):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if allow_text:
            return text
        raise ValueError(f"{path}: invalid JSON: {exc.msg}") from exc


@app.command()
def judge(
    project: str = typer.Option(..., "--project", "-p", help="Project id the call is attributed to"),
    questions: str = typer.Option(
        ..., "--questions", help="Path to a JSON object of typed questions"
    ),
    state: str = typer.Option(
        ..., "--state", help="Path to the JSON state (or plain text)"
    ),
    task_id: str = typer.Option(None, "--task-id", help="Optional task id for attribution"),
    provider: str = typer.Option("typesafe", "--provider", help="Judgment provider id"),
    model: str = typer.Option("jev-latest", "--model", help="Provider model"),
    cap_usd: float = typer.Option(
        None,
        "--cap-usd",
        help="Set this project's judgment budget cap (USD) before calling",
    ),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Run a metered external judgment call and book its actual cost.

    ``--questions`` is a JSON object keyed by question id; each question has
    ``type`` (choice / score / noul), ``instructions`` and ``criteria``.
    Calls above the project's cap park as an approval card instead of running.
    """
    engine = _get_engine(config)
    try:
        qdata = _load_json_file(questions)
        if not isinstance(qdata, dict):
            raise ValueError("--questions must be a JSON object keyed by question id")
        sdata = _load_json_file(state, allow_text=True)
        if cap_usd is not None:
            from kompany.core.external_judgment import set_project_judgment_cap

            set_project_judgment_cap(engine, project, cap_usd)
        from kompany.core.external_judgment import run_judgment

        result = run_judgment(
            engine,
            project,
            qdata,
            sdata,
            task_id=task_id or None,
            provider=provider,
            model=model,
            requested_by="cli",
        )
    except Exception as exc:  # noqa: BLE001 — surface the failure, exit 1
        if as_json:
            _emit_json({"ok": False, "status": "failed", "detail": str(exc)})
        else:
            console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1) from exc

    if as_json:
        _emit_json(result)
        if not result.get("ok"):
            raise typer.Exit(1)
        return

    if not result.get("ok"):
        console.print(f"[red]✗ Judgment failed: {result.get('detail', '')}[/red]")
        raise typer.Exit(1)

    if result.get("status") == "pending_approval":
        console.print(
            Panel(
                f"Over the project cap — parked for approval {result['approval_id']}\n"
                f"Estimated cost: ${result['estimated_cost_usd']:.6f} "
                f"(cap ${result['cap_usd']:.6f})\n"
                f"Approve with: kompany approve {result['approval_id']}",
                title="Judgment pending approval",
            )
        )
        return

    table = Table(title=f"Judgment — {result['provider']} / {result['model']}")
    table.add_column("Question")
    table.add_column("Type")
    table.add_column("Answer")
    table.add_column("Probabilities")
    table.add_column("Confidence")
    for key, answer in (result.get("answers") or {}).items():
        probabilities = ", ".join(
            f"{name}={value:.3f}"
            for name, value in (answer.get("probabilities") or {}).items()
        )
        confidence = answer.get("confidence")
        table.add_row(
            key,
            str(answer.get("type", "")),
            str(answer.get("value")),
            probabilities or "—",
            "—" if confidence is None else f"{confidence:.3f}",
        )
    console.print(table)
    usage = result.get("usage") or {}
    console.print(
        f"Actual cost: ${result.get('cost_usd', 0.0):.6f} · "
        f"tokens in/out: {usage.get('input_tokens', 0)}/{usage.get('output_tokens', 0)} · "
        f"project: {result.get('project_id')}"
    )
