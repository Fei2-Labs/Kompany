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

from dataclasses import dataclass, field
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
NEEDS_A_PERSON = ("no-known-key", "unknown", "not known", "damaged", "mixed", "no-fingerprint")


@dataclass
class BackupCheck:
    """What keeps a key alive before it is retired (CISO 7.3 supplement, review F8 to F10).

    ``hard``: refused, nothing to confirm (a backup opened by the key, a
    leftover copy of an interrupted conversion or restore check).
    ``to_confirm``: backups that may hold rows under the key (no known key
    opens them, damaged, mixed, no fingerprint); each must be deleted or
    confirmed in writing by a person, and the choice goes into the audit.
    ``other_folders``: other data folders that still use the key; an
    ordinary retirement refuses, the compromised one says it plainly.
    """

    hard: list[str] = field(default_factory=list)
    to_confirm: list[str] = field(default_factory=list)
    other_folders: list[str] = field(default_factory=list)
    unseen: list[str] = field(default_factory=list)  # backup places that could not be read (not offered for delete)
    reasons: dict[str, str] = field(default_factory=dict)


def _state_of(b) -> str:
    """The state of a found backup: B3's ``state``/``kind`` when given, else read from ``opened_by``/``fingerprint``."""
    state = str(getattr(b, "state", "") or "")
    if getattr(b, "mixed", False):
        return "mixed"
    if state:
        return state
    if b.opened_by is None:
        return "no-known-key"
    if b.fingerprint is None and b.opened_by != "no-vault":
        return "no-fingerprint"
    return "ok"


def _folder_use_reasons(folder: Path, key: str, fp: str,
                        known_keys: list[str] | tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    """``(reasons it uses the key, reasons it could not be checked)`` for one data folder."""
    import sqlite3

    from kompany.core.keychain_cleanup import _opens_all, _read_database

    why: list[str] = []
    not_checked: list[str] = []
    file_key = None
    try:
        file_key = kr.read_key_file(folder)
        if file_key == key:
            why.append("its key file")
    except OSError as exc:
        not_checked.append(f"its key file cannot be read ({type(exc).__name__})")
    ring = None
    try:
        ring = kr.load_keyring(folder)
        e = kr.find(ring, fp) if ring else None
        if e is not None and e["status"] != "retired":
            why.append(f"its key ring ({e['status']})")
    except kr.KeyringError as exc:
        not_checked.append(f"its key ring cannot be read ({exc})")
    db = folder / "kompany.db"
    if db.exists():
        try:
            db_fp, rows = _read_database(db)
            if not rows:
                if db_fp == fp:
                    why.append("its database")
            else:
                # B3-1: rows decide; the recorded fingerprint is only a hint when nothing is stored.
                # A mixed or unproved set of rows counts as may-use: no single known key opens all.
                candidates = [key, *known_keys]
                if file_key and kr.is_valid_key(file_key):
                    candidates.append(file_key)
                if ring:
                    candidates.extend(e["key"] for e in kr.usable(ring))
                if _opens_all(key, rows) or not any(_opens_all(k, rows) for k in dict.fromkeys(candidates)):
                    why.append("its database")
        except sqlite3.Error as exc:
            not_checked.append(f"its database cannot be read ({type(exc).__name__})")
    return why, not_checked


def _other_folders_using(data_dir: Path, key: str, fp: str, extra: list[Path] | tuple[Path, ...] = (),
                         proved: list[Path] | tuple[Path, ...] = ()) -> list[str]:
    """Other data folders (registered, the default one, ``extra``) that use this key or could not be checked.

    A folder given as ``other-data-folder`` by the backup search is only refused
    when it really uses the key; one that cannot be checked is named too
    (CISO 7.3, B3-6). Each folder appears once.
    """
    from kompany.core.keychain_cleanup import checked_folders

    here = Path(data_dir).resolve()

    def norm(folder: Path) -> Path:
        folder = Path(folder)
        return folder.resolve() if folder.exists() else folder

    proved_keys = {norm(Path(f)) for f in proved}
    entries: dict[Path, tuple[Path, list[str]]] = {}

    def add(folder: Path, reason: str) -> None:
        k = norm(folder)
        if k == here:
            return
        if k not in entries:
            entries[k] = (Path(folder), [])
        if reason not in entries[k][1]:
            entries[k][1].append(reason)

    folders, problems = checked_folders(data_dir)
    extra_dirs = [Path(f) for f in extra]
    for folder, why in problems:
        add(folder, f"could not be checked: {why}")
    for folder in extra_dirs:
        if not folder.exists():
            add(folder, "could not be checked: the folder is not there (not mounted?)")
    known_keys: list[str] = []
    try:
        main_ring = kr.load_keyring(Path(data_dir))
    except kr.KeyringError:
        main_ring = None
    if main_ring:
        known_keys = [e["key"] for e in kr.usable(main_ring)]
    for folder in list(folders) + extra_dirs + [Path(f) for f in proved]:
        folder = Path(folder)
        if not folder.exists() or folder.resolve() == here:
            continue
        why, not_checked = _folder_use_reasons(folder, key, fp, known_keys)
        if norm(folder) in proved_keys and "uses it" not in why:
            why.append("uses it")
        for r in why:
            add(folder, r)
        for r in not_checked:
            add(folder, f"could not be checked: {r}")
    return [f"{folder} ({', '.join(reasons)})" for folder, reasons in entries.values() if reasons]


def check_backups(data_dir: Path, also: list[Path], key: str) -> BackupCheck:
    """Every backup, leftover and other data folder that may still need ``key`` (shared with the compromised flow)."""
    from kompany.state.vault_check import key_fingerprint

    fp = key_fingerprint(key)
    kid = kr.key_id(fp)
    check = BackupCheck()
    found = _find_backups(data_dir, also)
    unseen_roots = {Path(b.path) for b in found if getattr(b, "problem", None) == "unseen"}
    # A missing --also root is already in to_confirm as an unseen BackupFile; do not name it a second time.
    other_dirs: list[Path] = [Path(f) for f in also
                              if not Path(f).exists() and Path(f) not in unseen_roots]
    proved_other: list[Path] = []
    for b in found:
        kind = str(getattr(b, "kind", "") or "backup")
        state = _state_of(b)
        if kind == "other-data-folder":
            folder = Path(b.path).parent
            other_dirs.append(folder)
            if b.opened_by == kid or b.fingerprint == fp:
                proved_other.append(folder)
            continue
        if kind == "leftover":
            check.hard.append(f"{b.path} (left over from an interrupted conversion)")
            continue
        if getattr(b, "problem", None) == "unseen":
            check.unseen.append(f"{b.path} ({getattr(b, 'why', '')})")
        uses = b.opened_by == kid or b.fingerprint == fp
        may_need = getattr(b, "may_need", None)
        logs = list(getattr(b, "logs_beside", None) or [])
        if uses:
            check.hard.append(f"{b.path} (uses it)")
        else:
            # "no-fingerprint" opened by another key is proved safe; for an unknown file keep the person in the loop
            unproved = state in NEEDS_A_PERSON and not (state == "no-fingerprint" and b.opened_by is not None)
            if unproved or logs or (callable(may_need) and may_need(kid)):
                path_text = str(b.path)
                check.to_confirm.append(path_text)
                why = getattr(b, "why", None)
                if why:
                    check.reasons[path_text] = str(why)
    folders = {Path(b.path).parent for b in found} | {Path(data_dir) / "backups"} | {Path(f) for f in also}
    leftovers = set()
    log_suffixes = ("-wal", "-shm", "-journal")
    for folder in folders:
        if folder.is_dir():
            leftovers |= {q for q in folder.rglob(f"*{CONVERSION_MARK}*")
                          if q.is_file() and not q.name.endswith(log_suffixes)}
    restore = Path(data_dir) / ".kompany-restore"
    if restore.is_dir():
        leftovers |= {q for q in restore.glob("inspect-*") if q.is_file() and not q.name.endswith(log_suffixes)}
    known = " ".join(check.hard)
    check.hard += [f"{q} (left over from an interrupted conversion or restore check)" for q in sorted(leftovers)
                   if str(q) not in known]
    check.other_folders = _other_folders_using(data_dir, key, fp, extra=other_dirs, proved=proved_other)
    return check


def confirm_unneeded(paths: list[str], ask: Callable[[str], str],
                     reasons: dict[str, str] | None = None) -> list[str]:
    """Each backup that may hold rows under the key, confirmed one by one in writing; raises when one is not."""
    reasons = reasons or {}
    confirmed = []
    for path in paths:
        sentence = f"{path} is not needed"
        why = str(reasons.get(path) or "").strip()
        reason = f"The reason: {why.rstrip('.')}. " if why else ""
        if why and any(w in why.lower() for w in ("not there", "could not be read", "symbolic link", "not seen")):
            advice = ("First mount the folder or fix its permissions, then run again; or, if it is still not "
                      "needed, delete it by hand")
        else:
            advice = "Delete it by hand"
        answer = (ask(f"Kompany could not prove that {path} has no rows under the key that is retired (it is damaged, "
                      "mixed, without a fingerprint, has a -wal/-journal beside it, or may be live and could not be "
                      "opened). It may hold rows under the key that is retired, and they will never open again. "
                      f"{reason}{advice}, or type exactly: {sentence}") or "").strip()
        if answer != sentence:
            raise _refused(f"{path} was neither deleted nor confirmed as not needed; nothing was changed")
        confirmed.append(path)
    return confirmed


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
    from kompany.core.vault_admin import unfinished_import_text

    refused = unfinished_import_text(data_dir)
    if refused:
        raise _refused(refused)
    check = check_backups(data_dir, also, entry["key"])
    _refuse_for(check, kid)
    confirmed = confirm_unneeded(check.to_confirm, ask, check.reasons)
    _ask_exact(ask, f"Retiring key {kid} deletes it for good; {UNSEEN_WARNING}.", kid, "the key id")
    with _folder_alone(data_dir) as held_folder:
        refused = unfinished_import_text(data_dir)
        if refused:
            raise _refused(refused)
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
        again = check_backups(data_dir, also, entry["key"])
        _refuse_for(again, kid)
        new = [q for q in again.to_confirm if q not in confirmed]
        if new:
            raise _refused(f"more backups appeared meanwhile: {', '.join(new)}; nothing was changed")
        entry.pop("key", None)
        entry["status"] = "retired"
        entry["retired_at"] = kr.now()
        kr.save_keyring(data_dir, ring)
        _audit(conn, "credential_vault.key_retired", "A vault key was retired and deleted",
               {"id": kid, "was": status, "current": kr.key_id(key_fingerprint(current["key"])),
                "confirmed_not_needed": confirmed})
    return [f"key {kid} is retired and deleted from the key ring", f"Note: {UNSEEN_WARNING}"]


def _refuse_for(check: BackupCheck, kid: str) -> None:
    problems = []
    if check.hard:
        problems.append("these files may still need it: " + "; ".join(check.hard)
                        + " (re-encrypt or delete them, or let the interrupted conversion finish)")
    if check.other_folders:
        problems.append("these other data folders may use it: " + "; ".join(check.other_folders))
    if problems:
        raise _refused(f"key {kid} is not retired: " + ". ".join(problems) + ". Nothing was changed")


def _no_row_needs(conn, key: str, current_key: str, kid: str) -> None:
    """A stored credential that opens with ``key`` and not with the current key would be lost (F4)."""
    from kompany.core.vault_start import _opens, _rows

    needs = [name for name, token in _rows(conn) if _opens(key, token) and not _opens(current_key, token)]
    if needs:
        raise _refused(f"these stored credentials are still encrypted with key {kid}: " + ", ".join(needs)
                       + ". Stop every Kompany program and start Kompany once (it changes them to the current key), "
                       "then try again. Nothing was changed")
