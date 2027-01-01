"""Which vault key does a start use? The data decides (design section 6, table A to I).

Called by every engine start after the folder's shared lock is held and
before anything reads the vault. The database's fingerprint is looked at
first, then the key ring:

==  ======================  ==============  =============================================
    database fingerprint    key ring        what happens
==  ======================  ==============  =============================================
A   = current               sound           use it; a key file that differs is corrected
B   = a previous key        sound           the data wins: that key becomes current
C   = a retiring key        sound           refused: finish the compromised rotation
D   = a retired key         sound           refused: that key is gone
E   not in the ring         sound           refused: ``kompany vault repair``
F   present                 missing/broken  refused: ``kompany vault repair`` (never "new")
G   matches, but none of the stored credentials opens       refused: ``repair --from-stdin``
H   none                    sound           first set-up cut off: the key that opens the data
I   none                    none            an older folder or a new installation (section 10)
==  ======================  ==============  =============================================

Anything that changes the ring, the key file or the fingerprint needs the
folder held alone; when another program holds it, the start is refused
(B, H, key file) or goes on without the change (moving an older folder to
the ring; re-encrypting rows that still use another key of the ring).

A new key is made only for a truly new installation: no ring, no
fingerprint, no stored credentials, no key file, no ``KOMPANY_VAULT_KEY``,
and the keychain answers "none".
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

log = logging.getLogger(__name__)


class VaultStartRefused(RuntimeError):
    """Kompany must not start with this data folder as it is; the text says why and what to run."""


@dataclass
class StartChoice:
    key: str
    case: str
    notes: list[str] = field(default_factory=list)
    unopened: list[str] = field(default_factory=list)  # rows no known key opens
    waiting: list[str] = field(default_factory=list)  # rows under another ring key, not re-encrypted yet
    env_differs: bool = False


def _rows(conn) -> list[tuple[str, bytes | None]]:
    import sqlite3

    try:
        rows = conn.execute("SELECT name, ciphertext FROM credential_vault").fetchall()
    except sqlite3.OperationalError as exc:
        if kr.no_such_table(exc):
            return []
        raise
    out = []
    for row in rows:
        value = row[1]
        out.append((str(row[0]), value.encode("utf-8") if isinstance(value, str) else
                    value if isinstance(value, bytes) else None))
    return out


def _opens(key: str, token: bytes | None) -> bool:
    if token is None:
        return False
    try:
        Fernet(key.encode("utf-8")).decrypt(token)
    except (InvalidToken, ValueError, TypeError):
        return False
    return True


def _opens_all(key: str | None, rows) -> bool:
    return bool(key) and kr.is_valid_key(key) and all(_opens(key, t) for _n, t in rows)


def _env_key() -> str | None:
    return os.environ.get("KOMPANY_VAULT_KEY", "").strip() or None


def _held_alone(data_dir: Path):
    from kompany.core.data_folder import data_folder

    folder = data_folder(data_dir)
    folder.hold()
    if folder.lock_problem:
        return None
    return folder.exclusive()


def choose_key(data_dir: Path, db, audit=None, _again: int = 0) -> StartChoice:
    """Decide the key for this start (see the module text); raises :class:`VaultStartRefused`.

    ``_again``: how often this start looked again because another program set
    the folder up meanwhile; once is allowed, a second time is refused.
    """
    data_dir = Path(data_dir)
    if _again > 1:
        raise VaultStartRefused("the key of this folder changed twice while this start looked at it; Kompany does "
                                "not start. Run `kompany vault status`")
    settled = _settle_unfinished(data_dir, db)
    fp = kr.db_fingerprint(db)
    rows = _rows(db)
    try:
        ring = kr.load_keyring(data_dir)
        ring_error = None
    except kr.KeyringError as exc:
        ring, ring_error = None, exc
    if ring_error is not None:
        if ring_error.kind == "permissions":
            raise VaultStartRefused(str(ring_error))
        raise VaultStartRefused(f"{ring_error} Kompany does not treat this folder as a new installation.")
    if ring is None:
        if fp:
            raise VaultStartRefused(
                f"the database uses vault key {kr.key_id(fp)}, but the key ring {kr.keyring_path(data_dir)} is "
                "missing. Kompany does not start and does not make a new key. Run `kompany vault repair` "
                "(with `--from-stdin` if you have the key elsewhere)")
        return _first_start(data_dir, db, rows, audit, _again)
    if fp is None:
        return _case_h(data_dir, db, ring, rows, audit)
    entry = kr.find(ring, fp)
    if entry is None:
        raise VaultStartRefused(f"the database uses vault key {kr.key_id(fp)}, which is not in the key ring; "
                                "run `kompany vault repair`")
    if entry["status"] == "retiring":
        raise VaultStartRefused(
            "the rotation after a compromised key has not finished: the database still uses the compromised "
            "key, so Kompany does not start. Stop the engine first (with systemd, stop the service), then run: "
            "`kompany vault rotate-key --compromised --resume`. The key does not have to be entered again")
    if entry["status"] == "retired":
        raise VaultStartRefused(f"the database uses vault key {kr.key_id(fp)}, which was retired and deleted; it "
                                "cannot be opened. Restore a newer backup")
    key = entry["key"]
    if rows and not any(_opens(key, t) for _n, t in rows):
        raise VaultStartRefused(
            f"the database records vault key {kr.key_id(fp)}, but none of its stored credentials opens with it "
            "(the key was probably changed with 0.1.40). Run `kompany vault repair --from-stdin` with the key "
            "that was entered then")
    choice = StartChoice(key, "A")
    if entry["status"] == "previous":
        choice = _case_b(data_dir, ring, entry, audit)
    _key_file_matches(data_dir, ring, choice, audit)
    _mixed_rows(data_dir, db, ring, rows, choice, audit)
    choice.notes = settled + choice.notes + _saved_file_reminders(data_dir, choice.key)
    from kompany.core.vault_compromised import unfinished_note

    unfinished = unfinished_note(kr.load_keyring(data_dir))
    if unfinished:
        choice.notes.append(unfinished)
    env = _env_key()
    if env and env != choice.key:
        choice.env_differs = True
        choice.notes.append("KOMPANY_VAULT_KEY is set to another key than the one the data uses; it is not "
                            "used. Remove it from the start settings (0.1.40 would use it)")
    return choice


def _settle_unfinished(data_dir: Path, db) -> list[str]:
    """P1: an unfinished rotation (or its half-written files) is settled first, with the folder alone."""
    from kompany.core import vault_rotate

    pending = (vault_rotate.progress_path(data_dir).exists()
               or any(data_dir.glob(vault_rotate.PROGRESS_FILENAME + ".tmp-*"))
               or any(data_dir.glob(kr.KEYRING_FILENAME + ".tmp-*"))
               or any(data_dir.glob(kr.KEY_FILENAME + ".tmp-*")))
    if not pending:
        return []
    progress = vault_rotate.read_progress(data_dir) or {}
    if progress.get("flow") == "unreadable":
        raise VaultStartRefused(f"the progress file {vault_rotate.PROGRESS_FILENAME} cannot be read; run "
                                "`kompany vault status` and `kompany vault repair`")
    flow = progress.get("flow")
    if progress and flow not in ("rotate", "compromised"):
        return []  # imports are settled by their own steps
    leftovers = (any(data_dir.glob(kr.KEYRING_FILENAME + ".tmp-*"))
                 or any(data_dir.glob(kr.KEY_FILENAME + ".tmp-*")))
    if flow == "compromised" and not leftovers and not _compromised_not_begun(data_dir, progress):
        return []  # it began: the ring tells the state (table C, or a note), the file stays for --resume
    held = _held_alone(data_dir)
    if held is None:
        raise VaultStartRefused("a vault key rotation was cut off and the folder cannot be locked to settle it; "
                                "Kompany does not start")
    from kompany.state.exclusive_check import FolderInUse

    try:
        with held:
            notes = vault_rotate.settle_at_start(data_dir, db)
            if flow == "compromised":
                from kompany.core import vault_compromised

                notes += vault_compromised.settle_at_start(data_dir, progress)
            return notes
    except FolderInUse as exc:
        raise VaultStartRefused(f"a vault key rotation was cut off; settling it needs the folder alone, but "
                                f"{exc}. Stop the other programs and start again") from exc
    except kr.KeyringError as exc:
        raise VaultStartRefused(f"a vault key rotation was cut off, and {exc}") from exc


def _compromised_not_begun(data_dir: Path, progress: dict) -> bool:
    """Row L1 (the ring still has the compromised key as current) or L9 (it is already retired)."""
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        return False
    entry = kr.find(ring, progress.get("from", "")) if ring else None
    return entry is not None and entry["status"] in ("current", "retired")


def _saved_file_reminders(data_dir: Path, current_key: str) -> list[str]:
    """Copies of generated keys (``--save-new-key-to``) that still exist; gone ones leave the ring's table."""
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        return []
    def really_gone(path_text: str) -> bool:
        path = Path(path_text)
        return not path.exists() and path.parent.is_dir()

    saved = (ring or {}).get("saved_files", [])
    if any(really_gone(f.get("path", "")) for f in saved):
        try:
            held = _held_alone(data_dir)
            if held is not None:
                with held:
                    fresh = kr.load_keyring(data_dir)
                    if fresh is not None:
                        kept = [f for f in fresh.get("saved_files", []) if not really_gone(f.get("path", ""))]
                        if len(kept) != len(fresh.get("saved_files", [])):
                            fresh["saved_files"] = kept
                            kr.save_keyring(data_dir, fresh)
                            ring = fresh
        except Exception:  # noqa: BLE001 — the reminder still works; the entry is dropped at a later start
            pass
    out = []
    for f in (ring or {}).get("saved_files", []):
        if not Path(f.get("path", "")).exists():
            continue
        if f.get("id") == kr.key_id(key_fingerprint(current_key)):
            out.append(f"{f['path']} holds the current vault key ({f['id']}): store it in your password manager, "
                       "then delete the file")
        else:
            out.append(f"{f['path']} holds key {f.get('id')}, which is not in use: it can be deleted")
    return out


def _audit(audit, event: str, text: str, detail: dict) -> None:
    if audit is not None:
        try:
            audit.record(event, text, detail=detail)
        except Exception:  # noqa: BLE001 — the log keeps it
            log.warning("%s: %s %s", event, text, detail)
    log.warning("%s %s", text, detail)


def _case_b(data_dir: Path, ring: dict, entry: dict, audit) -> StartChoice:
    """The data uses a previous key: it becomes current (needs the folder alone)."""
    held = _held_alone(data_dir)
    if held is None:
        raise VaultStartRefused("the database uses an older key of the ring, and the folder cannot be locked; "
                                "Kompany does not start")
    from kompany.state.exclusive_check import FolderInUse

    try:
        with held:
            ring = kr.load_keyring(data_dir)
            again = kr.find(ring, entry["fingerprint"]) if ring else None
            if again is None or again["status"] != "previous":
                raise VaultStartRefused("the key ring changed while this start looked at it (the older key the "
                                        "database uses is no longer a previous key there); start again, or run "
                                        "`kompany vault status`")
            old = kr.current(ring)
            old["status"] = "previous"
            again["status"] = "current"
            kr.save_keyring(data_dir, ring)
            kr.set_key_file(data_dir, entry["key"])
    except FolderInUse as exc:
        raise VaultStartRefused(f"the database uses an older key of the ring; switching to it needs the folder "
                                f"alone, but {exc}") from exc
    except kr.KeyringError as exc:
        raise VaultStartRefused(str(exc)) from exc
    _audit(audit, "credential_vault.key_from_data",
           "The database uses an older key of the ring; it is the current key again",
           {"current": kr.key_id(entry["fingerprint"]), "previous": kr.key_id(old["fingerprint"])})
    return StartChoice(entry["key"], "B", notes=[
        f"the database uses key {kr.key_id(entry['fingerprint'])}, an older key of the ring (a rotation was cut "
        "off, or an older database was put back): it is the current key again"])


def _key_file_matches(data_dir: Path, ring: dict, choice: StartChoice, audit) -> None:
    """The one case where the program overwrites the key file: it must hold the current key."""
    on_disk = kr.read_key_file(data_dir)
    if on_disk == choice.key:
        return
    held = _held_alone(data_dir)
    if held is None:
        raise VaultStartRefused("the key file does not hold the current key, and the folder cannot be locked to "
                                "correct it; Kompany does not start")
    from kompany.state.exclusive_check import FolderInUse

    try:
        with held:
            kr.set_key_file(data_dir, choice.key)
    except FolderInUse as exc:
        raise VaultStartRefused(f"the key file does not hold the current key; correcting it needs the folder "
                                f"alone, but {exc}") from exc
    except kr.KeyringError as exc:
        raise VaultStartRefused(str(exc)) from exc
    old_id = kr.key_id(key_fingerprint(on_disk)) if on_disk and kr.is_valid_key(on_disk) else "none"
    _audit(audit, "credential_vault.key_file_corrected", "The key file now holds the current key",
           {"was": old_id, "now": kr.key_id(key_fingerprint(choice.key))})
    choice.notes.append("the key file was corrected to the current key")


def _case_h(data_dir: Path, db, ring: dict, rows, audit) -> StartChoice:
    """A ring but no fingerprint: the first set-up was cut off."""
    if rows:
        fits = [e for e in kr.usable(ring) if e["status"] != "retiring" and _opens_all(e["key"], rows)]
        if not fits:
            raise VaultStartRefused("the database has no fingerprint and no key of the ring opens all its stored "
                                    "credentials; run `kompany vault repair`")
        chosen = fits[0]
    else:
        chosen = kr.current(ring)
    held = _held_alone(data_dir)
    if held is None:
        raise VaultStartRefused("the first set-up of this folder was cut off and the folder cannot be locked to "
                                "finish it; Kompany does not start")
    from kompany.state.exclusive_check import FolderInUse

    try:
        with held:
            ring = kr.load_keyring(data_dir)
            if chosen["status"] != "current":
                kr.current(ring)["status"] = "previous"
                kr.find(ring, chosen["fingerprint"])["status"] = "current"
                kr.save_keyring(data_dir, ring)
            if kr.read_key_file(data_dir) != chosen["key"]:
                kr.set_key_file(data_dir, chosen["key"])
            kr.write_db_fingerprint(db, chosen["key"])
            db.commit()
    except FolderInUse as exc:
        raise VaultStartRefused(f"the first set-up of this folder was cut off; finishing it needs the folder "
                                f"alone, but {exc}") from exc
    except kr.KeyringError as exc:
        raise VaultStartRefused(str(exc)) from exc
    return StartChoice(chosen["key"], "H", notes=["the first set-up of the key ring was finished"])


def _first_start(data_dir: Path, db, rows, audit, again: int = 0) -> StartChoice:
    """Case I: no ring and no fingerprint. An older folder moves to the ring, or a new installation."""
    from kompany.state.keychain_probe import read_keychain

    env, file_key = _env_key(), kr.read_key_file(data_dir)
    candidates: list[tuple[str, str]] = []
    if env:
        candidates.append(("environment", env))
    if file_key:
        candidates.append(("key file", file_key))
    legal = [(s, k) for s, k in candidates if kr.is_valid_key(k)]
    chosen = None
    for source, key in legal:
        if (rows and _opens_all(key, rows)) or (not rows):
            chosen = (source, key)
            break
    keychain = None
    if chosen is None:
        keychain = read_keychain()
        if keychain["answer"] == "found" and kr.is_valid_key(keychain.get("key")):
            if (rows and _opens_all(keychain["key"], rows)) or not rows:
                chosen = ("keychain", keychain["key"])
    if chosen is None:
        if rows or file_key is not None or env:
            looked = [f"KOMPANY_VAULT_KEY: {'opens nothing' if env else 'not set'}",
                      f"key file: {'empty' if file_key == '' else 'not a key' if file_key and not kr.is_valid_key(file_key) else 'does not open the data' if file_key else 'none'}",
                      f"keychain: {keychain['answer'] if keychain else 'not read'}"
                      + (f" ({keychain.get('why')})" if keychain and keychain.get('why') else "")]
            if keychain and keychain["answer"] == "unknown":
                looked.append("unlock the keychain, or set KOMPANY_VAULT_KEYCHAIN=off if it is not used")
            if file_key == "" and not rows and not env:
                looked.append(f"if this is a new installation with nothing stored, delete the empty "
                              f"{kr.key_file_path(data_dir)}; Kompany does not do that on its own")
            raise VaultStartRefused(
                (f"no key that opens all {len(rows)} stored credentials of this folder was found (" if rows else
                 "no usable vault key was found for this folder (")
                + "; ".join(looked) + "). Kompany does not start and does not make a new key. Put the key in "
                "place, or run `kompany vault repair --from-stdin`")
        if keychain and keychain["answer"] == "unknown":
            raise VaultStartRefused(
                f"this looks like a new installation, but the keychain cannot be read ({keychain.get('why')}). "
                "Kompany does not make a key while it might be there: unlock the keychain, or set "
                "KOMPANY_VAULT_KEYCHAIN=off if it is not used")
        return _new_installation(data_dir, db, audit, again)
    source, key = chosen
    ring = kr.new_ring(key, source)
    for other_source, other in legal:
        if other != key and kr.find(ring, key_fingerprint(other)) is None:
            ring["keys"].append(kr.entry(other, other_source, "previous"))
    held = _held_alone(data_dir)
    from kompany.state.exclusive_check import FolderInUse

    try:
        if held is None:
            raise FolderInUse("the folder lock is not available")
        with held:
            if kr.load_keyring(data_dir) is not None:  # another program was first
                return choose_key(data_dir, db, audit, again + 1)
            kr.save_keyring(data_dir, ring)  # ring, key file, fingerprint last
            kr.set_key_file(data_dir, key)
            kr.write_db_fingerprint(db, key)
            db.commit()
    except FolderInUse:
        return StartChoice(key, "I", notes=[
            "the key ring is not set up yet because another program has the folder open; it is set up at a "
            "start when no other program runs"])
    _audit(audit, "credential_vault.key_ring_created", "The vault key moved to the key ring",
           {"current": kr.key_id(key_fingerprint(key)), "source": source,
            "previous": [kr.key_id(e["fingerprint"]) for e in ring["keys"] if e["status"] == "previous"]})
    return StartChoice(key, "I", notes=[f"the vault key from the {source} moved to the key ring"])


def _set_up_by_another() -> None:
    """Hook for tests; nothing in normal use."""


def _alone_or_another_set_up(data_dir: Path, done, wait: float = 60.0):
    """The folder alone, or ``None`` once ``done()`` shows another program has set it up meanwhile.

    Two programs that start a new folder at once both hold the shared lock;
    the one that does not get the folder alone lets its shared lock go for a
    moment, so the other can finish, then looks again (up to ``wait`` seconds).
    """
    import random
    import time

    from kompany.core.data_folder import data_folder
    from kompany.state.exclusive_check import FolderInUse

    folder = data_folder(data_dir)
    folder.hold()
    if folder.lock_problem:
        raise VaultStartRefused("a new vault key can only be made with the folder locked, and the lock is not "
                                f"available here ({folder.lock_problem})")
    deadline = time.monotonic() + wait
    while True:
        held = folder.exclusive()
        try:
            held.__enter__()
            return held
        except FolderInUse as exc:
            if done():
                return None
            if time.monotonic() > deadline:
                raise VaultStartRefused(f"another program is setting up this new folder ({exc}); it did not "
                                        f"finish within {wait:.0f} seconds") from exc
            folder.release()
            time.sleep(random.uniform(0.05, 0.3))
            folder.hold(wait=wait)


def _new_installation(data_dir: Path, db, audit, again: int = 0) -> StartChoice:
    held = _alone_or_another_set_up(data_dir, lambda: kr.keyring_path(data_dir).exists())
    if held is None:
        return choose_key(data_dir, db, audit, again + 1)
    try:
        with _entered(held):
            # Look again with the folder held: another program may have set it up meanwhile.
            if kr.load_keyring(data_dir) is not None or kr.read_key_file(data_dir) is not None \
                    or kr.db_fingerprint(db) or _rows(db):
                return choose_key(data_dir, db, audit, again + 1)
            key = Fernet.generate_key().decode("utf-8")
            kr.save_keyring(data_dir, kr.new_ring(key, "generated"))
            kr.set_key_file(data_dir, key)
            kr.write_db_fingerprint(db, key)
            db.commit()
    finally:
        pass
    _audit(audit, "credential_vault.key_created", "A new vault key was made for a new installation",
           {"current": kr.key_id(key_fingerprint(key))})
    return StartChoice(key, "I", notes=["a new vault key was made (new installation)"])


class _entered:
    """Leave an already entered context manager at the end of a ``with`` block."""

    def __init__(self, cm):
        self.cm = cm

    def __enter__(self):
        return self.cm

    def __exit__(self, *exc):
        return self.cm.__exit__(*exc)


def _mixed_rows(data_dir: Path, db, ring: dict, rows, choice: StartChoice, audit) -> None:
    """Rows the current key does not open: another key of the ring may (re-encrypt), or none (report)."""
    current = choice.key
    others = [e for e in kr.usable(kr.load_keyring(data_dir) or ring) if e["key"] != current]
    fix: list[tuple[str, bytes]] = []
    for name, token in rows:
        if _opens(current, token):
            continue
        opener = next((e for e in others if _opens(e["key"], token)), None)
        if opener is None:
            choice.unopened.append(name)
            continue
        plain = Fernet(opener["key"].encode("utf-8")).decrypt(token)
        fix.append((name, Fernet(current.encode("utf-8")).encrypt(plain)))
    if choice.unopened:
        choice.notes.append(
            f"{len(choice.unopened)} stored credentials open with no known key: {', '.join(choice.unopened)}. "
            "Set them again with `kompany credential-set <name>`; until then their features report an error")
    if not fix:
        return
    held = _held_alone(data_dir)
    from kompany.state.exclusive_check import FolderInUse

    try:
        if held is None:
            raise FolderInUse("the folder lock is not available")
        with held:
            with db.write_transaction():
                for name, token in fix:
                    db.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?",
                               (token.decode("utf-8"), name))
                if audit is not None:
                    audit.record("credential_vault.rows_reencrypted",
                                 "Stored credentials under an older key were encrypted with the current key",
                                 detail={"names": [n for n, _ in fix], "current": kr.key_id(key_fingerprint(current))})
    except FolderInUse as exc:
        choice.waiting = [n for n, _ in fix]
        choice.notes.append(
            f"{len(fix)} stored credentials still use an older key: {', '.join(choice.waiting)}. Another program "
            f"has the folder open ({exc}), so they cannot be changed now. Stop all Kompany programs and start once "
            "more, and they are changed")
