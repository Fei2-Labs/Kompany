"""Rotating the vault key from the API, the SDK, MCP or a web page is refused (design v10 N1, R13 point 14).

Every such entrance gets the same answer: 403 (or an MCP error) with the
command to run, an audit row without any key, and nothing changed. The key
that was sent is never used, checked or repeated.
"""

from __future__ import annotations

ROTATION_COMMAND_TEXT = (
    "the vault key is rotated only on the command line, with every Kompany program stopped: "
    "`kompany vault rotate-key` (after a leak: `kompany vault rotate-key --compromised`). Nothing was changed"
)

#: The sentence the two web pages show where the rotation form used to be.
WEB_ROTATION_NOTE = (
    "The vault key is rotated only on the command line, with every Kompany program stopped: "
    "kompany vault rotate-key (after a leak: kompany vault rotate-key --compromised)."
)


def refuse_rotation(engine, actor, entrance: str) -> None:
    """Write the audit row and raise ``VaultKeyRotationRefused`` with the command; never returns."""
    raise NotImplementedError


def mcp_rotation_answer(engine, actor) -> dict:
    """The MCP tool's answer: ``{"error": ...}`` with the command (audited), no approval hint."""
    raise NotImplementedError
