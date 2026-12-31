"""``kompany vault rotate-key``: the routine rotation (design v10, sections 4 and 7, table R1 to R8).

Kompany stopped, on the command line only:

0. check without changing anything: the folder alone (``vault_admin.folder_alone``:
   lock file, processes, guard, own descriptors, SQLite's exclusive lock until
   step 4 is done); the database's fingerprint, the ring's ``current`` and
   the key file agree; that key opens every stored credential; no
   unfinished flow; at most 10 previous keys;
1. the new key (asked before the lock): made by the program (default, shown
   only by its id; ``--save-new-key-to`` keeps a 0600 copy), ``--ask`` (hidden,
   twice), ``--from-stdin`` or ``--from-file`` (0600, yours). Never from the
   command line or the environment;
2. the progress file ``.vault-rotation.json``, then the ring: the new key
   ``current``, the old one ``previous``;
3. one database transaction (``synchronous=FULL``): every row under the new
   key, the new fingerprint, an audit row with the two ids; every row is
   opened once with the new key before the commit;
4. ``.vault-master.key`` replaced and read back; then SQLite's lock is released;
5. the keychain is looked at for the report only, never changed;
6. checked again the way a start checks; then the progress file goes.

After an error the state is read back (fingerprint, ring, key file) and
reported as it is; there is no step that turns the database back.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

PROGRESS_FILENAME = ".vault-rotation.json"
MAX_PREVIOUS = 10


class RotationRefused(RuntimeError):
    """Nothing was changed; the text says why."""


class RotationStopped(RuntimeError):
    """The rotation stopped after it began; the text says the real state and what to run."""


def progress_path(data_dir: Path) -> Path:
    return Path(data_dir) / PROGRESS_FILENAME


def read_progress(data_dir: Path) -> dict | None:
    try:
        return json.loads(progress_path(data_dir).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"flow": "unreadable"}


def write_progress(data_dir: Path, progress: dict) -> None:
    kr.write_private_atomic(progress_path(data_dir), json.dumps(progress, indent=2).encode("utf-8"))


# -- the new key -------------------------------------------------------------------------

def registered_data_folders() -> list[Path]:
    from kompany.config.workspaces import effective_data_dir, load_registry

    folders = []
    for entry in load_registry()["workspaces"].values():
        folder = Path(str(entry["data_dir"])).expanduser()
        folders += [folder, effective_data_dir(folder)]
    return folders


def new_key(*, ask: bool, from_stdin: bool, from_file: str | None) -> tuple[str, str]:
    """``(key, source)``; asked before any lock is taken."""
    if sum(bool(x) for x in (ask, from_stdin, from_file)) > 1:
        raise RotationRefused("give the new key in one way only; nothing was changed")
    if ask:
        first = getpass.getpass("New vault key (not shown): ").strip()
        if getpass.getpass("Once more: ").strip() != first:
            raise RotationRefused("the two entries differ; nothing was changed")
        return first, "asked"
    if from_stdin:
        return sys.stdin.readline().strip(), "standard input"
    if from_file:
        path = Path(from_file)
        kr.check_private(path)
        return path.read_text().strip(), "key file given"
    return Fernet.generate_key().decode("utf-8"), "generated"


def save_new_key(path_text: str, key: str, data_dir: Path) -> Path:
    """Keep a copy of a generated key (0600, new file, not in a data folder), fsync file and folder."""
    path = Path(path_text).expanduser().resolve()
    for folder in [Path(data_dir).resolve()] + [f.resolve() for f in registered_data_folders() if f.exists()]:
        if folder == path.parent or folder in path.parents:
            raise RotationRefused(f"{path} is inside the data folder {folder}, where backups and exports could "
                                  "take it along; choose another place. Nothing was changed")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # an existing file: refused
    with os.fdopen(fd, "w") as fh:
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    kr._fsync_folder(path.parent)
    return path


# -- the rotation ------------------------------------------------------------------------

def _state(data_dir: Path) -> dict:
    """Read back what is on disk: the database's key, the ring's current key, the key file."""
    import sqlite3

    out = {"database": None, "ring_current": None, "key_file": None}
    try:
        conn = sqlite3.connect(f"file:{Path(data_dir) / 'kompany.db'}?mode=ro", uri=True, timeout=10)
        try:
            out["database"] = kr.db_fingerprint(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    try:
        ring = kr.load_keyring(data_dir)
        out["ring_current"] = kr.current(ring)["fingerprint"] if ring else None
    except kr.KeyringError:
        pass
    file_key = kr.read_key_file(data_dir)
    out["key_file"] = key_fingerprint(file_key) if file_key and kr.is_valid_key(file_key) else None
    return out


def describe_state(data_dir: Path, old_fp: str, new_fp: str) -> str:
    s = _state(data_dir)
    if s["database"] == new_fp:
        tail = ("the database already uses the new key {new}; " + (
            "the key file holds it too. It is done" if s["key_file"] == new_fp else
            "the key file does not yet: the next start of Kompany corrects it (no command needed)"))
    elif s["database"] == old_fp:
        tail = ("the database still uses the old key {old}. Kompany keeps using it; run "
                "`kompany vault rotate-key` again")
    else:
        tail = "the database's key could not be read; run `kompany vault status`"
    return tail.format(new=kr.key_id(new_fp), old=kr.key_id(old_fp))


def rotate(data_dir: Path, *, ask: bool = False, from_stdin: bool = False, from_file: str | None = None,
           save_to: str | None = None) -> dict:
    from kompany.core.vault_admin import folder_alone
    from kompany.core.vault_start import _opens_all, _rows

    data_dir = Path(data_dir)
    if save_to and (ask or from_stdin or from_file):
        raise RotationRefused("--save-new-key-to only goes with a key that Kompany makes; nothing was changed")
    key1, source = new_key(ask=ask, from_stdin=from_stdin, from_file=from_file)
    if not kr.is_valid_key(key1):
        raise RotationRefused("the new key is not a valid vault key; nothing was changed")
    if (read_progress(data_dir) or {}).get("flow") == "compromised":
        raise RotationRefused("a rotation after a compromised key has not finished; run `kompany vault rotate-key "
                              "--compromised --resume` first. Nothing was changed")
    if read_progress(data_dir) is not None:
        raise RotationRefused("an earlier rotation has not finished; start Kompany once (it finishes or settles "
                              "it) or run `kompany vault status`. Nothing was changed")
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise RotationRefused(f"{exc}. Nothing was changed") from exc
    if ring is None:
        raise RotationRefused("this folder has no key ring yet; start Kompany once (it sets the ring up), then "
                              "rotate. Nothing was changed")
    if any(e["status"] == "retiring" for e in ring["keys"]):
        raise RotationRefused("a rotation after a compromised key has not finished; run `kompany vault rotate-key "
                              "--compromised --resume` first. Nothing was changed")
    fp1 = key_fingerprint(key1)
    if kr.find(ring, fp1) is not None:
        raise RotationRefused("the new key was used before in this folder; use a new one. Nothing was changed")
    if sum(1 for e in ring["keys"] if e["status"] == "previous") >= MAX_PREVIOUS:
        raise RotationRefused(f"there are already {MAX_PREVIOUS} previous keys; retire the ones no backup uses "
                              "(`kompany vault status`, `kompany vault retire-key <id>`) first. Nothing was changed")
    saved = None
    with folder_alone(data_dir) as held:
        conn = held.conn
        cur = kr.current(ring)
        key0, fp0 = cur["key"], cur["fingerprint"]
        if kr.db_fingerprint(conn) != fp0 or kr.read_key_file(data_dir) != key0:
            raise RotationRefused("the database, the key ring and the key file do not agree; start Kompany once "
                                  "(it settles that) and try again. Nothing was changed")
        rows = _rows(conn)
        if rows and not _opens_all(key0, rows):
            raise RotationRefused("not every stored credential opens with the current key (see `kompany doctor`); "
                                  "set those entries again first. Nothing was changed")
        progress = {"flow": "rotate", "from": fp0, "to": fp1, "started_at": datetime.now(UTC).isoformat()}
        if save_to:
            saved = save_new_key(save_to, key1, data_dir)
            progress["saved_file"] = {"path": str(saved), "id": kr.key_id(fp1)}
        write_progress(data_dir, progress)
        if saved:
            ring.setdefault("saved_files", []).append({"path": str(saved), "id": kr.key_id(fp1),
                                                       "recorded_at": kr.now()})
        cur["status"] = "previous"
        ring["keys"].append(kr.entry(key1, source, "current"))
        kr.save_keyring(data_dir, ring)
        try:
            _reencrypt(conn, key0, key1, rows, fp0, fp1)
            kr.write_key_file(data_dir, key1)
        except Exception as exc:
            raise RotationStopped(f"the rotation stopped ({type(exc).__name__}: {exc}): "
                                  + describe_state(data_dir, fp0, fp1)) from exc
    report = {"from": kr.key_id(fp0), "to": kr.key_id(fp1), "source": source,
              "saved_file": str(saved) if saved else None, "notes": []}
    report["notes"] += _keychain_report(key0)
    if os.environ.get("KOMPANY_VAULT_KEY", "").strip():
        report["notes"].append("KOMPANY_VAULT_KEY is still set: remove it from the start settings (0.1.40 would "
                               "use it instead of the key file)")
    s = _state(data_dir)
    if not (s["database"] == s["ring_current"] == s["key_file"] == fp1):
        raise RotationStopped("the check after the rotation does not agree: " + describe_state(data_dir, fp0, fp1))
    progress_path(data_dir).unlink()
    if saved:
        report["notes"].append(f"the new key is also in {saved}: store it in your password manager, check that it "
                               "is stored, then delete the file")
    return report


def _reencrypt(conn, key0: str, key1: str, rows, fp0: str, fp1: str) -> None:
    f0, f1 = Fernet(key0.encode()), Fernet(key1.encode())
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("BEGIN IMMEDIATE")
    try:
        new_rows = []
        for name, token in rows:
            new_rows.append((f1.encrypt(f0.decrypt(token)).decode("utf-8"), name))
        for ciphertext, name in new_rows:
            conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?", (ciphertext, name))
        for (name,) in conn.execute("SELECT name FROM credential_vault").fetchall():
            token = conn.execute("SELECT ciphertext FROM credential_vault WHERE name = ?", (name,)).fetchone()[0]
            f1.decrypt(token.encode("utf-8") if isinstance(token, str) else token)
        kr.write_db_fingerprint(conn, key1)
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     ("credential_vault.key_rotated", "Vault key rotated (routine)",
                      json.dumps({"from": kr.key_id(fp0), "to": kr.key_id(fp1), "entrance": "cli"})))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _keychain_report(old_key: str) -> list[str]:
    from kompany.state.keychain_probe import read_keychain

    answer = read_keychain()
    if answer["answer"] == "found":
        if answer.get("key") == old_key:
            return ["the keychain still holds an older key; another data folder may use it, so it is left as it is"]
        return []
    if answer["answer"] == "unknown":
        return [f"the keychain could not be looked at ({answer.get('why')})"]
    return []


# -- at start: a rotation that was cut off (R2 to R8, K1 to K3) ----------------------------

def settle_at_start(data_dir: Path, db) -> list[str]:
    """Finish or settle a cut-off routine rotation; call with the folder held alone. Returns notes."""
    notes = []
    data_dir = Path(data_dir)
    for leftover in list(data_dir.glob(kr.KEYRING_FILENAME + ".tmp-*")) + list(
            data_dir.glob(kr.KEY_FILENAME + ".tmp-*")):
        aside = leftover.with_name(leftover.name.replace(".tmp-", ".interrupted-"))
        os.replace(leftover, aside)
        notes.append(f"a half-written file was kept aside for a person to look at: {aside.name}")
    progress = read_progress(data_dir)
    if progress is None or progress.get("flow") != "rotate":
        return notes
    fp_db = kr.db_fingerprint(db)
    ring = kr.load_keyring(data_dir)
    saved = progress.get("saved_file")
    if ring is not None and saved and not any(f.get("path") == saved["path"] for f in ring.get("saved_files", [])):
        ring.setdefault("saved_files", []).append({**saved, "recorded_at": kr.now()})
        kr.save_keyring(data_dir, ring)
    if fp_db == progress.get("to"):
        notes.append("the vault key rotation that was cut off had already changed the database; it is finished now")
    else:
        notes.append("the last vault key rotation did not take effect; the old key is still in use. Run "
                     "`kompany vault rotate-key` again")
    progress_path(data_dir).unlink()
    return notes
