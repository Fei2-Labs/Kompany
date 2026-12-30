"""Does a vault key open a database's vault? Checks that never reveal a key.

A backup's sidecar records the fingerprint of the vault key that was live
when the backup was made (an HMAC of a fixed text with the key). Before a
restore or an import changes anything, every vault row of the incoming
database is decrypted with the key that will be used afterwards; a database
without rows is compared by that fingerprint.

:func:`check_vault` tells apart: every row opens, no row opens (made under
another key), and some rows do not (damaged or mixed: named, never their
values). It copes with every value SQLite can hold (text, blob, number,
NULL).
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken

_FINGERPRINT_TEXT = b"kompany vault key fingerprint v1"

ALL_OPEN = "all_open"
NONE_OPEN = "none_open"
SOME_DO_NOT = "some_do_not"
EMPTY = "empty"
EMPTY_OTHER_FINGERPRINT = "empty_other_fingerprint"


def key_fingerprint(vault_key: str) -> str:
    """HMAC-SHA256 of a fixed text with the key: tells keys apart, never reveals one."""
    return hmac.new(vault_key.encode("utf-8"), _FINGERPRINT_TEXT, hashlib.sha256).hexdigest()


def _fernet(vault_key: str | None) -> Fernet | None:
    if not vault_key:
        return None
    try:
        return Fernet(str(vault_key).encode("utf-8"))
    except (ValueError, TypeError):
        return None


def _as_token(value) -> bytes | None:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return None  # a number or NULL is never a stored credential


@dataclass
class VaultCheck:
    status: str
    rows: int = 0
    not_opening: list[str] = field(default_factory=list)

    @property
    def opens(self) -> bool:
        return self.status in (ALL_OPEN, EMPTY)


def check_vault(conn, vault_key: str | None, recorded_fingerprint: str | None = None) -> VaultCheck:
    """Check every vault row of ``conn`` (a sqlite3 connection or a Database) with ``vault_key``."""
    rows = conn.execute("SELECT name, ciphertext FROM credential_vault").fetchall()
    if not rows:
        if recorded_fingerprint and not (vault_key and hmac.compare_digest(
                str(recorded_fingerprint), key_fingerprint(str(vault_key)))):
            return VaultCheck(EMPTY_OTHER_FINGERPRINT)
        return VaultCheck(EMPTY)
    fernet = _fernet(vault_key)
    bad: list[str] = []
    for row in rows:
        name, value = row[0], row[1]
        token = _as_token(value)
        try:
            if fernet is None or token is None:
                raise InvalidToken
            fernet.decrypt(token)
        except (InvalidToken, ValueError, TypeError):
            bad.append(str(name))
    if not bad:
        return VaultCheck(ALL_OPEN, len(rows))
    if len(bad) == len(rows):
        return VaultCheck(NONE_OPEN, len(rows), bad)
    return VaultCheck(SOME_DO_NOT, len(rows), sorted(bad))


def vault_opens_with(db, vault_key: str | None, recorded_fingerprint: str | None = None) -> bool:
    """True when every row opens (or there is nothing encrypted and no other fingerprint)."""
    return check_vault(db, vault_key, recorded_fingerprint).opens


def refusal_text(check: VaultCheck, *, what: str = "this backup", audited: bool = True) -> str:
    """The true sentence for a check that does not pass."""
    unchanged = ("Your data was not changed. The refusal was noted in the audit log." if audited
                 else "Nothing was changed.")
    if check.status == NONE_OPEN:
        return (f"{what} was made under another vault key: the live key opens none of its "
                f"{check.rows} stored credentials, so restoring it would make them unreadable. {unchanged} "
                "To restore it, stop Kompany, put the vault key that was live when it was made in place, "
                "start Kompany and try again")
    if check.status == SOME_DO_NOT:
        return (f"{what} is damaged or mixed: {len(check.not_opening)} of its {check.rows} stored credentials "
                f"do not open with the live key ({', '.join(check.not_opening)}), while the others do. It was "
                f"not simply made under another key. {unchanged} Use another backup, or remove or set those "
                "entries again after restoring a sound one")
    if check.status == EMPTY_OTHER_FINGERPRINT:
        return (f"{what} has no stored credentials, but it records the fingerprint of another vault key: it "
                f"was made while another key was live. {unchanged} To restore it, put that key in place first")
    return ""
