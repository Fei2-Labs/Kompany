"""Encrypted credential vault backed by SQLite."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel

from kompany.state.database import Database

ALLOWED_CREDENTIALS = {
    "anthropic_api_key",
    "openai_api_key",
    "gemini_api_key",
    "glm_api_key",
    "kimi_api_key",
    "custom_api_key",
    "custom_base_url",
    "telegram_bot_token",
    "telegram_chat_id",
    "telegram_allowed_chat_ids",
    "mobile_remote_token",
    "web_dashboard_token",
    # One-button update (Stage C step 9): read-only GitHub token used ONLY
    # to download the private Pro release wheel. Core comes from the public
    # repo without any credential.
    "github_release_token",
    # Email integration (#5) — generic SMTP so it works with Gmail
    # app-passwords or any SMTP provider. Lets agents actually SEND
    # outreach instead of only drafting it.
    "smtp_host",
    "smtp_port",
    "smtp_user",
    "smtp_password",
    "smtp_from",
    # Resend (native API) — preferred over raw SMTP when present.
    "resend_api_key",
    "resend_from",
    # OAuth-subscription credentials (06-16-agentic-chat-engine P3).
    # The OpenAI Codex/ChatGPT PKCE token sink — a JSON blob holding
    # {access_token, refresh_token, expires_at, account_id}. Encrypted at
    # rest like every other vault row; never written to settings/env.
    "openai_oauth_tokens",
    # Pro integrations (Fei2-Labs/kompany-pro) — declared via each
    # integration's `required_credentials`. Core owns the vault
    # allowlist since it's the single security boundary for what may be
    # stored/read, even though the integration itself lives in Pro.
    "stripe_api_key",
    # Metered external judgment (issue #95): TypeSafe Jev API key used by
    # the ``judgment.judge`` tool. Never printed or written to logs.
    "typesafe_api_key",
}


class CredentialVaultError(RuntimeError):
    pass


class CredentialDoesNotOpen(CredentialVaultError):
    """A stored credential the current vault key does not open; only the feature that needs it fails."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"the stored credential {name} does not open with the current vault key; set it again with "
                         f"`kompany credential-set {name}`")


CLOSED_LOGIN_TEXT = (
    "the stored dashboard login cannot be opened with the current vault key, so the dashboard and the API are "
    "closed; neither the old token nor a token in config.yaml works. First run "
    "`kompany credential-set web_dashboard_token` (it asks for the new token and does not show it). Then restart "
    "Kompany: without that the running engine refuses the new token too. Then log in with the new token")


def closed_token() -> str:
    """Stands in for a stored login token that does not open.

    Random and never shown, so every route still asks for a token and none
    fits: a login that cannot be read must not turn into "no login needed".
    """
    import secrets

    return secrets.token_urlsafe(32)


KEY_CHANGED_ELSEWHERE_TEXT = (
    "the vault key was changed by another program or engine object after this one started; "
    "restart this program (or open the engine again) so it reads the new key"
)


class CredentialVaultEntry(BaseModel):
    name: str
    configured: bool = True
    updated_at: str | None = None


class CredentialVaultStore:
    """Encrypts credential values before writing them to SQLite."""

    def __init__(self, db: Database, vault_key: str = ""):
        self.db = db
        self.vault_key = vault_key

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode("utf-8")

    def list(self) -> list[CredentialVaultEntry]:
        # Return the FULL catalog of supported credentials, marking each
        # as configured=True when a row exists in the vault (with its
        # updated_at) and configured=False when it's allowed but not yet
        # stored. This lets the settings UI render an "add credential"
        # control for names the founder hasn't seeded yet (e.g. when
        # custom_api_key currently lives only in the systemd unit) without
        # a second endpoint — callers that only care about configured
        # rows filter on configured=True.
        rows = self.db.execute(
            """SELECT name, updated_at FROM credential_vault
               ORDER BY name"""
        ).fetchall()
        stored = {row["name"]: row["updated_at"] for row in rows}
        entries: list[CredentialVaultEntry] = []
        for name in sorted(ALLOWED_CREDENTIALS):
            if name in stored:
                entries.append(
                    CredentialVaultEntry(name=name, configured=True, updated_at=stored[name])
                )
            else:
                entries.append(CredentialVaultEntry(name=name, configured=False))
        return entries

    def set(self, name: str, value: str) -> CredentialVaultEntry:
        self._validate_name(name)
        ciphertext = self._fernet().encrypt(value.encode("utf-8")).decode("utf-8")
        now = datetime.now(UTC).isoformat()
        # Checked in the same transaction as the write: a value encrypted
        # under a key that was rotated away meanwhile would be unreadable.
        with self.db.write_transaction():
            self._refuse_if_key_changed()
            self.db.execute(
                """INSERT INTO credential_vault (name, ciphertext, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                     ciphertext = excluded.ciphertext,
                     updated_at = excluded.updated_at""",
                (name, ciphertext, now),
            )
        return CredentialVaultEntry(name=name, updated_at=now)

    def _refuse_if_key_changed(self) -> None:
        """Refuse when the database records a different key than this store's."""
        from kompany.state.vault_check import key_fingerprint
        from kompany.state.vault_keyring import db_fingerprint as stored_fingerprint

        fingerprint = stored_fingerprint(self.db)
        if fingerprint and self.vault_key and fingerprint != key_fingerprint(self.vault_key):
            raise CredentialVaultError(KEY_CHANGED_ELSEWHERE_TEXT)

    def get(self, name: str) -> str | None:
        self._validate_name(name)
        row = self.db.execute(
            """SELECT ciphertext FROM credential_vault
               WHERE name = ?""",
            (name,),
        ).fetchone()
        if row is None:
            return None
        try:
            return self._fernet().decrypt(row["ciphertext"].encode("utf-8")).decode("utf-8")
        except (InvalidToken, AttributeError, ValueError, TypeError) as exc:
            # A value that is not a text token (for example a BLOB) does not open either.
            raise CredentialDoesNotOpen(name) from exc

    def delete(self, name: str) -> dict[str, Any]:
        self._validate_name(name)
        cur = self.db.execute(
            "DELETE FROM credential_vault WHERE name = ?",
            (name,),
        )
        self.db.commit()
        return {"name": name, "deleted": cur.rowcount > 0}

    def rotate_key(self, new_vault_key: str) -> dict[str, Any]:
        """Re-encrypt every row and record the new key's fingerprint.

        Run it inside ``db.write_transaction()`` to make it part of a larger
        change; on its own it commits at the end.
        """
        from kompany.state.vault_keyring import write_db_fingerprint as store_fingerprint

        old_fernet = self._fernet()
        new_fernet = self._fernet_for_key(new_vault_key)
        self._refuse_if_key_changed()
        rows = self.db.execute(
            """SELECT name, ciphertext FROM credential_vault
               ORDER BY name"""
        ).fetchall()
        rotated = []
        try:
            for row in rows:
                plaintext = old_fernet.decrypt(row["ciphertext"].encode("utf-8"))
                rotated.append((
                    row["name"],
                    new_fernet.encrypt(plaintext).decode("utf-8"),
                ))
        except InvalidToken as exc:
            raise CredentialVaultError("credential vault key cannot decrypt stored value") from exc

        for name, ciphertext in rotated:
            self.db.execute(
                """UPDATE credential_vault
                   SET ciphertext = ?, updated_at = ?
                   WHERE name = ?""",
                (ciphertext, datetime.now(UTC).isoformat(), name),
            )
        store_fingerprint(self.db, new_vault_key)
        self.db.commit()
        self.vault_key = new_vault_key
        return {"rotated": len(rotated), "names": [name for name, _ in rotated]}

    def _fernet(self) -> Fernet:
        return self._fernet_for_key(self.vault_key)

    @staticmethod
    def _fernet_for_key(vault_key: str) -> Fernet:
        if not vault_key:
            raise CredentialVaultError("KOMPANY_VAULT_KEY is required for credential vault access")
        try:
            return Fernet(vault_key.encode("utf-8"))
        except ValueError as exc:
            raise CredentialVaultError("KOMPANY_VAULT_KEY is invalid") from exc

    @staticmethod
    def _validate_name(name: str) -> None:
        if name not in ALLOWED_CREDENTIALS:
            raise CredentialVaultError(f"credential '{name}' is not supported")
