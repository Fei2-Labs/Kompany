"""``kompany vault retire-key <id>``: withdraw a previous key for good (design v10 section 11, R11).

The key itself is deleted from the ring; only its fingerprint and the time
stay, and it is never used again from any source. Kompany never retires a
key on its own; a person types the id.

Only a ``previous`` key is retired here. No local backup found (the data
folder, its ``backups/`` and every ``--also`` folder) and no stored
credential of the live database may still use it; the person is told that
places Kompany cannot see (remote backups, own copies) will never open
again if they use it. The check runs again with the folder alone (lock file
and SQLite's exclusive lock, held until the ring is written).

A ``retiring`` (compromised) key is refused here: it is retired as the last
step of ``kompany vault rotate-key --compromised --resume``
(``core/vault_compromised.py``, design section 5 step 6), which first
finishes the earlier steps and checks backups, keychain and older programs.
Audit rows hold ids only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from kompany.state import vault_keyring as kr

UNSEEN_WARNING = ("places Kompany cannot see, such as remote backups and copies you made yourself, will never "
                  "open again if they use this key")


def _refused(text: str):
    from kompany.core.vault_admin import VaultCommandRefused

    return VaultCommandRefused(text)


def _find_backups(data_dir: Path, also: list[Path]):
    from kompany.state.backup_rekey import find_backups

    return find_backups(data_dir, list(also))


def _folder_alone(data_dir: Path):
    from kompany.core.vault_admin import folder_alone

    return folder_alone(data_dir)


def _audit(conn, event: str, text: str, detail: dict) -> None:
    from kompany.core.engine_parts.ops import _HeldConnection
    from kompany.state.audit import AuditLog

    AuditLog(_HeldConnection(conn)).record(event, text, detail=detail)


def _pick(ring: dict, wanted: str) -> dict:
    wanted = (wanted or "").strip().lower()
    if len(wanted) < 8:
        raise _refused("give the key id (8 characters, see `kompany vault status`); nothing was changed")
    found = [e for e in ring["keys"] if e["fingerprint"].lower().startswith(wanted)]
    if not found:
        raise _refused(f"there is no key {wanted} in the key ring (see `kompany vault status`); nothing was changed")
    if len(found) > 1:
        raise _refused(f"more than one key starts with {wanted}; give more characters. Nothing was changed")
    return found[0]


CONVERSION_MARK = ".rekey-"  # leftovers of an interrupted backup conversion (state/backup_rekey.py)


def _backups_using(data_dir: Path, also: list[Path], kid: str) -> list[str]:
    """Every backup that keeps the key alive, with the reason; empty = none.

    Not only backups opened by this key: a backup no known key opens (damaged
    or unknown), a mixed one (rows under more than one key), one without a
    fingerprint, and the leftover copies of an interrupted conversion may all
    still hold rows under it (review F9, F10; CISO 7.3 point 2).
    """
    found = _find_backups(data_dir, also)
    out = []
    for b in found:
        state = str(getattr(b, "state", "") or "")
        if b.opened_by == kid:
            out.append(f"{b.path} (uses it)")
        elif b.opened_by == "no-vault":
            continue
        elif b.opened_by is None or state in ("unknown", "not known"):
            out.append(f"{b.path} (no known key opens it; it may hold rows under this key)")
        elif state == "mixed" or getattr(b, "mixed", False):
            out.append(f"{b.path} (mixed: rows under more than one key)")
        elif b.fingerprint is None or state == "no-fingerprint":
            out.append(f"{b.path} (no fingerprint; which keys its rows need is not recorded)")
    folders = {Path(b.path).parent for b in found} | {Path(data_dir) / "backups"} | {Path(f) for f in also}
    leftovers = set()
    for folder in folders:
        if folder.is_dir():
            leftovers |= {p for p in folder.rglob(f"*{CONVERSION_MARK}*") if p.is_file()}
    out += [f"{p} (left over from an interrupted conversion)" for p in sorted(leftovers)]
    return out


def _ask_exact(ask: Callable[[str], str], prompt: str, expected: str, what: str) -> None:
    if (ask(f"{prompt}\nType exactly: {expected}") or "").strip() != expected:
        raise _refused(f"{what} was not confirmed; nothing was changed")


def retire_key(data_dir: Path, key_id: str, also: list[Path], ask: Callable[[str], str]) -> list[str]:
    """Retire the key with this id; returns the texts for the person, raises ``VaultCommandRefused``."""
    from kompany.state.vault_check import key_fingerprint

    data_dir = Path(data_dir)
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise _refused(f"{exc}. Nothing was changed") from exc
    if ring is None:
        raise _refused("this folder has no key ring; nothing was changed")
    entry = _pick(ring, key_id)
    fp, kid, status = entry["fingerprint"], kr.key_id(entry["fingerprint"]), entry["status"]
    if status == "retired":
        return [f"key {kid} is already retired"]
    if status == "current":
        raise _refused(f"key {kid} is the current key and cannot be retired; nothing was changed")
    if status == "retiring":
        raise _refused(f"key {kid} is the compromised key; it is retired as the last step of `kompany vault "
                       "rotate-key --compromised --resume`, which first finishes the earlier steps and checks the "
                       "backups, the keychain and older programs. Nothing was changed")
    using = _backups_using(data_dir, also, kid)
    if using:
        raise _refused(f"key {kid} may still be needed by these backups: {'; '.join(using)}. Re-encrypt or delete "
                       "them (or finish the interrupted conversion), or keep the key. Nothing was changed")
    _ask_exact(ask, f"Retiring key {kid} deletes it for good; {UNSEEN_WARNING}.", kid, "the key id")
    with _folder_alone(data_dir) as held_folder:
        conn = held_folder.conn
        ring = kr.load_keyring(data_dir)
        entry = kr.find(ring, fp)
        if entry is None or entry["status"] != status:
            raise _refused(f"key {kid} changed meanwhile; nothing was changed")
        current = kr.current(ring)
        if kr.db_fingerprint(conn) != current["fingerprint"]:
            raise _refused("the database does not use the current key of the ring; start Kompany once (it settles "
                           "that) and try again. Nothing was changed")
        _no_row_needs(conn, entry["key"], current["key"], kid)
        using = _backups_using(data_dir, also, kid)
        if using:
            raise _refused(f"key {kid} may still be needed by these backups: {'; '.join(using)}. Nothing was "
                           "changed")
        entry.pop("key", None)
        entry["status"] = "retired"
        entry["retired_at"] = kr.now()
        kr.save_keyring(data_dir, ring)
        _audit(conn, "credential_vault.key_retired", "A vault key was retired and deleted",
               {"id": kid, "was": status, "current": kr.key_id(key_fingerprint(current["key"]))})
    return [f"key {kid} is retired and deleted from the key ring", f"Note: {UNSEEN_WARNING}"]


def _no_row_needs(conn, key: str, current_key: str, kid: str) -> None:
    """A stored credential that opens with ``key`` and not with the current key would be lost (F4)."""
    from kompany.core.vault_start import _opens, _rows

    needs = [name for name, token in _rows(conn) if _opens(key, token) and not _opens(current_key, token)]
    if needs:
        raise _refused(f"these stored credentials are still encrypted with key {kid}: " + ", ".join(needs)
                       + ". Stop every Kompany program and start Kompany once (it changes them to the current key), "
                       "then try again. Nothing was changed")
