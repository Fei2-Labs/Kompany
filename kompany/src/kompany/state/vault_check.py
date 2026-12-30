"""Does a vault key open a database's vault? Checks that never reveal a key.

A backup's sidecar records the fingerprint of the vault key that was live
when the backup was made (an HMAC of a fixed text with the key). Before a
restore changes anything, the snapshot's vault rows are decrypted with the
live key; a snapshot without rows is compared by that fingerprint.
"""

from __future__ import annotations

import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken

_FINGERPRINT_TEXT = b"kompany vault key fingerprint v1"


def key_fingerprint(vault_key: str) -> str:
    """HMAC-SHA256 of a fixed text with the key: tells keys apart, never reveals one."""
    return hmac.new(vault_key.encode("utf-8"), _FINGERPRINT_TEXT, hashlib.sha256).hexdigest()


def _fernet(vault_key: str | None) -> Fernet | None:
    if not vault_key:
        return None
    try:
        return Fernet(vault_key.encode("utf-8"))
    except (ValueError, TypeError):
        return None


def vault_opens_with(db, vault_key: str | None, recorded_fingerprint: str | None = None) -> bool:
    """True when ``vault_key`` opens every vault row of ``db``.

    Without rows, a recorded fingerprint decides; without rows and without a
    fingerprint there is nothing encrypted to lose, which counts as opening.
    """
    rows = db.execute("SELECT ciphertext FROM credential_vault").fetchall()
    if rows:
        fernet = _fernet(vault_key)
        if fernet is None:
            return False
        try:
            for row in rows:
                fernet.decrypt(row["ciphertext"].encode("utf-8"))
        except (InvalidToken, ValueError, TypeError):
            return False
        return True
    if recorded_fingerprint:
        return bool(vault_key) and hmac.compare_digest(recorded_fingerprint, key_fingerprint(vault_key))
    return True
