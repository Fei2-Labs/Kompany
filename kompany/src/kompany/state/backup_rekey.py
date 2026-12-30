"""Local backups under an older vault key (design v10, section 5 step 4, section 9, table E8).

Used by the compromised flow (``core/vault_compromised.py``) to find every local
backup made under the leaked key and to re-encrypt or delete each one, and by
a restore of a backup made under a ``previous`` key (a converted copy; the
original is never changed).

A backup is any SQLite file in the data folder (sub-folders included, also
``backups/raw-*`` and ``backups/corrupt-*``) or in a folder given with
``--also`` that has a ``credential_vault`` table. The live database and the
restore work folder ``.kompany-restore/`` are skipped.

Keys are passed as text in memory only; they never go into a file name, an
error, a log line or the ``note`` callback. ``note`` receives sha256 values only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class BackupChanged(RuntimeError):
    """The backup is neither the noted old one nor the noted new one (or it is gone); nothing was changed."""


class BackupRekeyRefused(RuntimeError):
    """The backup cannot be converted (a row does not open, damaged file, a log next to it); nothing was changed."""


@dataclass
class BackupFile:
    path: Path
    fingerprint: str | None   # recorded in the backup (or its sidecar), else of the key that opens every row
    opened_by: str | None     # key id; None = no known key; "no-vault" = nothing stored


def find_backups(data_dir: Path, also: list[Path] = ()) -> list[BackupFile]:
    """Every local backup with a vault and the key that opens it; reads only."""
    raise NotImplementedError


def reencrypt_backup(path: Path, key_from: str, key_to: str, note: Callable[[dict], None]) -> dict:
    """Re-encrypt one backup in place; returns ``{"old_sha256", "new_sha256"}``.

    ``note`` is called with the same dict before the original is replaced.
    """
    raise NotImplementedError


def resume_reencrypt(path: Path, noted: dict) -> str:
    """After a cut-off: ``"again"`` | ``"checksum-only"`` | ``"done"``; raises :class:`BackupChanged`."""
    raise NotImplementedError


def delete_backup(path: Path) -> None:
    """Delete one backup, its sidecar and its log files (the caller has asked the person)."""
    raise NotImplementedError


def converted_copy(path: Path, key_from: str, key_to: str, folder: Path) -> Path:
    """A checked copy of the backup under ``key_to`` in ``folder``; the original is untouched."""
    raise NotImplementedError
