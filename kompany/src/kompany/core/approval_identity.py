"""Who approves: the entrance a request came through, checked by the engine.

Every approval, GO for a waiting session, loosening of a tool policy and
change to login or chat settings carries an :class:`Actor`. Each interface
says truthfully which entrance it is (``cli``, ``api``, ``mcp``, ...); the
engine alone decides what that entrance may do (:func:`refusal`). There is
no default identity: a missing actor is a programming error, not the
founder.

The founder's name in the ledger (``approved_by='master'``, founder capital)
is a different thing and is not touched here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# The founder, as named in the ledger and in delegated records.
OWNER = "master"

DASHBOARD = "dashboard"  # board / web pages with the login cookie
DASHBOARD_LOCAL = "dashboard-local"  # local browser, no token configured
API = "api"  # REST with a Bearer header or ?token=
CLI = "cli"
MCP = "mcp"
SDK = "sdk"
TELEGRAM = "telegram"  # the engine's own Telegram channel
AUTO_APPROVE_POLICY = "auto_approve_policy"
SYSTEM = "system"

ENTRANCES = frozenset({
    DASHBOARD, DASHBOARD_LOCAL, API, CLI, MCP, SDK, TELEGRAM, AUTO_APPROVE_POLICY, SYSTEM,
})

# Names a delegate may not use: they would read as the founder.
_RESERVED_DELEGATES = frozenset({OWNER, "owner", "founder", "player", "system", "auto"})

APPROVE = "approve"
SESSION_GO = "session_go"
POLICY_LOOSEN = "policy_loosen"
PROTECTED_SETTING = "protected_setting"
EXECUTE_APPROVED = "execute_approved"

# Settings that decide who may log in or talk to the engine.
PROTECTED_CREDENTIALS = frozenset({
    "telegram_chat_id",
    "telegram_allowed_chat_ids",
    "web_dashboard_token",
    "mobile_remote_token",
})

MAX_OWNER_WORDS = 4000


class ApprovalRefused(PermissionError):
    """The entrance may not perform this action."""


@dataclass(frozen=True)
class Actor:
    """The entrance a request came through, plus a named delegate if any.

    ``delegate`` and ``owner_words`` together mean: this person acts for the
    founder on the founder's spoken word. Nothing is signed; it is a record.
    """

    entrance: str
    delegate: str | None = None
    owner_words: str | None = None
    chat_id: str | None = None

    def __post_init__(self) -> None:
        if self.entrance not in ENTRANCES:
            raise ValueError(f"unknown entrance {self.entrance!r}")
        if (self.delegate is None) != (self.owner_words is None):
            raise ValueError("a delegate needs the founder's words, and the words need a delegate")
        if self.delegate is not None:
            if self.entrance != CLI:
                raise ValueError("only the command line can name a delegate")
            name = self.delegate.strip().lower()
            if not name or not name.replace("-", "").replace("_", "").isalnum():
                raise ValueError("--as needs a role name such as cfo")
            if name in _RESERVED_DELEGATES:
                raise ValueError(f"--as {self.delegate!r} is not allowed; name the role that acts for the founder")
            words = (self.owner_words or "").strip()
            if not words:
                raise ValueError("the founder's words are empty")
            if len(words) > MAX_OWNER_WORDS:
                raise ValueError(f"the founder's words are longer than {MAX_OWNER_WORDS} characters")
            object.__setattr__(self, "delegate", name)
            object.__setattr__(self, "owner_words", words)

    @property
    def delegated(self) -> bool:
        return self.delegate is not None

    @property
    def recorded_as(self) -> str:
        """The value written to ``resolved_by``."""
        return self.delegate or self.entrance

    def record(self) -> dict[str, Any]:
        """The identity as stored in audit rows and delegated cards."""
        if self.delegated:
            return {
                "entrance": self.entrance,
                "by": self.delegate,
                "on_behalf_of": OWNER,
                "authorization": "verbal",
                "signed": False,
                "owner_words": self.owner_words,
            }
        out: dict[str, Any] = {"entrance": self.entrance}
        if self.chat_id:
            out["chat_id"] = self.chat_id
        return out


def require_actor(actor: Any) -> Actor:
    if not isinstance(actor, Actor):
        raise TypeError("an Actor is required; there is no default identity")
    return actor


def _allowed_chats(settings: Any) -> set[str]:
    raw = str(getattr(settings, "telegram_allowed_chat_ids", "") or "")
    return {c.strip() for c in raw.split(",") if c.strip()}


def refusal(actor: Actor, action: str, *, action_type: str | None = None, settings: Any = None) -> str | None:
    """Why ``actor`` may not do ``action``; ``None`` when it may."""
    entrance = actor.entrance
    if action == APPROVE:
        if entrance == AUTO_APPROVE_POLICY:
            return None if action_type == "tool_action" else "automatic approval only covers tool actions"
        if entrance == SYSTEM:
            return None if action_type == "system_alert" else "the system only resolves system alerts"
        if entrance in (MCP, SDK):
            return f"{entrance} callers cannot approve cards"
        if entrance == API:
            return "a token caller cannot approve cards; log in to the dashboard"
        if entrance == CLI and not actor.delegated:
            return (
                "the command line cannot approve on its own; approve in the dashboard, "
                "or name who acts for the founder with --as <role> --owner-words-file <file>"
            )
        return None
    if action == SESSION_GO:
        if entrance == TELEGRAM:
            if actor.chat_id and actor.chat_id in _allowed_chats(settings):
                return None
            return "this Telegram chat may not continue a waiting session"
        if entrance in (MCP, SDK, AUTO_APPROVE_POLICY, SYSTEM):
            return f"{entrance} callers cannot continue a waiting session"
        if entrance == API:
            return "a token caller cannot continue a waiting session; log in to the dashboard"
        return None
    if action == POLICY_LOOSEN:
        if entrance in (MCP, SDK, TELEGRAM, AUTO_APPROVE_POLICY, SYSTEM):
            return f"{entrance} callers cannot loosen a tool policy"
        if entrance == API:
            return "a token caller cannot loosen a tool policy; log in to the dashboard"
        return None
    if action == PROTECTED_SETTING:
        if entrance in (MCP, AUTO_APPROVE_POLICY, SYSTEM, TELEGRAM):
            return f"{entrance} callers cannot change login, chat or vault settings"
        return None
    if action == EXECUTE_APPROVED:
        if entrance in (MCP, AUTO_APPROVE_POLICY, SYSTEM, TELEGRAM):
            return f"{entrance} callers cannot execute an approved card"
        return None
    raise ValueError(f"unknown action {action!r}")


def resolver_label(resolved_by: str | None, payload: dict | None) -> str | None:
    """How a resolved card names who resolved it, for pages and the CLI."""
    if not resolved_by:
        return None
    identity = (payload or {}).get("approval_identity") or {}
    if identity.get("on_behalf_of") == OWNER and identity.get("by") == resolved_by:
        state = "signed" if identity.get("signed") else "unsigned"
        return f"{resolved_by} for the founder ({identity.get('authorization', 'verbal')}, {state})"
    if resolved_by == DASHBOARD_LOCAL:
        return "approved locally without login"
    if resolved_by == DASHBOARD:
        return "dashboard login"
    return resolved_by


def execution_state(payload: dict | None) -> str | None:
    """What happened to the one allowed execution of an approved card."""
    payload = payload or {}
    if not payload.get("execution_claimed_at"):
        return None
    outcome = (payload.get("execution_outcome") or {}).get("status")
    if outcome == "completed":
        return "executed once; file a new card to run it again"
    if outcome == "failed":
        return "execution failed; it will not run again on its own, file a new card"
    return "execution started and has no result; it will not run again on its own, file a new card"


__all__ = [
    "API", "APPROVE", "AUTO_APPROVE_POLICY", "Actor", "ApprovalRefused", "CLI", "DASHBOARD",
    "DASHBOARD_LOCAL", "ENTRANCES", "EXECUTE_APPROVED", "MCP", "OWNER", "POLICY_LOOSEN",
    "PROTECTED_CREDENTIALS", "PROTECTED_SETTING", "SDK", "SESSION_GO", "SYSTEM", "TELEGRAM",
    "execution_state", "refusal", "require_actor", "resolver_label",
]
