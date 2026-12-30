"""``kompany vault rotate-key --compromised [--resume]``: the rotation after a leaked key (design v10, section 5).

Kompany stopped, on the command line only. K0 is the compromised key, K1 the new one.

1. progress file ``.vault-rotation.json`` (flow ``compromised``), then the
   ring: K1 ``current``, K0 ``retiring`` (its key kept);
2. the live database: every row under K1, the new fingerprint, one
   transaction; ``.vault-master.key`` becomes K1; then ``VACUUM`` and an
   emptied WAL, because the old pages may still be in free space. All of
   this, and step 3, with the folder alone (``vault_admin.folder_alone``);
3. a new backup at once, opened on its own: fingerprint K1, every row opens;
4. old local backups under K0 (``state/backup_rekey.py``): for each one a
   person chooses to re-encrypt it, delete it (typed once more) or leave it
   for now. Before a backup file is replaced, its old and new SHA-256 are in
   the progress file; a resumed run computes the file's SHA-256 and decides
   from that, never from the progress file alone;
5. the keychain entry, only if it holds K0 (``core/keychain_cleanup.py``),
   and the list for the owner: remote backups and earlier exports, the
   keychain when it was not cleaned, the names of every stored credential
   (never values) with what to do at each provider;
6. only in a ``--resume`` run, never chained to the first run: K0 is retired
   (its key deleted from the ring) when every condition of section 5 step 6
   holds. Otherwise the run lists what is missing and K0 stays ``retiring``.

Every step writes an audit row with key ids only. A run that is cut off is
continued with ``--resume``; no key has to be entered again (the ring holds
K1). Without the progress file the ring tells the state (K0 ``retiring``).
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from cryptography.fernet import Fernet

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

FLOW = "compromised"
RESUME_COMMAND = "kompany vault rotate-key --compromised --resume"
NEW_BACKUP_LABEL = "after-compromised-rotation"
PROVIDERS_TEXT = ("These must each be revoked and issued again at their provider. Changing the vault key does not "
                  "replace this step.")


class CompromisedRefused(RuntimeError):
    """Nothing was changed; the text says why."""


class CompromisedStopped(RuntimeError):
    """The flow stopped after it began; the text says the real state and the command to run."""


# -- small helpers -----------------------------------------------------------------------

def _progress_path(data_dir: Path) -> Path:
    from kompany.core.vault_rotate import progress_path

    return progress_path(data_dir)


def _read_progress(data_dir: Path) -> dict | None:
    from kompany.core.vault_rotate import read_progress

    return read_progress(data_dir)


def _write_progress(data_dir: Path, progress: dict) -> None:
    from kompany.core.vault_rotate import write_progress

    write_progress(data_dir, progress)


def _audit_conn(conn, event: str, action: str, detail: dict) -> None:
    conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                 (event, action, json.dumps(detail)))
    if conn.in_transaction:
        conn.execute("COMMIT")


def _audit_short(data_dir: Path, event: str, action: str, detail: dict) -> None:
    """An audit row through a short connection of its own (SQLite's lock is not held here)."""
    import sqlite3

    conn = sqlite3.connect(str(Path(data_dir) / "kompany.db"), timeout=10)
    try:
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     (event, action, json.dumps(detail)))
        conn.commit()
    finally:
        conn.close()


def _ids(progress: dict) -> dict:
    return {"compromised": kr.key_id(progress["from"]), "new": kr.key_id(progress["to"])}


def _rows(conn):
    from kompany.core.vault_start import _rows as rows

    return rows(conn)


def _opens(key: str, token) -> bool:
    from kompany.core.vault_start import _opens as opens

    return opens(key, token)


def _file_lock_alone(data_dir: Path):
    """The folder's lock file held alone, without SQLite's lock (old backups, keychain)."""
    from kompany.core.data_folder import data_folder
    from kompany.core.vault_admin import VaultCommandRefused

    folder = data_folder(data_dir)
    folder.hold()
    if folder.lock_problem:
        raise VaultCommandRefused(f"the data folder cannot be locked ({folder.lock_problem}); nothing was changed")
    return folder.exclusive()


# -- the run -----------------------------------------------------------------------------

def run_compromised(data_dir: Path, *, resume: bool, source: dict, also: list[Path],
                    ask: Callable[[str], str]) -> list[str]:
    """Run (or, with ``resume``, continue) the compromised flow; returns the lines for the person.

    ``source``: where the new key comes from, as for the routine rotation
    (``{"ask": bool, "from_stdin": bool, "from_file": str | None, "save_to": str | None}``);
    ignored with ``resume`` (the new key is already in the ring).
    ``also``: more folders to search for old backups.
    ``ask(text) -> answer``: a person at a terminal (choices and typed sentences).
    """
    data_dir = Path(data_dir)
    also = [Path(a) for a in also]
    lines: list[str] = []
    if resume:
        progress, k0, k1 = _resume_state(data_dir)
        if progress is None:
            return [k0]  # already retired: the text says so
    else:
        try:
            progress, k0, k1 = _begin(data_dir, source)
        except (CompromisedRefused, CompromisedStopped):
            raise
        except Exception as exc:
            now = _read_progress(data_dir)
            state = (describe_state(data_dir, now) if now and now.get("from") else
                     "Run `kompany vault status` to see the state")
            raise CompromisedStopped(f"the rotation after a compromised key stopped ({type(exc).__name__}: {exc}). "
                                     + state) from exc
        lines.append(f"The live database uses the new key {kr.key_id(progress['to'])} (from the "
                     f"{progress['source']}); the compromised key {kr.key_id(progress['from'])} is kept as retiring "
                     "until its old backups are handled. A new backup was made and checked")
        if progress.get("saved_file"):
            lines.append(f"The new key is also in {progress['saved_file']['path']}: store it in your password "
                         "manager, check that it is stored, then delete the file")
    try:
        _database_steps(data_dir, progress, k0, k1, lines)
        lines += _old_backups(data_dir, progress, k0, k1, also, ask)
        lines += _keychain_and_owner_list(data_dir, progress, k0, ask)
        if resume:
            lines += _retire_if_allowed(data_dir, progress, k0, k1, also, ask)
        else:
            lines.append(f"Retiring the compromised key {kr.key_id(progress['from'])} is a step of its own: when "
                         f"the list above is done, run `{RESUME_COMMAND}`")
    except (CompromisedRefused, CompromisedStopped):
        raise
    except Exception as exc:
        raise CompromisedStopped(f"the rotation after a compromised key stopped ({type(exc).__name__}: {exc}). "
                                 + describe_state(data_dir, progress)) from exc
    return lines


def describe_state(data_dir: Path, progress: dict) -> str:
    """What is on disk now, read back (never guessed from where the error came from)."""
    from kompany.core.vault_rotate import _state

    s = _state(data_dir)
    old, new = progress["from"], progress["to"]
    if s["database"] == new:
        text = (f"The database already uses the new key {kr.key_id(new)}"
                + ("" if s["key_file"] == new else "; the key file does not yet (the next start corrects it)")
                + f". The compromised key {kr.key_id(old)} is still kept as retiring. Run `{RESUME_COMMAND}`")
    elif s["database"] == old:
        if s["ring_current"] == new:
            text = (f"The database still uses the compromised key {kr.key_id(old)}; Kompany does not start until "
                    f"`{RESUME_COMMAND}` has run (no key has to be entered again)")
        else:
            text = (f"Nothing was changed: the database and the key ring still use {kr.key_id(old)}. Run "
                    "`kompany vault rotate-key --compromised` again")
    else:
        text = "The database's key could not be read; run `kompany vault status`"
    return text


def _begin(data_dir: Path, source: dict) -> tuple[dict, str, str]:
    """Checks that change nothing, the new key, then the progress file and the ring (step 1)."""
    from kompany.core.vault_admin import folder_alone
    from kompany.core.vault_rotate import RotationRefused, new_key, save_new_key

    save_to = source.get("save_to")
    if save_to and (source.get("ask") or source.get("from_stdin") or source.get("from_file")):
        raise CompromisedRefused("--save-new-key-to only goes with a key that Kompany makes; nothing was changed")
    try:
        k1, origin = new_key(ask=bool(source.get("ask")), from_stdin=bool(source.get("from_stdin")),
                             from_file=source.get("from_file"))
    except RotationRefused as exc:
        raise CompromisedRefused(str(exc)) from exc
    if not kr.is_valid_key(k1):
        raise CompromisedRefused("the new key is not a valid vault key; nothing was changed")
    progress_now = _read_progress(data_dir)
    if progress_now is not None:
        if progress_now.get("flow") == FLOW:
            raise CompromisedRefused(f"a rotation after a compromised key has not finished; run `{RESUME_COMMAND}`. "
                                     "Nothing was changed")
        raise CompromisedRefused("an earlier rotation has not finished; start Kompany once (it finishes or settles "
                                 "it) or run `kompany vault status`. Nothing was changed")
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise CompromisedRefused(f"{exc}. Nothing was changed") from exc
    if ring is None:
        raise CompromisedRefused("this folder has no key ring yet; start Kompany once (it sets the ring up), then "
                                 "run the command again. Nothing was changed")
    if any(e["status"] == "retiring" for e in ring["keys"]):
        raise CompromisedRefused(f"a rotation after a compromised key has not finished; run `{RESUME_COMMAND}`. "
                                 "Nothing was changed")
    fp1 = key_fingerprint(k1)
    if kr.find(ring, fp1) is not None:
        raise CompromisedRefused("the new key was used before in this folder; use a new one. Nothing was changed")
    with folder_alone(data_dir) as held:
        conn = held.conn
        cur = kr.current(ring)
        k0, fp0 = cur["key"], cur["fingerprint"]
        if kr.db_fingerprint(conn) != fp0 or kr.read_key_file(data_dir) != k0:
            raise CompromisedRefused("the database, the key ring and the key file do not agree; start Kompany once "
                                     "(it settles that) and try again. Nothing was changed")
        rows = _rows(conn)
        bad = [n for n, t in rows if not _opens(k0, t)]
        if bad:
            raise CompromisedRefused(f"{len(bad)} stored credentials do not open with the current key ({', '.join(bad)}); "
                                     "set them again with `kompany credential-set <name>` first. Nothing was changed")
        progress = {"flow": FLOW, "from": fp0, "to": fp1, "started_at": datetime.now(UTC).isoformat(),
                    "source": origin, "steps": {}, "backups": {}}
        saved = None
        if save_to:
            try:
                saved = save_new_key(save_to, k1, data_dir)
            except RotationRefused as exc:
                raise CompromisedRefused(str(exc)) from exc
            progress["saved_file"] = {"path": str(saved), "id": kr.key_id(fp1)}
        _write_progress(data_dir, progress)
        if saved:
            ring.setdefault("saved_files", []).append({"path": str(saved), "id": kr.key_id(fp1),
                                                       "recorded_at": kr.now()})
        cur["status"] = "retiring"
        ring["keys"].append(kr.entry(k1, origin, "current"))
        kr.save_keyring(data_dir, ring)
        progress["steps"]["ring"] = kr.now()
        _write_progress(data_dir, progress)
        _audit_conn(conn, "credential_vault.compromised_started",
                    "Rotation after a compromised vault key: new key current, compromised key retiring", _ids(progress))
        _reencrypt_live(data_dir, conn, progress, k0, k1)
        _new_backup(data_dir, conn, progress, k1)
    return progress, k0, k1


def _resume_state(data_dir: Path) -> tuple[dict | None, str, str | None]:
    """The flow to continue: from the progress file, or from the ring when the file is gone."""
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise CompromisedRefused(f"{exc}. Nothing was changed") from exc
    if ring is None:
        raise CompromisedRefused("this folder has no key ring; there is nothing to continue. Nothing was changed")
    progress = _read_progress(data_dir)
    if progress is not None and progress.get("flow") == "unreadable":
        raise CompromisedRefused(f"the progress file {_progress_path(data_dir).name} cannot be read; run "
                                 "`kompany vault status`. Nothing was changed")
    if progress is not None and progress.get("flow") != FLOW:
        raise CompromisedRefused("the unfinished step is a routine rotation, not a compromised one; start Kompany "
                                 "once (it settles it). Nothing was changed")
    retiring = [e for e in ring["keys"] if e["status"] == "retiring"]
    if progress is None:
        if len(retiring) != 1:
            raise CompromisedRefused("no rotation after a compromised key is unfinished in this folder; nothing was "
                                     "changed")
        progress = {"flow": FLOW, "from": retiring[0]["fingerprint"], "to": kr.current(ring)["fingerprint"],
                    "started_at": None, "steps": {"ring": "from the key ring"}, "backups": {},
                    "rebuilt": kr.now()}
    old, new = kr.find(ring, progress["from"]), kr.find(ring, progress["to"])
    if old is None or new is None or old["status"] != "retiring" or new["status"] != "current":
        if old is not None and old["status"] == "retired":
            _progress_path(data_dir).unlink(missing_ok=True)
            return None, (f"The compromised key {kr.key_id(progress['from'])} is already retired; the rotation "
                          "after it is finished"), None
        raise CompromisedRefused("the rotation after a compromised key did not begin (the key ring was not changed); "
                                 "run `kompany vault rotate-key --compromised` again. Nothing was changed")
    return progress, old["key"], new["key"]


def _database_steps(data_dir: Path, progress: dict, k0: str, k1: str, lines: list[str]) -> None:
    """Steps 2 and 3 for a resumed run (the first run did them in ``_begin``)."""
    steps = progress.setdefault("steps", {})
    if steps.get("new_backup_checked"):
        return
    from kompany.core.vault_admin import folder_alone

    with folder_alone(data_dir) as held:
        _reencrypt_live(data_dir, held.conn, progress, k0, k1)
        _new_backup(data_dir, held.conn, progress, k1)
    lines.append(f"The live database uses the new key {kr.key_id(progress['to'])}; a new backup was made and "
                 "checked")


def _reencrypt_live(data_dir: Path, conn, progress: dict, k0: str, k1: str) -> None:
    """Step 2: rows to K1 (one transaction), key file to K1, then VACUUM and an emptied WAL. Repeatable."""
    fp0, fp1 = progress["from"], progress["to"]
    steps = progress["steps"]
    fp_db = kr.db_fingerprint(conn)
    if fp_db == fp0:
        rows = _rows(conn)
        bad = [n for n, t in rows if not _opens(k0, t) and not _opens(k1, t)]
        if bad:
            raise CompromisedRefused(f"{len(bad)} stored credentials open with neither key ({', '.join(bad)}); set "
                                     "them again first. Nothing was changed in the database")
        _reencrypt_mixed(conn, k0, k1, rows, fp0, fp1)
    elif fp_db != fp1:
        raise CompromisedRefused(f"the database uses key {kr.key_id(fp_db) if fp_db else 'none'}, neither the "
                                 "compromised nor the new one; run `kompany vault status`. Nothing was changed")
    steps.setdefault("database", kr.now())
    _write_progress(data_dir, progress)
    if kr.read_key_file(data_dir) != k1:
        kr.write_key_file(data_dir, k1)
        steps["key_file_replaced_at"] = time.time()
        _write_progress(data_dir, progress)
    elif "key_file_replaced_at" not in steps:
        steps["key_file_replaced_at"] = os.stat(kr.key_file_path(data_dir)).st_mtime
        _write_progress(data_dir, progress)
    if not steps.get("vacuum"):
        cleaned = vacuum(conn)
        steps["vacuum"] = kr.now()
        steps["wal_emptied"] = cleaned
        _write_progress(data_dir, progress)
        _audit_conn(conn, "credential_vault.compromised_database", "The live database uses the new key; free "
                    "space cleaned", {**_ids(progress), "wal_emptied": cleaned})


def _reencrypt_mixed(conn, k0: str, k1: str, rows, fp0: str, fp1: str) -> None:
    """Like the routine re-encryption, but a row already under K1 (a cut-off earlier try) stays as it is."""
    from kompany.core.vault_rotate import _reencrypt

    already = [(n, t) for n, t in rows if not _opens(k0, t)]
    if not already:
        _reencrypt(conn, k0, k1, rows, fp0, fp1)
        return
    f0, f1 = Fernet(k0.encode()), Fernet(k1.encode())
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for name, token in rows:
            if _opens(k0, token):
                conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?",
                             (f1.encrypt(f0.decrypt(token)).decode("utf-8"), name))
        for name, token in _rows(conn):
            f1.decrypt(token)
        kr.write_db_fingerprint(conn, k1)
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     ("credential_vault.key_rotated", "Vault key rotated (compromised)",
                      json.dumps({"from": kr.key_id(fp0), "to": kr.key_id(fp1), "entrance": "cli"})))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def vacuum(conn) -> bool:
    """``VACUUM`` and ``wal_checkpoint(TRUNCATE)`` through the held connection; ``True`` when the WAL is empty."""
    conn.execute("VACUUM")
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    return bool(row) and row[0] == 0 and row[1] == row[2]


def _new_backup(data_dir: Path, conn, progress: dict, k1: str) -> None:
    """Step 3: a new backup at once; opened on its own, fingerprint K1, every row opens."""
    import sqlite3

    from kompany.state.backup import BackupManager

    steps = progress["steps"]
    if steps.get("new_backup_checked"):
        return
    manager = BackupManager(data_dir)
    # A backup this flow began earlier and did not check does not count (row L5); it is ours, so it goes.
    started = steps.pop("new_backup_started", None)
    if started is not None:
        for made in manager.backups_dir.glob(f"*-{NEW_BACKUP_LABEL}.db"):
            if made.stat().st_mtime >= started - 1:
                made.unlink(missing_ok=True)
                made.with_suffix(".json").unlink(missing_ok=True)
    manager.key_fingerprint = lambda: progress["to"]
    steps["new_backup_started"] = time.time()
    _write_progress(data_dir, progress)
    meta = manager.create_backup(label=NEW_BACKUP_LABEL, kind="auto", source=conn)
    check = sqlite3.connect(f"file:{meta['path']}?mode=ro", uri=True)
    try:
        fp = kr.db_fingerprint(check)
        rows = _rows(check)
    finally:
        check.close()
    if fp != progress["to"] or not all(_opens(k1, t) for _n, t in rows):
        raise CompromisedStopped(f"the new backup {meta['id']} does not open with the new key; it does not count. "
                                 f"Run `{RESUME_COMMAND}`")
    steps["new_backup_checked"] = meta["id"]
    steps.pop("new_backup_started", None)
    _write_progress(data_dir, progress)
    _audit_conn(conn, "credential_vault.compromised_backup", "A new backup under the new vault key was made and "
                "checked", {**_ids(progress), "backup": meta["id"]})


# -- step 4: old local backups -----------------------------------------------------------

def _old_backups(data_dir: Path, progress: dict, k0: str, k1: str, also: list[Path],
                 ask: Callable[[str], str]) -> list[str]:
    from kompany.state import backup_rekey

    lines: list[str] = []
    k0_id = kr.key_id(progress["from"])
    with _file_lock_alone(data_dir):
        noted = progress.setdefault("backups", {})
        # A backup whose replacement was noted but not finished: decide from its SHA-256 now.
        for path_text, record in list(noted.items()):
            if record.get("state") != "noting":
                continue
            path = Path(path_text)
            try:
                what = backup_rekey.resume_reencrypt(path, record)
            except backup_rekey.BackupChanged as exc:
                raise CompromisedStopped(f"the backup {path} changed since its re-encryption began, or is gone "
                                         f"({exc}); nothing was changed for it. Look at it, then run "
                                         f"`{RESUME_COMMAND}`") from exc
            if what in ("checksum-only", "done"):
                record["state"] = "reencrypted"
                _write_progress(data_dir, progress)
            else:
                record["state"] = "again"
                _write_progress(data_dir, progress)
        found = backup_rekey.find_backups(data_dir, also)
        under_k0 = [b for b in found if b.fingerprint == progress["from"] or b.opened_by == k0_id]
        unknown = [b for b in found if b.opened_by is None and b.fingerprint != progress["from"]]
        for b in under_k0:
            name = str(b.path)
            if noted.get(name, {}).get("state") == "again":
                answer = "r"  # chosen before; its re-encryption was cut off before the file was replaced
            else:
                answer = ask(f"The backup {name} uses the compromised key {k0_id}. Re-encrypt it with the new key "
                             "[r], delete it [d], or leave it for now [l]? ").strip().lower()
            if answer.startswith("r"):
                def note(d, _name=name):
                    noted[_name] = {"state": "noting", "old_sha256": d["old_sha256"],
                                    "new_sha256": d["new_sha256"]}
                    _write_progress(data_dir, progress)
                result = backup_rekey.reencrypt_backup(b.path, k0, k1, note)
                noted[name] = {"state": "reencrypted", "old_sha256": result["old_sha256"],
                               "new_sha256": result["new_sha256"]}
                _write_progress(data_dir, progress)
                _audit_short(data_dir, "credential_vault.compromised_backup_reencrypted",
                             "An old backup was re-encrypted with the new vault key",
                             {**_ids(progress), "backup": b.path.name})
                lines.append(f"Re-encrypted: {name}")
            elif answer.startswith("d"):
                sentence = f"delete {b.path.name}"
                typed = ask(f"Deleting {name} cannot be undone. Type `{sentence}` to delete it: ").strip()
                if typed != sentence:
                    noted[name] = {"state": "left"}
                    _write_progress(data_dir, progress)
                    lines.append(f"Not deleted (the text was not typed exactly), left for now: {name}")
                    continue
                backup_rekey.delete_backup(b.path)
                noted[name] = {"state": "deleted"}
                _write_progress(data_dir, progress)
                _audit_short(data_dir, "credential_vault.compromised_backup_deleted",
                             "An old backup under the compromised vault key was deleted",
                             {**_ids(progress), "backup": b.path.name})
                lines.append(f"Deleted: {name}")
            else:
                noted[name] = {"state": "left"}
                _write_progress(data_dir, progress)
                lines.append(f"Left for now (the compromised key cannot be retired while it is there): {name}")
        if unknown:
            lines.append("Backups that no known key opens (they cannot be checked; look at them yourself): "
                         + ", ".join(str(b.path) for b in unknown))
        lines.append("Folders searched for backups: " + ", ".join([str(data_dir)] + [str(a) for a in also])
                     + ". Copies you made elsewhere are not found; name more places with `--also <folder>`")
    return lines


# -- step 5: keychain and the list for the owner -----------------------------------------

def _keychain_and_owner_list(data_dir: Path, progress: dict, k0: str, ask: Callable[[str], str]) -> list[str]:
    import sqlite3

    from kompany.core import keychain_cleanup

    lines: list[str] = []
    steps = progress["steps"]
    if steps.get("keychain") not in ("deleted", "no"):
        with _file_lock_alone(data_dir):
            holds = keychain_cleanup.keychain_holds(k0)
            if holds == "yes":
                state, texts = keychain_cleanup.delete_leaked_entry(k0, data_dir, ask)
                if state == "deleted" and keychain_cleanup.keychain_holds(k0) != "no":
                    state = "unknown"
                    texts = list(texts) + ["the keychain was read again and the entry may still be there"]
                steps["keychain"] = state
                lines += list(texts)
            else:
                steps["keychain"] = holds
            _write_progress(data_dir, progress)
            _audit_short(data_dir, "credential_vault.compromised_keychain", "Keychain after a compromised vault key",
                         {**_ids(progress), "state": steps["keychain"]})
    keychain = steps.get("keychain")
    owner = ["For the owner:"]
    since = progress.get("started_at") or "the rotation"
    owner.append(f"- remote backups and exported bundles made before {since} were probably made with the "
                 f"compromised key {kr.key_id(progress['from'])}; Kompany cannot open or change them. Delete them "
                 "where they are kept, then make a new remote backup")
    if keychain == "unknown":
        owner.append("- the keychain could not be read, so it is not known whether it still holds the compromised "
                     f"key; unlock it and run `{RESUME_COMMAND}`")
    elif keychain in ("kept", "yes"):
        owner.append("- the keychain still holds the compromised key (not deleted); see the lines above, then run "
                     f"`{RESUME_COMMAND}`")
    conn = sqlite3.connect(f"file:{Path(data_dir) / 'kompany.db'}?mode=ro", uri=True, timeout=10)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM credential_vault ORDER BY name").fetchall()]
    finally:
        conn.close()
    owner.append("- stored credentials (names only): " + (", ".join(names) or "none") + ". " + PROVIDERS_TEXT)
    return lines + owner


# -- step 6: retire the compromised key (only in a --resume run) --------------------------

def boot_time() -> float | None:
    """When this computer last started (Linux ``/proc/stat``); ``None`` when unknown."""
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except OSError:
        return None
    return None


RESTART_LIST = ("the daemon, the remote read-only service (kompany-mcp-http), the desktop app, scheduled jobs and "
                "scripts that use the SDK")


def retire_sentence(replaced_at: float, rebooted: bool) -> str:
    when = datetime.fromtimestamp(replaced_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    restart = "" if rebooted else f"{RESTART_LIST} were all started again after {when}, and "
    return (f"I confirm that {restart}no start settings anywhere still set KOMPANY_VAULT_KEY to the compromised "
            "key")


def _retire_if_allowed(data_dir: Path, progress: dict, k0: str, k1: str, also: list[Path],
                       ask: Callable[[str], str]) -> list[str]:
    """Section 5 step 6: every condition, or a list of what is missing; K0 stays retiring then."""
    from kompany.core import keychain_cleanup, process_age
    from kompany.core.vault_admin import folder_alone
    from kompany.state import backup_rekey

    fp0 = progress["from"]
    k0_id = kr.key_id(fp0)
    missing: list[str] = []
    # 1. backups and keychain, looked at again
    left = [b for b in backup_rekey.find_backups(data_dir, also) if b.fingerprint == fp0 or b.opened_by == k0_id]
    if left:
        missing.append("backups still use it: " + ", ".join(str(b.path) for b in left))
    holds = keychain_cleanup.keychain_holds(k0)
    if holds == "yes":
        missing.append("the keychain still holds it")
    elif holds != "no":
        missing.append("the keychain could not be read, so it may still hold it")
    # 4. this program's own environment
    if os.environ.get("KOMPANY_VAULT_KEY", "").strip() == k0:
        missing.append("KOMPANY_VAULT_KEY in this program's environment is the compromised key; remove it from the "
                       "start settings")
    # 3. no program from before the key file was replaced
    replaced_at = progress["steps"].get("key_file_replaced_at") or os.stat(kr.key_file_path(data_dir)).st_mtime
    booted = boot_time()
    rebooted = booted is not None and booted > replaced_at
    if not rebooted:
        older = process_age.kompany_processes_started_before(replaced_at)
        if older is None:
            missing.append("the start times of the running programs cannot be read; restart the computer (the "
                           "safest way), then run the command again")
        elif older:
            missing.append("programs started before the key file was replaced still run: "
                           + ", ".join(f"{name} ({pid})" for pid, name in older) + ". Restart the computer, or stop "
                           "and start them again")
    if missing:
        return [f"The compromised key {k0_id} is not retired yet, it stays retiring:"] + [f"- {m}" for m in missing]
    sentence = retire_sentence(replaced_at, rebooted)
    if ask(("The computer was restarted after the key file was replaced. " if rebooted else
            "Restarting the computer is the safest way; without it, every Kompany program must have been started "
            "again. ") + f"To retire the compromised key {k0_id} for good, type:\n{sentence}\n> ").strip() != sentence:
        return [f"The sentence was not typed exactly; the compromised key {k0_id} stays retiring. Run "
                f"`{RESUME_COMMAND}` again"]
    # 2. the folder alone, every row opens with K1 (rows under another ring key are changed first)
    with folder_alone(data_dir) as held:
        conn = held.conn
        ring = kr.load_keyring(data_dir)
        if kr.db_fingerprint(conn) != progress["to"] or kr.current(ring)["fingerprint"] != progress["to"]:
            raise CompromisedRefused("the database or the key ring changed since the new key was set; run "
                                     "`kompany vault status`. Nothing was changed")
        rows = _rows(conn)
        others = [e for e in kr.usable(ring) if e["key"] != k1]
        fix, lost = [], []
        for name, token in rows:
            if _opens(k1, token):
                continue
            opener = next((e for e in others if _opens(e["key"], token)), None)
            if opener is None:
                lost.append(name)
            else:
                fix.append((name, Fernet(k1.encode()).encrypt(Fernet(opener["key"].encode()).decrypt(token))))
        if lost:
            return [f"The compromised key {k0_id} is not retired yet: {len(lost)} stored credentials open with no "
                    f"known key ({', '.join(lost)}). Set them again with `kompany credential-set <name>`, then run "
                    f"`{RESUME_COMMAND}`"]
        if fix:
            conn.execute("BEGIN IMMEDIATE")
            for name, token in fix:
                conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?", (token.decode(), name))
            conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                         ("credential_vault.rows_reencrypted", "Stored credentials under an older key were "
                          "encrypted with the current key", json.dumps({"names": [n for n, _ in fix],
                                                                        "current": kr.key_id(progress["to"])})))
            conn.execute("COMMIT")
        entry = kr.find(ring, fp0)
        entry["status"] = "retired"
        entry.pop("key", None)
        entry["retired_at"] = kr.now()
        kr.save_keyring(data_dir, ring)
        _audit_conn(conn, "credential_vault.key_retired", "The compromised vault key was retired; its key is "
                    "deleted", {**_ids(progress), "rebooted": rebooted})
    _progress_path(data_dir).unlink(missing_ok=True)
    return [f"The compromised key {k0_id} is retired: it is deleted from the key ring and is never used again. "
            "The rotation after the compromised key is finished"]


# -- at start (P1): a flow that did not begin -----------------------------------------------

def settle_at_start(data_dir: Path, progress: dict) -> list[str]:
    """Call with the folder held alone. Row L1: the ring was not changed, so the flow did not begin."""
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        return []
    if ring is None:
        return []
    entry = kr.find(ring, progress.get("from", ""))
    if entry is not None and entry["status"] == "retired":
        _progress_path(data_dir).unlink(missing_ok=True)  # row L9: the ring was written, only the file was left
        return ["the rotation after a compromised key is finished: the compromised key is retired"]
    if entry is not None and entry["status"] != "current":
        return []  # it began: the ring tells the state, the progress file stays for --resume
    saved = progress.get("saved_file")
    if saved and not any(f.get("path") == saved["path"] for f in ring.get("saved_files", [])):
        ring.setdefault("saved_files", []).append({**saved, "recorded_at": kr.now()})
        kr.save_keyring(data_dir, ring)
    _progress_path(data_dir).unlink(missing_ok=True)
    return ["the rotation after a compromised key did not begin; the key in use did not change. Run "
            "`kompany vault rotate-key --compromised` again"]


def unfinished_note(ring: dict | None) -> str | None:
    """The note every start shows while a compromised key is still retiring."""
    if ring and any(e["status"] == "retiring" for e in ring["keys"]):
        return (f"the rotation after a compromised key has not finished (the compromised key is still kept); run "
                f"`{RESUME_COMMAND}` with every Kompany program stopped")
    return None
