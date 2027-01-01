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


def _record(engine, actor) -> None:
    from kompany.core.approval_identity import require_actor

    actor = require_actor(actor)
    engine.audit.record(
        "approval.refused",
        f"Refused vault key rotation from {actor.entrance}",
        detail={"action": "vault_key.rotate", **actor.record(), "reason": ROTATION_COMMAND_TEXT},
    )


def refuse_rotation(engine, actor, entrance: str = "") -> None:
    """Write the audit row and raise ``VaultKeyRotationRefused`` with the command; never returns.

    No approval is asked for first: no entrance may rotate, so "approve it"
    would send the person the wrong way. The key that was sent is not read.
    """
    from kompany.core.approval_identity import VaultKeyRotationRefused

    _record(engine, actor)
    raise VaultKeyRotationRefused(ROTATION_COMMAND_TEXT)


def mcp_rotation_answer(engine, actor) -> dict:
    """The MCP tool's answer: ``{"error": ...}`` with the command (audited), no approval hint."""
    _record(engine, actor)
    return {"error": f"refused: {ROTATION_COMMAND_TEXT}", "status": 403}
