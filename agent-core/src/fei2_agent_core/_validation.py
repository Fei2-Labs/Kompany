"""Shared field validators. Private: not part of the public API."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal


def require_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def require_utc(value: object, name: str) -> None:
    """Datetimes are timezone-aware and in UTC (offset zero); naive values are rejected."""
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")


def require_amount(value: object, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite, non-negative Decimal")


def require_currency(value: object, name: str = "currency") -> None:
    if not (isinstance(value, str) and len(value) == 3 and value.isalpha() and value.isupper()):
        raise ValueError(f"{name} must be a 3-letter upper-case code such as 'USD'")
