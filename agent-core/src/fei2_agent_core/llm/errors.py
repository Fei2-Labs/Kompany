"""Provider error classification."""

from __future__ import annotations

_QUOTA_MARKERS = (
    "rate limit",
    "rate-limit",
    "quota",
    "insufficient-quota",
    "too many requests",
    "resource exhausted",
)


def is_quota_error(error: BaseException) -> bool:
    """Whether ``error`` is a rate-limit / quota-exhaustion failure.

    Provider-agnostic: SDK errors carry ``status_code`` (429), CLI providers only a
    message, so the check looks at both.
    """
    if getattr(error, "status_code", None) == 429:
        return True
    text = str(error).lower().replace("_", "-")
    return any(marker in text for marker in _QUOTA_MARKERS)
