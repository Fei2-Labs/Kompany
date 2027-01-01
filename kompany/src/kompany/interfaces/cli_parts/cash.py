"""Cash on hand commands (#213): explicit bank/cash balance.

Separate from the ledger balance, which is bookkeeping and never used as
the runway alert basis.
"""

from __future__ import annotations

from typing import Any

import typer

from kompany.interfaces.cli_parts.common import (
    _emit_json,
    _get_engine,
    app,
    console,
)

cash_app = typer.Typer(
    name="cash",
    help="Show or set cash on hand (bank/cash; separate from ledger balance).",
    no_args_is_help=True,
)
app.add_typer(cash_app, name="cash")


def _payload(engine: Any) -> dict[str, Any]:
    position = engine.get_cash_position()
    try:
        ledger_balance: float | None = engine.ledger.get_balance()
    except Exception:  # noqa: BLE001 — ledger read must not break cash reads
        ledger_balance = None
    return {
        "cash_balance": position.balance,
        "ledger_balance": ledger_balance,
        "cash_basis": position.basis,
        "cash_source": position.source,
        "cash_updated_at": position.updated_at,
    }


@cash_app.command("show")
def cash_show(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Show cash on hand, its basis, and the ledger balance."""
    payload = _payload(_get_engine(config))
    if as_json:
        _emit_json(payload)
        return
    if payload["cash_balance"] is None:
        cash_line = "unknown (run `kompany cash set <amount>`)"
    else:
        cash_line = f"{payload['cash_balance']:.2f}"
    console.print(f"Cash on hand: {cash_line} (basis: {payload['cash_basis']})")
    ledger_line = (
        "unknown"
        if payload["ledger_balance"] is None
        else f"{payload['ledger_balance']:.2f}"
    )
    console.print(f"Ledger balance: {ledger_line}")
    if payload.get("cash_source"):
        console.print(f"Source: {payload['cash_source']}")
    if payload.get("cash_updated_at"):
        console.print(f"Updated: {payload['cash_updated_at']}")


@cash_app.command("set")
def cash_set(
    amount: float = typer.Argument(..., help="Bank/cash on hand (negative allowed)."),
    source: str = typer.Option("manual", "--source", help="manual | bank | config"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Set explicit cash on hand used by the runway alert."""
    engine = _get_engine(config)
    try:
        engine.set_cash_balance(amount, source=source)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    payload = _payload(engine)
    if as_json:
        _emit_json(payload)
        return
    console.print(
        f"Cash on hand set to {payload['cash_balance']:.2f} "
        f"(basis: {payload['cash_basis']})"
    )


@cash_app.command("clear")
def cash_clear(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Clear cash on hand; the runway basis becomes unknown."""
    engine = _get_engine(config)
    engine.clear_cash_balance()
    payload = _payload(engine)
    if as_json:
        _emit_json(payload)
        return
    console.print("Cash on hand cleared (basis: unknown)")
