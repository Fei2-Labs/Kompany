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
SESSIONS_END = "sessions_end"

# Settings that decide who may log in or talk to the engine.
PROTECTED_CREDENTIALS = frozenset({
    "telegram_bot_token",
    "telegram_chat_id",
    "telegram_allowed_chat_ids",
    "web_dashboard_token",
    "mobile_remote_token",
})

MAX_OWNER_WORDS = 4000

# Card types a local browser may approve when no dashboard token is set.
# Exact names; every other type, unknown or from a plugin, is refused.
# project_create only with a budget of exactly 0 (see refusal()).
LOCAL_APPROVABLE = frozenset({
    "system_alert",
    "glossary_review",
    "directive_execution",
    "delivery_approval",
    "override",
    "project_create",
})

LOGIN_STEPS = (
    "Set up a dashboard login first: "
    "1) create a token of at least 32 characters; "
    "2) put `web_dashboard_token: <token>` in config.yaml in this engine's data folder, "
    "readable only by your user (or run `kompany credential-set web_dashboard_token` "
    "for this data folder: it asks for the value without showing it); "
    "3) restart the engine or the app; "
    "4) log in once with the token."
)


FIRST_LOGIN_IN_TERMINAL = (
    "login, chat and vault settings cannot be changed here without a dashboard login; "
    "the first dashboard login is set up in the terminal or in config.yaml. " + LOGIN_STEPS
)


class ApprovalRefused(PermissionError):
    """The entrance may not perform this action."""


class EngineOutdated(ApprovalRefused):
    """A backup was restored after this engine object opened its database."""


class RestoreRunning(ApprovalRefused):
    """A restore of this data folder runs in the calling thread."""


class VaultKeyRotationRefused(ApprovalRefused):
    """The vault key cannot be rotated from here (for example it comes from the environment)."""


VAULT_KEY_FROM_ENVIRONMENT_TEXT = (
    "the vault key comes from KOMPANY_VAULT_KEY (or was handed to the engine directly), which "
    "Kompany cannot change; nothing was changed. To rotate it: stop the engine, save the current "
    "key in .vault-master.key in the data folder (readable only by your user), remove "
    "KOMPANY_VAULT_KEY, start the engine, rotate, and put the new key from that file into "
    "KOMPANY_VAULT_KEY again if you use it"
)


RESTORE_RUNNING_TEXT = (
    "a restore of this data folder is running in this same thread; opening an engine for it, "
    "changing login, chat or vault settings and a second restore are refused until it has finished"
)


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


LOCAL_NAMES = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})
_ANY_BIND = frozenset({"0.0.0.0", "::", "[::]"})


def _name_only(entry: str) -> str:
    entry = entry.strip().lower()
    if entry.startswith("["):
        return entry.split("]")[0] + "]"
    return entry.rsplit(":", 1)[0] if entry.count(":") == 1 else entry


def allowed_host_names(raw: str | None) -> tuple[frozenset[str], list[str]]:
    """Parse ``KOMPANY_ALLOWED_HOSTS``: exact names, any case, port removed.

    Wildcards, entries starting with a dot and empty entries are errors,
    never quietly skipped. Returns ``(names, errors)``.
    """
    names: set[str] = set()
    errors: list[str] = []
    text = (raw or "").strip()
    if not text:
        return frozenset(), errors
    for part in text.split(","):
        entry = part.strip()
        if not entry:
            errors.append("empty entry")
            continue
        if "*" in entry or "?" in entry:
            errors.append(f"wildcard entry {entry!r}")
            continue
        if entry.startswith("."):
            errors.append(f"entry starting with a dot {entry!r}")
            continue
        name = _name_only(entry)
        if not name or "/" in name or " " in name:
            errors.append(f"not a host name {entry!r}")
            continue
        names.add(name)
    return frozenset(names), errors


def local_approval_off_reason(environ: Any = None) -> str | None:
    """Why local approval without login is off on this process, if it is.

    Any of these turns it off: a non-local name in KOMPANY_ALLOWED_HOSTS,
    KOMPANY_ALLOW_OPEN_BIND=1, or a bind address that is not loopback.
    """
    import os

    env = os.environ if environ is None else environ
    names, errors = allowed_host_names(env.get("KOMPANY_ALLOWED_HOSTS", ""))
    if errors:
        return "KOMPANY_ALLOWED_HOSTS has errors"
    if any(name not in LOCAL_NAMES for name in names):
        return "KOMPANY_ALLOWED_HOSTS names a host other than this machine"
    if str(env.get("KOMPANY_ALLOW_OPEN_BIND", "")).strip() == "1":
        return "KOMPANY_ALLOW_OPEN_BIND is set"
    bind = str(env.get("KOMPANY_BIND_HOST", "")).strip().lower()
    if bind and (bind in _ANY_BIND or _name_only(bind) not in LOCAL_NAMES):
        return "the engine listens on an address other than this machine"
    return None


def _budget_is_zero(payload: dict | None) -> bool:
    raw = (payload or {}).get("budget")
    if raw is None:
        return True
    try:
        return float(raw) == 0.0
    except (TypeError, ValueError):
        return False


def _local_refusal(action: str, action_type: str | None, payload: dict | None, handled_types) -> str | None:
    """The rules for a local browser without login (no token configured)."""
    if action == PROTECTED_SETTING:
        return FIRST_LOGIN_IN_TERMINAL
    if action != APPROVE:
        return f"this needs a dashboard login. {LOGIN_STEPS}"
    if action_type not in LOCAL_APPROVABLE:
        return f"this card type cannot be approved without a dashboard login. {LOGIN_STEPS}"
    if action_type in handled_types:
        return f"a plugin handles this card type, so it needs a dashboard login. {LOGIN_STEPS}"
    if action_type == "project_create" and not _budget_is_zero(payload):
        return f"a project with a budget needs a dashboard login. {LOGIN_STEPS}"
    return None


def refusal(
    actor: Actor,
    action: str,
    *,
    action_type: str | None = None,
    settings: Any = None,
    payload: dict | None = None,
    handled_types: frozenset[str] | set[str] = frozenset(),
    approval_id: str | None = None,
) -> str | None:
    """Why ``actor`` may not do ``action``; ``None`` when it may."""
    entrance = actor.entrance
    if entrance == DASHBOARD_LOCAL:
        return _local_refusal(action, action_type, payload, handled_types)
    if action == APPROVE:
        if entrance == AUTO_APPROVE_POLICY:
            return None if action_type == "tool_action" else "automatic approval only covers tool actions"
        if entrance == SYSTEM:
            return None if action_type == "system_alert" else "the system only resolves system alerts"
        if entrance in (MCP, SDK):
            return f"{entrance} callers cannot approve cards"
        if entrance == TELEGRAM:
            return "cards are approved in the dashboard, not in Telegram"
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
        if entrance == CLI and not actor.delegated:
            return (
                "the command line cannot continue a waiting session on its own; use the dashboard, "
                "or name who acts for the founder with --as <role> --owner-words-file <file>"
            )
        return None
    if action == POLICY_LOOSEN:
        if entrance in (MCP, SDK, TELEGRAM, AUTO_APPROVE_POLICY, SYSTEM):
            return f"{entrance} callers cannot loosen a tool policy"
        if entrance == API:
            return "a token caller cannot loosen a tool policy; log in to the dashboard"
        if entrance == CLI and not actor.delegated:
            return (
                "the command line cannot loosen a tool policy on its own; use the dashboard, "
                "or name who acts for the founder with --as <role> --owner-words-file <file>"
            )
        return None
    if action == PROTECTED_SETTING:
        if entrance in (MCP, AUTO_APPROVE_POLICY, SYSTEM, TELEGRAM):
            return f"{entrance} callers cannot change login, chat or vault settings"
        if entrance == API:
            if not str(getattr(settings, "web_dashboard_token", "") or ""):
                return FIRST_LOGIN_IN_TERMINAL
            return ("a token caller cannot change login, chat or vault settings; "
                    "log in to the dashboard or use the terminal")
        if entrance == DASHBOARD and not str(getattr(settings, "web_dashboard_token", "") or ""):
            # The login can be gone between the route's check and the write.
            return FIRST_LOGIN_IN_TERMINAL
        return None  # dashboard with a login, the command line, the SDK in this process
    if action == SESSIONS_END:
        if entrance == DASHBOARD or (entrance == CLI and actor.delegated):
            return None
        if entrance == CLI:
            return ("the command line cannot log out everywhere on its own; use the dashboard, or name who "
                    "acts for the founder with --as <role> --owner-words-file <file>")
        return f"{entrance} callers cannot end all login sessions; use the dashboard login"
    if action == EXECUTE_APPROVED:
        if entrance == DASHBOARD:
            return None
        if entrance == CLI and actor.delegated:
            words = actor.owner_words or ""
            if not approval_id or approval_id.lower() not in words.lower():
                return (f"the founder's words must name the card {approval_id}; "
                        "write the founder's words for this start or release in the file")
            given = ((payload or {}).get("approval_identity") or {}).get("owner_words")
            if given and given.strip() == words.strip():
                return ("words given for the approval do not count for starting or releasing it; "
                        "write the founder's words for this start or release")
            return None
        if entrance == CLI:
            return ("the command line cannot start a packet or release a delivery on its own; use the dashboard, "
                    "or name who acts for the founder with --as <role> --owner-words-file <file> "
                    "(the words must name the card)")
        return (f"{entrance} callers cannot start an approved packet or release a delivery; "
                "use the dashboard login")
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
        return "approved locally without login; this cannot show who approved"
    if resolved_by == DASHBOARD:
        return "dashboard login"
    return resolved_by


# Outcome written for packets that ran, or began to run, before the run-once claim.
LEGACY_STARTED = "started or executed before the upgrade"


def execution_state(payload: dict | None) -> str | None:
    """What happened to the one allowed execution of an approved card."""
    payload = payload or {}
    if not payload.get("execution_claimed_at"):
        return None
    outcome = (payload.get("execution_outcome") or {}).get("status")
    if outcome == "completed":
        return "finished: it ran once; file a new card to run it again"
    if outcome == "failed":
        return ("failed: it ran once and stopped with an error; it will not run again on its own. "
                "Check the project before starting new work, then file a new card")
    if outcome == LEGACY_STARTED:
        return ("started or executed before the upgrade, look at the project first; "
                "it will not run again, file a new card to run it again")
    if outcome == "unknown":
        reason = (payload.get("execution_outcome") or {}).get("reason") or "the history cannot tell"
        return (f"unknown whether it ran ({reason}); it will not run on its own, "
                "look at the project first and give it a new approval to run it")
    return ("started and has no result yet: still running, or stopped before it finished. "
            "The claim stays and it will not run again; check the project before starting new work")


def release_state(payload: dict | None) -> str | None:
    """What happened to the one allowed release of a delivery card."""
    payload = payload or {}
    if payload.get("released_at"):
        return "released: the delivery was released once"
    if not payload.get("release_claimed_at"):
        return None
    if (payload.get("release_outcome") or {}).get("status") == "failed":
        return ("release failed: it stopped with an error and will not run again on its own; "
                "check the project before trying again")
    return ("release started and has no result yet: still running, or stopped before it finished. "
            "The claim stays; check the project before trying again")


__all__ = [
    "API", "APPROVE", "AUTO_APPROVE_POLICY", "Actor", "ApprovalRefused", "CLI", "DASHBOARD",
    "DASHBOARD_LOCAL", "ENTRANCES", "EXECUTE_APPROVED", "SESSIONS_END", "MCP", "OWNER", "POLICY_LOOSEN",
    "PROTECTED_CREDENTIALS", "PROTECTED_SETTING", "SDK", "SESSION_GO", "SYSTEM", "TELEGRAM",
    "EngineOutdated", "VaultKeyRotationRefused", "VAULT_KEY_FROM_ENVIRONMENT_TEXT", "FIRST_LOGIN_IN_TERMINAL", "RESTORE_RUNNING_TEXT", "RestoreRunning", "LOCAL_APPROVABLE", "LOGIN_STEPS", "allowed_host_names", "local_approval_off_reason", "LEGACY_STARTED", "execution_state", "release_state", "refusal", "require_actor", "resolver_label",
]
