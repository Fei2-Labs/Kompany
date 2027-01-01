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
        try:
            kr.check_private(path)
            return path.read_text().strip(), "key file given"
        except FileNotFoundError as exc:
            raise RotationRefused(f"{path} does not exist. Nothing was changed") from exc
        except kr.KeyringError as exc:
            raise RotationRefused(f"{exc}. Nothing was changed") from exc
        except OSError as exc:
            raise RotationRefused(f"{path} cannot be read ({exc.strerror}). Nothing was changed") from exc
    return Fernet.generate_key().decode("utf-8"), "generated"


def check_save_path(path_text: str, data_dir: Path) -> Path:
    """Where a copy of a generated key may go: a new file outside every data folder (nothing is written)."""
    path = Path(path_text).expanduser().resolve()
    for folder in [Path(data_dir).resolve()] + [f.resolve() for f in registered_data_folders() if f.exists()]:
        if folder == path.parent or folder in path.parents:
            raise RotationRefused(f"{path} is inside the data folder {folder}, where backups and exports could "
                                  "take it along; choose another place. Nothing was changed")
    if path.exists() or path.is_symlink():
        raise RotationRefused(f"{path} already exists; Kompany writes the copy only into a new file. Nothing was "
                              "changed")
    if not path.parent.is_dir():
        raise RotationRefused(f"the folder {path.parent} does not exist. Nothing was changed")
    return path


def save_new_key(path_text: str, key: str, data_dir: Path) -> Path:
    """Keep a copy of a generated key (0600, new file, not in a data folder), fsync file and folder."""
    path = check_save_path(path_text, data_dir)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # an existing file: refused
    except FileExistsError as exc:
        raise RotationRefused(f"{path} already exists; Kompany writes the copy only into a new file") from exc
    with os.fdopen(fd, "w") as fh:
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    kr._fsync_folder(path.parent)
    return path


def enough_space(data_dir: Path, times: int = 2) -> str | None:
    """``None`` when the disk has room (``times`` the database, plus 10 MB); else why not."""
    import shutil

    size = 0
    for name in ("kompany.db", "kompany.db-wal"):
        try:
            size += os.stat(Path(data_dir) / name).st_size  # stat only: SQLite's lock may be held
        except FileNotFoundError:
            pass
    need = times * size + 10 * 1024 * 1024
    free = shutil.disk_usage(data_dir).free
    if free < need:
        return (f"there is not enough free disk space in {data_dir} ({free // (1024 * 1024)} MB free, about "
                f"{need // (1024 * 1024) + 1} MB needed)")
    return None


# -- the rotation ------------------------------------------------------------------------

def _state(data_dir: Path) -> dict:
    """Read back what is on disk: the database's key, the ring's current key, the key file."""
    import sqlite3

    out = {"database": None, "ring_current": None, "key_file": None}
    try:
        conn = sqlite3.connect(kr.sqlite_uri(Path(data_dir) / "kompany.db"), uri=True, timeout=10)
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
            "the key ring and the key file hold it too. The rotation took effect; the next start of Kompany "
            "finishes the rest (no command needed)" if s["key_file"] == new_fp and s["ring_current"] == new_fp else
            "the key file does not yet: the next start of Kompany corrects it (no command needed)"))
    elif s["database"] == old_fp:
        tail = ("the database still uses the old key {old}. Kompany keeps using it; run "
                "`kompany vault rotate-key` again")
    else:
        tail = "the database's key could not be read; run `kompany vault status`"
    return tail.format(new=kr.key_id(new_fp), old=kr.key_id(old_fp))


def _checks(data_dir: Path, ring: dict | None, fp1: str) -> None:
    """Everything that refuses before a change; run before the lock (early answer) and again inside it."""
    progress = read_progress(data_dir)
    if (progress or {}).get("flow") == "compromised":
        raise RotationRefused("a rotation after a compromised key has not finished; run `kompany vault rotate-key "
                              "--compromised --resume` first. Nothing was changed")
    if progress is not None:
        raise RotationRefused("an earlier rotation has not finished; start Kompany once (it finishes or settles "
                              "it) or run `kompany vault status`. Nothing was changed")
    if ring is None:
        raise RotationRefused("this folder has no key ring yet; start Kompany once (it sets the ring up), then "
                              "rotate. Nothing was changed")
    if any(e["status"] == "retiring" for e in ring["keys"]):
        raise RotationRefused("a rotation after a compromised key has not finished; run `kompany vault rotate-key "
                              "--compromised --resume` first. Nothing was changed")
    if kr.find(ring, fp1) is not None:
        raise RotationRefused("the new key was used before in this folder; use a new one. Nothing was changed")
    if sum(1 for e in ring["keys"] if e["status"] == "previous") >= MAX_PREVIOUS:
        raise RotationRefused(f"there are already {MAX_PREVIOUS} previous keys; retire the ones no backup uses "
                              "(`kompany vault status`, `kompany vault retire-key <id>`) first. Nothing was changed")


def _load_ring(data_dir: Path) -> dict | None:
    try:
        return kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise RotationRefused(f"{exc}. Nothing was changed") from exc
    except OSError as exc:
        raise RotationRefused(f"the key ring cannot be read ({type(exc).__name__}: {exc}). Nothing was changed") \
            from exc


def _done_anyway(data_dir: Path, fp1: str) -> None:
    """After an error late in the rotation: when the disk shows the new key everywhere, the progress file goes."""
    try:
        s = _state(data_dir)
        if s["database"] == s["ring_current"] == s["key_file"] == fp1:
            progress_path(data_dir).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 — the next start settles it instead
        pass


def rotate(data_dir: Path, *, ask: bool = False, from_stdin: bool = False, from_file: str | None = None,
           save_to: str | None = None) -> dict:
    from kompany.core.data_folder import FolderBusy, FolderInUse
    from kompany.core.vault_admin import VaultCommandRefused, folder_alone
    from kompany.core.vault_start import _opens, _rows
    from kompany.state.db_guard import DescriptorCheckFailed, GuardedFileOpened

    data_dir = Path(data_dir)
    if save_to and (ask or from_stdin or from_file):
        raise RotationRefused("--save-new-key-to only goes with a key that Kompany makes; nothing was changed")
    key1, source = new_key(ask=ask, from_stdin=from_stdin, from_file=from_file)
    if not kr.is_valid_key(key1):
        raise RotationRefused("the new key is not a valid vault key; nothing was changed")
    fp1 = key_fingerprint(key1)
    _checks(data_dir, _load_ring(data_dir), fp1)  # an early answer; repeated with the folder alone
    if save_to:
        check_save_path(save_to, data_dir)
    saved = None
    began = False
    fp0 = None
    progress = None
    try:
        with folder_alone(data_dir) as held:
            conn = held.conn
            ring = _load_ring(data_dir)  # read again with the folder alone: another key command may have run
            _checks(data_dir, ring, fp1)
            cur = kr.current(ring)
            key0, fp0 = cur["key"], cur["fingerprint"]
            if kr.db_fingerprint(conn) != fp0 or kr.read_key_file(data_dir) != key0:
                raise RotationRefused("the database, the key ring and the key file do not agree; start Kompany "
                                      "once (it settles that) and try again. Nothing was changed")
            rows = _rows(conn)
            closed = [name for name, token in rows if not _opens(key0, token)]
            if closed:
                older = [e["key"] for e in kr.usable(ring) if e["key"] != key0]
                changeable = [n for n, t in rows if n in closed and any(_opens(k, t) for k in older)]
                lost = [n for n in closed if n not in changeable]
                parts = []
                if lost:
                    parts.append(f"no known key opens {', '.join(lost)}: set them again with `kompany "
                                 "credential-set <name>`")
                if changeable:
                    parts.append(f"{', '.join(changeable)} still use an older key of the ring: start Kompany once "
                                 "with no other Kompany program open, and they are changed")
                raise RotationRefused("not every stored credential opens with the current key; " + "; ".join(parts)
                                      + ". Nothing was changed")
            space = enough_space(data_dir)
            if space:
                raise RotationRefused(f"{space}. Nothing was changed")
            progress = {"flow": "rotate", "from": fp0, "to": fp1, "started_at": datetime.now(UTC).isoformat()}
            if save_to:
                target = check_save_path(save_to, data_dir)
                progress["saved_file"] = {"path": str(target), "id": kr.key_id(fp1)}
            write_progress(data_dir, progress)  # the path is named before the copy is written
            began = True
            if save_to:
                try:
                    saved = save_new_key(save_to, key1, data_dir)
                except RotationRefused:
                    progress_path(data_dir).unlink(missing_ok=True)
                    raise
                ring.setdefault("saved_files", []).append({"path": str(saved), "id": kr.key_id(fp1),
                                                           "recorded_at": kr.now()})
            cur["status"] = "previous"
            ring["keys"].append(kr.entry(key1, source, "current"))
            kr.save_keyring(data_dir, ring)
            _reencrypt(conn, key0, key1, rows, fp0, fp1)
            kr.set_key_file(data_dir, key1)
    except RotationRefused:
        raise
    except Exception as exc:
        if not began and isinstance(exc, (FolderInUse, FolderBusy, VaultCommandRefused, DescriptorCheckFailed,
                                          GuardedFileOpened)):
            raise  # these say themselves why, and that nothing was changed
        if not began:
            raise RotationStopped(f"the rotation stopped before it changed anything ({type(exc).__name__}: {exc}); "
                                  "the old key is still in use") from exc
        note = _saved_after_error_rotate(data_dir, progress)[0]
        text = describe_state(data_dir, fp0, fp1) + (f". {note}" if note else "")
        _done_anyway(data_dir, fp1)
        raise RotationStopped(f"the rotation stopped ({type(exc).__name__}: {exc}): " + text) from exc
    report = {"from": kr.key_id(fp0), "to": kr.key_id(fp1), "source": source,
              "saved_file": str(saved) if saved else None, "notes": []}
    try:
        report["notes"] += _keychain_report(key0, data_dir, {"from": kr.key_id(fp0), "to": kr.key_id(fp1)}, key1)
    except Exception as exc:  # the keychain is only looked at for the report; the rotation is done
        report["notes"].append(f"the keychain was not looked at ({type(exc).__name__})")
    if os.environ.get("KOMPANY_VAULT_KEY", "").strip():
        report["notes"].append("KOMPANY_VAULT_KEY is still set: remove it from the start settings (0.1.40 would "
                               "use it instead of the key file)")
    try:
        s = _state(data_dir)
        if not (s["database"] == s["ring_current"] == s["key_file"] == fp1):
            raise RotationStopped("the check after the rotation does not agree: "
                                  + describe_state(data_dir, fp0, fp1))
        progress_path(data_dir).unlink()
    except RotationStopped:
        raise
    except Exception as exc:
        note = _saved_after_error_rotate(data_dir, progress)[0]
        text = describe_state(data_dir, fp0, fp1) + (f". {note}" if note else "")
        _done_anyway(data_dir, fp1)
        raise RotationStopped(f"the rotation stopped at its last check ({type(exc).__name__}: {exc}): "
                              + text) from exc
    if saved:
        report["notes"].append(f"the new key is also in {saved}: store it in your password manager, check that it "
                               "is stored, then delete the file")
    return report


def _saved_copy_state(path: Path, expected_fp: str) -> str:
    """``same``, ``different``, ``missing`` or ``unreadable`` for the copy saved under ``--save-new-key-to``."""
    try:
        if not path.exists():
            return "missing"
        text = path.read_text().strip()
    except OSError:
        return "unreadable"
    if not kr.is_valid_key(text):
        return "different"
    return "same" if key_fingerprint(text) == expected_fp else "different"


def _saved_after_error_rotate(data_dir: Path, progress: dict | None) -> tuple[str, bool]:
    """Read the real state after an error and decide the routine flow's saved copy (design section 7)."""
    if not progress or not progress.get("saved_file"):
        return "", False
    saved = progress["saved_file"]
    path, expected, old = Path(saved["path"]), progress.get("to", ""), progress.get("from", "")
    state = _state(data_dir)
    if state["database"] == expected:
        return (f"The copy {path} holds the new key {kr.key_id(expected)}: store it in your password manager, "
                "check that it is stored, then delete the file"), False
    if state["database"] == old:
        what = _saved_copy_state(path, expected)
        if what == "missing":
            progress_path(data_dir).unlink(missing_ok=True)
            return "", True
        if what == "same":
            try:
                path.unlink()
                kr._fsync_folder(path.parent)
            except OSError as exc:
                return f"The unused copy {path} could not be deleted ({exc.strerror}); it was left as it is", False
            progress_path(data_dir).unlink(missing_ok=True)
            return (f"The database still uses the old key {kr.key_id(old)}; the unused copy {path} "
                    f"(key {kr.key_id(expected)}) was deleted"), True
        if what == "different":
            return (f"The copy {path} holds another key than the generated one ({kr.key_id(expected)}); "
                    "it was left as it is"), False
        return f"The copy {path} could not be read; it was left as it is", False
    return (f"The copy {path} holds key {kr.key_id(expected)}; whether the database uses it could not be read, "
            "so the file was left as it is"), False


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


def _keychain_report(old_key: str, data_dir: Path | None = None, ids: dict | None = None,
                     new_key: str | None = None) -> list[str]:
    """Look at the keychain for the report only (never changed); an audit row says what was found."""
    from kompany.state.keychain_probe import read_keychain

    answer = read_keychain()
    if answer["answer"] == "found":
        found = answer.get("key")
        state = "old-key" if found == old_key else "current" if new_key is not None and found == new_key \
            else "other-key"
        notes = (["the keychain still holds an older key; another data folder may use it, so it is left as it is"]
                 if state != "current" else [])
    elif answer["answer"] == "unknown":
        state = "not-looked-at"
        notes = [f"the keychain was not looked at: it could not be read ({answer.get('why')})"]
    else:
        state, notes = "none", []
    if data_dir is not None:
        _audit_short(data_dir, "credential_vault.keychain_looked_at", "Keychain after a vault key rotation",
                     {"state": state, **(ids or {})})
    return notes


def _audit_short(data_dir: Path, event: str, action: str, detail: dict) -> None:
    import sqlite3

    conn = sqlite3.connect(str(Path(data_dir) / "kompany.db"), timeout=10)
    try:
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     (event, action, json.dumps(detail)))
        conn.commit()
    finally:
        conn.close()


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
    for leftover in data_dir.glob(PROGRESS_FILENAME + ".tmp-*"):  # holds no key: removed
        leftover.unlink(missing_ok=True)
        if not progress_path(data_dir).exists():
            notes.append("the last vault key rotation did not begin; the key in use did not change")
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
    elif ring is not None and kr.find(ring, progress.get("to", "")) is None:
        notes.append("the last vault key rotation did not begin; the key in use did not change. Run "
                     "`kompany vault rotate-key` again")
    else:
        notes.append("the last vault key rotation did not take effect; the old key is still in use. Run "
                     "`kompany vault rotate-key` again")
    progress_path(data_dir).unlink()
    return notes
