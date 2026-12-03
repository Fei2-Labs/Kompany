"""Recognize actionable runtime failures in structured tool observations."""

from __future__ import annotations

import json
import re

_MISSING_MODULE = re.compile(r"Error: Cannot find module '([\w@./-]+)'")


class RuntimeBlockers:
    """Stop on deterministic failures; give browser timeouts one more chance."""

    def __init__(self) -> None:
        self._timed_out: set[str] = set()

    def observe(self, tool: str, observation: str) -> str | None:
        try:
            envelope = json.loads(observation)
        except ValueError:
            return None
        result = envelope.get("result") if isinstance(envelope, dict) else None
        if not isinstance(result, dict):
            return None
        status = result.get("status")
        if status == "NOT_LOGGED_IN":
            return f"Sign in to the account used by {tool}, then retry this task."
        detail = result.get("detail")
        if status != "error" or not isinstance(detail, str):
            self._timed_out.discard(tool)
            return None
        missing = _MISSING_MODULE.search(detail)
        if missing:
            return (
                f"The server is missing a dependency ({missing[1]}) needed by {tool}. "
                "Have the team restore it before retrying."
            )
        if "browserType.connectOverCDP" not in detail or "timeout" not in detail.lower():
            self._timed_out.discard(tool)
            return None
        if tool not in self._timed_out:
            self._timed_out.add(tool)
            return None
        return (
            f"{tool} could not connect to its browser twice. "
            "Have the team check the browser connection before retrying."
        )
