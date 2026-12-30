"""``kompany vault retire-key <id>``: withdraw a key for good (design v10 sections 11 and 5 step 6).

The key itself is deleted from the ring; only its fingerprint and the time
stay, and it is never used again from any source. Kompany never retires a
key on its own; a person types the id.

A ``previous`` key (R11): no local backup found (the data folder, its
``backups/`` and every ``--also`` folder) may still use it; the person is
told that places Kompany cannot see (remote backups, own copies) will never
open again if they use it.

A ``retiring`` (compromised) key, all four conditions of section 5 step 6:

1. every local backup found was re-encrypted or deleted, and the keychain
   does not hold the key (an unreadable keychain refuses, CISO 6.3 point 4);
2. with the folder alone (lock file and SQLite's exclusive lock, held until
   the ring is written) every stored credential opens with the current key;
3. no program from before the new key file: the computer was restarted
   since, or no Kompany process is older than it (an unknown start time
   refuses) and a person copies the sentence naming what was restarted;
4. ``KOMPANY_VAULT_KEY`` here is not the compromised key, and a person
   confirms the 0.1.40 start settings do not set it either.

Any condition not met: refused with the list, nothing changed, the key stays
``retiring`` and nothing says "finished". Audit rows hold ids only.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from kompany.state import vault_keyring as kr

RESTARTED_SENTENCE = ("I restarted the daemon, the remote read-only service, the desktop app, every scheduled "
                      "task and every script that uses the SDK")
ENVIRONMENT_SENTENCE = "no start settings of Kompany 0.1.40 set KOMPANY_VAULT_KEY to the compromised key"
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


def _backups_using(data_dir: Path, also: list[Path], kid: str) -> list[str]:
    return [str(b.path) for b in _find_backups(data_dir, also) if b.opened_by == kid]


def key_file_replaced_at(data_dir: Path) -> float | None:
    """When ``.vault-master.key`` got the present key: noted by the compromised flow, else the file's time."""
    from kompany.core.vault_rotate import read_progress

    progress = read_progress(data_dir) or {}
    noted = progress.get("key_file_replaced_at")
    if isinstance(noted, (int, float)):
        return float(noted)
    try:
        return kr.key_file_path(data_dir).stat().st_mtime
    except OSError:
        return None


def _older_programs(data_dir: Path) -> tuple[bool, list[str]]:
    """``(restarted, problems)`` for condition 3."""
    from kompany.core.process_age import boot_time, kompany_processes_started_before

    when = key_file_replaced_at(data_dir)
    if when is None:
        return False, ["it cannot be told when the key file was replaced"]
    booted = boot_time()
    if booted is not None and booted > when:
        return True, []
    older = kompany_processes_started_before(when)
    if older is None:
        return False, ["the start times of the running programs cannot be read, so a Kompany program from before "
                       "the rotation cannot be ruled out. Restart the computer (recommended), then try again"]
    if older:
        return False, ["Kompany programs started before the rotation still run: "
                       + ", ".join(f"{cmd} (process {pid})" for pid, cmd in older)
                       + ". Restart the computer (recommended), or stop and start each of them, then try again"]
    return False, []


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
        _finish_compromised_progress(data_dir, fp)
        return [f"key {kid} is already retired"]
    if status == "current":
        raise _refused(f"key {kid} is the current key and cannot be retired; nothing was changed")
    using = _backups_using(data_dir, also, kid)
    if using:
        raise _refused(f"key {kid} is still used by these backups: {', '.join(using)}. "
                       + ("Re-encrypt or delete them with `kompany vault rotate-key --compromised --resume`"
                          if status == "retiring" else "Delete them, or keep the key")
                       + ". Nothing was changed")
    texts: list[str] = []
    restarted = False
    if status == "retiring":
        from kompany.core.keychain_cleanup import keychain_holds

        key = entry["key"]
        problems = []
        held = keychain_holds(key)
        if held == "yes":
            problems.append("the keychain still holds it (run `kompany vault rotate-key --compromised --resume`)")
        elif held == "unknown":
            problems.append("the keychain cannot be read, so it is not known whether it still holds it")
        if os.environ.get("KOMPANY_VAULT_KEY", "").strip() == key:
            problems.append("KOMPANY_VAULT_KEY of this program is set to it; remove it from the start settings")
        restarted, older = _older_programs(data_dir)
        problems += older
        if problems:
            raise _refused(f"the compromised key {kid} is not retired, it stays retiring: " + "; ".join(problems)
                           + ". Nothing was changed")
        if not restarted:
            _ask_exact(ask, "The computer was not restarted since the rotation. Every Kompany program has to be "
                       "started again: the daemon, the remote read-only service, the desktop app, scheduled "
                       "tasks and scripts that use the SDK (with systemd, restarting all Kompany services counts).",
                       RESTARTED_SENTENCE, "the restart of every Kompany program")
        _ask_exact(ask, "Kompany sees only its own environment. Check the start settings of every Kompany 0.1.40 "
                   "program.", ENVIRONMENT_SENTENCE, "the start settings")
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
        if status == "retiring":
            _all_rows_open(conn, current["key"])
        using = _backups_using(data_dir, also, kid)
        if using:
            raise _refused(f"key {kid} is still used by these backups: {', '.join(using)}. Nothing was changed")
        entry.pop("key", None)
        entry["status"] = "retired"
        entry["retired_at"] = kr.now()
        kr.save_keyring(data_dir, ring)
        _audit(conn, "credential_vault.key_retired", "A vault key was retired and deleted",
               {"id": kid, "was": status, "current": kr.key_id(key_fingerprint(current["key"])),
                "restarted": restarted if status == "retiring" else None})
    if status == "retiring":
        _finish_compromised_progress(data_dir, fp)
        texts.append(f"the compromised key {kid} is retired and deleted from the key ring; the compromised rotation "
                     "is finished")
    else:
        texts.append(f"key {kid} is retired and deleted from the key ring")
    texts.append(f"Note: {UNSEEN_WARNING}")
    return texts


def _all_rows_open(conn, current_key: str) -> None:
    from kompany.core.vault_start import _opens, _rows

    rows = _rows(conn)
    mixed = [name for name, token in rows if not _opens(current_key, token)]
    if mixed:
        raise _refused("these stored credentials do not open with the current key: " + ", ".join(mixed)
                       + ". Stop every Kompany program and start Kompany once (rows under another key of the ring "
                       "are changed to the current key then); set the ones no key opens again with "
                       "`kompany credential-set <name>`. The compromised key stays retiring; nothing was changed")


def _finish_compromised_progress(data_dir: Path, fp: str) -> None:
    """The compromised flow's progress file goes once its key is retired (kept until then, section 6)."""
    from kompany.core.vault_rotate import progress_path, read_progress

    progress = read_progress(data_dir) or {}
    if progress.get("flow") == "compromised" and progress.get("from") == fp:
        progress_path(data_dir).unlink(missing_ok=True)
