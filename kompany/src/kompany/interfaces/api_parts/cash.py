"""Explicit cash on hand endpoints (#213).

The ledger balance is bookkeeping; runway uses the explicit cash figure set
here (bank/cash on hand). Unset means the basis is ``unknown``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from kompany.interfaces.api_parts.deps import get_engine

router = APIRouter()


class CashBalanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    balance: float
    source: Literal["manual", "bank", "config"] = "manual"


def _cash_payload(engine: Any) -> dict[str, Any]:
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


@router.get("/cash")
def get_cash() -> dict[str, Any]:
    """Return explicit cash on hand, its basis, and the ledger balance."""
    return _cash_payload(get_engine())


@router.put("/cash")
def set_cash(req: CashBalanceRequest) -> dict[str, Any]:
    """Set explicit cash on hand (negative values allowed)."""
    try:
        get_engine().set_cash_balance(req.balance, source=req.source)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _cash_payload(get_engine())


@router.delete("/cash")
def clear_cash() -> dict[str, Any]:
    """Clear cash on hand so the runway basis is ``unknown`` again."""
    get_engine().clear_cash_balance()
    return _cash_payload(get_engine())
