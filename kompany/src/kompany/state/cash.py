"""Explicit cash on hand (bank/cash balance), separate from the ledger.

The ledger's running ``balance_after`` is bookkeeping: it starts from company
capital, includes only the periods and channels that were booked, and can be
negative while the company still has cash in the bank. Runway alerts need the
bank/cash figure (#213), so it is stored explicitly here and never inferred
from the ledger.

Storage is one JSON row in ``company_config`` (``cash.position``), so no
schema migration is needed. When the row is missing or unreadable the cash
basis is ``unknown``.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from kompany.state.database import Database


CASH_BASIS_CASH = "cash"
CASH_BASIS_UNKNOWN = "unknown"
CASH_SOURCE_MANUAL = "manual"
CashSource = Literal["manual", "bank", "config"]
VALID_SOURCES = ("manual", "bank", "config")
_KEY = "cash.position"


class CashPosition(BaseModel):
    """Cash on hand snapshot. ``balance=None`` means the figure is unknown."""

    model_config = ConfigDict(extra="forbid")

    balance: float | None = None
    source: str | None = None
    updated_at: str | None = None

    @property
    def basis(self) -> str:
        return CASH_BASIS_CASH if self.balance is not None else CASH_BASIS_UNKNOWN


def _read(db: Database) -> CashPosition:
    row = db.execute(
        "SELECT value FROM company_config WHERE key = ?", (_KEY,)
    ).fetchone()
    if not row or not row["value"]:
        return CashPosition()
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return CashPosition()
    if not isinstance(data, dict):
        return CashPosition()
    raw_balance = data.get("balance")
    if raw_balance is None or isinstance(raw_balance, bool):
        return CashPosition()
    try:
        balance = float(raw_balance)
    except (TypeError, ValueError):
        return CashPosition()
    if not math.isfinite(balance):
        return CashPosition()
    source = data.get("source") if isinstance(data.get("source"), str) else None
    updated_at = data.get("updated_at") if isinstance(data.get("updated_at"), str) else None
    return CashPosition(balance=balance, source=source, updated_at=updated_at)


def get_cash_position(db: Database) -> CashPosition:
    """Return the explicit cash on hand (``balance=None`` when unset)."""
    return _read(db)


def set_cash_position(
    db: Database,
    balance: float,
    source: str = CASH_SOURCE_MANUAL,
) -> CashPosition:
    """Store an explicit cash balance. Negative values (overdraft) are valid."""
    if source not in VALID_SOURCES:
        raise ValueError(
            f"cash source must be one of {sorted(VALID_SOURCES)}, got {source!r}"
        )
    try:
        amount = float(balance)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"cash balance must be a number, got {balance!r}") from exc
    if not math.isfinite(amount):
        raise ValueError("cash balance must be a finite number")
    position = CashPosition(
        balance=amount,
        source=source,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    payload = json.dumps(
        {
            "balance": position.balance,
            "source": position.source,
            "updated_at": position.updated_at,
        }
    )
    db.execute(
        """INSERT INTO company_config (key, value, updated_at)
           VALUES (?, ?, datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             value = excluded.value,
             updated_at = datetime('now')""",
        (_KEY, payload),
    )
    db.commit()
    return position


def clear_cash_position(db: Database) -> CashPosition:
    """Drop the explicit cash row so the basis becomes ``unknown`` again."""
    db.execute("DELETE FROM company_config WHERE key = ?", (_KEY,))
    db.commit()
    return CashPosition()


def cash_fields(db: Database, ledger_balance: float | None) -> dict[str, Any]:
    """Shared cash fields: explicit cash plus the separate ledger balance."""
    pos = _read(db)
    return {
        "ledger_balance": ledger_balance,
        "cash_balance": pos.balance,
        "cash_basis": pos.basis,
        "cash_source": pos.source,
        "cash_updated_at": pos.updated_at,
    }


def status_fields(engine: Any, ledger_balance: float | None) -> dict[str, Any]:
    """Status-safe cash fields for the additive /status payload."""
    db = getattr(engine, "db", None)
    if db is None:
        return {
            "ledger_balance": ledger_balance,
            "cash_balance": None,
            "cash_basis": CASH_BASIS_UNKNOWN,
            "cash_source": None,
        }
    try:
        fields = cash_fields(db, ledger_balance)
    except Exception:  # noqa: BLE001 — advisory; never break /status
        fields = {
            "ledger_balance": ledger_balance,
            "cash_balance": None,
            "cash_basis": CASH_BASIS_UNKNOWN,
            "cash_source": None,
        }
    fields.pop("cash_updated_at", None)
    return fields


__all__ = [
    "CASH_BASIS_CASH",
    "CASH_BASIS_UNKNOWN",
    "CASH_SOURCE_MANUAL",
    "CashPosition",
    "CashSource",
    "cash_fields",
    "clear_cash_position",
    "get_cash_position",
    "set_cash_position",
    "status_fields",
]
