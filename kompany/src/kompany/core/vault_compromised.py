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

import contextlib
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
PROVIDERS_TEXT = ("These must each be revoked and issued again at their provider. That is the real remedy: changing "
                  "the vault key and the backups only adds to it, and the old content of a replaced file can stay on "
                  "the disk")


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
    mine: dict = {}
    if resume:
        progress, k0, k1 = _resume_state(data_dir)
        if progress is None:
            return [k0]  # already retired: the text says so
        mine = {"flow": FLOW, "from": progress.get("from"), "to": progress.get("to"),
                "started_at": progress.get("started_at")}
    else:
        begin_lines: list[str] = []
        try:
            progress, k0, k1, begin_lines = _begin(data_dir, source, mine)
        except (CompromisedRefused, CompromisedStopped) as exc:
            now = _read_progress(data_dir)
            note = _saved_after_error(data_dir, now, mine)[0] if now and now.get("flow") == FLOW else ""
            if note and note not in str(exc):
                raise type(exc)(f"{exc} {note}") from exc
            raise
        except Exception as exc:
            now = _read_progress(data_dir)
            if now is None:
                raise  # nothing was written: the lock, the process check or the disk says why itself
            note = _saved_after_error(data_dir, now, mine)[0]
            state = (describe_state(data_dir, now) if now and now.get("from") else
                     "Run `kompany vault status` to see the state")
            if note:
                state = f"{state}. {note}"
            raise CompromisedStopped(f"the rotation after a compromised key stopped ({type(exc).__name__}: {exc}). "
                                     + state) from exc
        mine = {"flow": FLOW, "from": progress.get("from"), "to": progress.get("to"),
                "started_at": progress.get("started_at")}
        lines += begin_lines
        lines.append(f"The live database uses the new key {kr.key_id(progress['to'])} (source: "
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
    except (CompromisedRefused, CompromisedStopped) as exc:
        note = _saved_after_error(data_dir, progress, mine)[0]
        if note and note not in str(exc):
            raise type(exc)(f"{exc} {note}") from exc
        raise
    except Exception as exc:
        # A lock refusal says "Nothing was changed"; that is true for its step only.
        text = str(exc).replace("Nothing was changed", "This step changed nothing").replace(
            "nothing was changed", "this step changed nothing")
        note = _saved_after_error(data_dir, progress, mine)[0]
        state = describe_state(data_dir, progress) + (f". {note}" if note else "")
        raise CompromisedStopped(f"the rotation after a compromised key stopped ({type(exc).__name__}: {text}). "
                                 + state) from exc
    if os.environ.get("KOMPANY_VAULT_KEY", "").strip():
        lines.append("KOMPANY_VAULT_KEY is still set: remove it from the start settings (0.1.40 would use it "
                     "instead of the key file)")
    return lines


def describe_state(data_dir: Path, progress: dict) -> str:
    """What is on disk now, read back (never guessed from where the error came from)."""
    from kompany.core.vault_rotate import _state

    s = _state(data_dir)
    old, new = progress["from"], progress["to"]
    if s["database"] == new:
        old_status = _key_status(data_dir, old)
        if old_status == "retired":
            text = (f"The database already uses the new key {kr.key_id(new)}"
                    + ("" if s["key_file"] == new else "; the key file does not yet (the next start corrects it)")
                    + f". The compromised key {kr.key_id(old)} is retired: its key is deleted from the key ring and "
                    "the rotation after it is finished")
        elif old_status == "retiring":
            text = (f"The database already uses the new key {kr.key_id(new)}"
                    + ("" if s["key_file"] == new else "; the key file does not yet (the next start corrects it)")
                    + f". The compromised key {kr.key_id(old)} is still kept as retiring. Run `{RESUME_COMMAND}`")
        else:
            text = (f"The database already uses the new key {kr.key_id(new)}"
                    + ("" if s["key_file"] == new else "; the key file does not yet (the next start corrects it)")
                    + f". The compromised key {kr.key_id(old)} is not in the key ring (or the ring cannot be read); "
                    "run `kompany vault status`")
    elif s["database"] == old:
        if s["ring_current"] == new:
            text = (f"The database still uses the compromised key {kr.key_id(old)}; Kompany does not start until "
                    f"`{RESUME_COMMAND}` has run (no key has to be entered again)")
        else:
            text = (f"The database and the key ring still use {kr.key_id(old)}; the rotation did not begin. Run "
                    "`kompany vault rotate-key --compromised` again")
    else:
        text = "The database's key could not be read; run `kompany vault status`"
    return text


def _key_status(data_dir: Path, fingerprint: str) -> str | None:
    """The status of one key in the ring on disk, ``None`` when it cannot be read or is not there."""
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError:
        return None
    entry = kr.find(ring, fingerprint) if ring else None
    return entry["status"] if entry else None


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


def _settle_stale_saved(data_dir: Path, stale: dict) -> tuple[str, bool]:
    """A rotation that did not begin left a saved copy: delete it only when it is the key it was made for."""
    saved = stale.get("saved_file") or {}
    path_text = saved.get("path")
    if not path_text:
        return "", False
    path, expected = Path(path_text), stale.get("to", "")
    what = _saved_copy_state(path, expected)
    if what == "missing":
        return "", False
    if what == "different":
        return (f"The copy {path} from the rotation that did not begin holds another key than "
                f"{kr.key_id(expected)}; it was left as it is"), False
    if what == "unreadable":
        return f"The copy {path} from the rotation that did not begin cannot be read; it was left as it is", False
    try:
        path.unlink()
        kr._fsync_folder(path.parent)
    except OSError as exc:
        return f"The copy {path} from the rotation that did not begin could not be deleted ({exc.strerror})", False
    return f"The unused copy {path} of key {kr.key_id(expected)} from the rotation that did not begin was deleted", True


def _same_progress(progress: dict | None, mine: dict | None) -> bool:
    """Is ``progress`` on disk the one this run wrote (flow, from, to and started_at)?"""
    if not isinstance(progress, dict) or not isinstance(mine, dict) or not mine:
        return False
    return all(progress.get(key) == mine.get(key) for key in ("flow", "from", "to", "started_at"))


def _saved_after_error(data_dir: Path, progress: dict, mine: dict | None = None) -> tuple[str, bool]:
    """Read the real state after an error and decide the saved copy (design section 7 table).

    Only the progress file this run wrote may be cleaned or removed (B1-C4); cleanup takes the folder's lock.
    """
    from kompany.core.vault_rotate import _state

    if mine is not None and not _same_progress(progress, mine):
        return "", False
    saved = progress.get("saved_file") or {}
    path_text = saved.get("path")
    if not path_text:
        return "", False
    path = Path(path_text)
    expected, old = progress.get("to", ""), progress.get("from", "")
    state = _state(data_dir)
    if state["database"] == old and state["ring_current"] == old:
        own = mine if mine is not None else progress
        try:
            with _file_lock_alone(data_dir):
                latest = _read_progress(data_dir)
                if not _same_progress(latest, own):
                    return (f"The copy {path} was left as it is: another rotation has started meanwhile"), False
                what = _saved_copy_state(path, expected)
                if what == "missing":
                    _progress_path(data_dir).unlink(missing_ok=True)
                    return "", True
                if what == "same":
                    try:
                        path.unlink()
                        kr._fsync_folder(path.parent)
                    except OSError as exc:
                        return (f"The unused copy {path} could not be deleted ({exc.strerror}); "
                                "it was left as it is"), False
                    _progress_path(data_dir).unlink(missing_ok=True)
                    return (f"The database and the key ring still use {kr.key_id(old)}; the unused copy {path} "
                            f"(key {kr.key_id(expected)}) was deleted"), True
                if what == "different":
                    return (f"The copy {path} holds another key than the generated one ({kr.key_id(expected)}); "
                            "it was left as it is"), False
                return f"The copy {path} could not be read; it was left as it is", False
        except Exception as exc:  # noqa: BLE001 — the data folder is in use or cannot be locked
            return f"The copy {path} was left as it is: the data folder cannot be locked ({type(exc).__name__})", False
    if state["database"] == expected:
        return (f"The copy {path} holds the new key {kr.key_id(expected)}: store it in your password manager, "
                "check that it is stored, then delete the file"), False
    if state["ring_current"] == expected:
        return (f"The copy {path} holds the new key {kr.key_id(expected)}; the rotation has not finished, so the "
                "copy is kept and the key stays usable"), False
    return (f"The copy {path} holds key {kr.key_id(expected)}; whether the database uses it could not be read, "
            "so the file was left as it is"), False


def _begin(data_dir: Path, source: dict, mine: dict | None = None) -> tuple[dict, str, str, list[str]]:
    """Checks that change nothing, the new key, then the progress file and the ring (step 1)."""
    from kompany.core.vault_admin import folder_alone
    from kompany.core.vault_rotate import RotationRefused, check_save_path, enough_space, new_key, save_new_key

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
    fp1 = key_fingerprint(k1)
    _refuse_first(data_dir, fp1)  # an early answer; repeated with the folder alone
    if save_to:
        _plain(check_save_path, save_to, data_dir)
    with folder_alone(data_dir) as held:
        ring = _refuse_first(data_dir, fp1)
        space = enough_space(data_dir, times=4)
        if space:
            raise CompromisedRefused(f"{space}. Nothing was changed")
        conn = held.conn
        cur = kr.current(ring)
        k0, fp0 = cur["key"], cur["fingerprint"]
        if kr.db_fingerprint(conn) != fp0 or kr.read_key_file(data_dir) != k0:
            raise CompromisedRefused("the database, the key ring and the key file do not agree; start Kompany once "
                                     "(it settles that) and try again. Nothing was changed")
        rows = _rows(conn)
        bad = [n for n, t in rows if not _opens(k0, t)]
        if bad:
            raise CompromisedRefused(f"these stored credentials do not open with the current key: {', '.join(bad)}. "
                                     "Start Kompany once with no other Kompany program open (it changes the ones "
                                     "under an older key of the ring), and set the others again with `kompany "
                                     "credential-set <name>`. Nothing was changed")
        begin_lines: list[str] = []
        stale = _read_progress(data_dir)
        if stale and stale.get("flow") == FLOW:
            old_entry = kr.find(ring, stale.get("from", "")) if stale.get("from") else None
            new_entry = kr.find(ring, stale.get("to", "")) if stale.get("to") else None
            if old_entry is not None and old_entry["status"] == "current" and new_entry is None:
                if stale.get("to") == fp1 and stale.get("saved_file"):
                    # B1-C5: the new key is the same key as in the old copy (from_file): keep the copy.
                    old_saved = stale["saved_file"]
                    old_path = Path(old_saved.get("path", ""))
                    what = _saved_copy_state(old_path, fp1) if old_saved.get("path") else "missing"
                    if what == "same":
                        if not any(f.get("path") == old_saved["path"] for f in ring.setdefault("saved_files", [])):
                            ring["saved_files"].append({**old_saved, "recorded_at": kr.now()})
                        begin_lines.append(f"The copy {old_path} holds the new key {kr.key_id(fp1)}: it is kept")
                    elif what == "different":
                        begin_lines.append(f"The copy {old_path} from the earlier attempt holds another key; "
                                           "it was left as it is")
                    elif what == "unreadable":
                        begin_lines.append(f"The copy {old_path} from the earlier attempt cannot be read; "
                                           "it was left as it is")
                else:
                    note, _deleted = _settle_stale_saved(data_dir, stale)
                    if note:
                        begin_lines.append(note)
        progress = {"flow": FLOW, "from": fp0, "to": fp1, "started_at": datetime.now(UTC).isoformat(),
                    "source": origin, "steps": {}, "backups": {}}
        if mine is not None:
            mine.update({"flow": FLOW, "from": fp0, "to": fp1, "started_at": progress["started_at"]})
        if save_to:
            target = _plain(check_save_path, save_to, data_dir)
            progress["saved_file"] = {"path": str(target), "id": kr.key_id(fp1)}
        _write_progress(data_dir, progress)  # the path is named before the copy is written
        if save_to:
            try:
                saved = save_new_key(save_to, k1, data_dir)
            except RotationRefused as exc:
                _progress_path(data_dir).unlink(missing_ok=True)
                raise CompromisedRefused(f"{exc}. Nothing was changed") from exc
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
    return progress, k0, k1, begin_lines


def _plain(function, *args):
    """Call a check of the routine rotation; its refusal becomes this flow's refusal."""
    from kompany.core.vault_rotate import RotationRefused

    try:
        return function(*args)
    except RotationRefused as exc:
        raise CompromisedRefused(str(exc)) from exc


def _refuse_first(data_dir: Path, fp1: str) -> dict:
    """Everything that refuses before a change; returns the ring. (At most 10 previous keys does not apply here.)"""
    progress = _read_progress(data_dir)
    if progress is not None and progress.get("flow") != FLOW:
        raise CompromisedRefused("another flow (an import or a routine rotation) has not finished; start Kompany "
                                 "once first (it finishes or settles it). Nothing was changed")
    try:
        ring = kr.load_keyring(data_dir)
    except kr.KeyringError as exc:
        raise CompromisedRefused(f"{exc}. Nothing was changed") from exc
    if ring is None:
        raise CompromisedRefused("this folder has no key ring yet; start Kompany once (it sets the ring up), then "
                                 "run the command again. Nothing was changed")
    if progress is not None:
        old = kr.find(ring, progress.get("from", "")) if progress.get("from") else None
        new = kr.find(ring, progress.get("to", "")) if progress.get("to") else None
        began = new is not None or (old is not None and old["status"] != "current")
        if began:
            raise CompromisedRefused(f"a rotation after a compromised key has not finished; run `{RESUME_COMMAND}`. "
                                     "Nothing was changed")
        # The progress file exists but the ring was not written (row L1): the flow did not begin; a new run may
        # start again and overwrite the stale progress file.
    if any(e["status"] == "retiring" for e in ring["keys"]):
        raise CompromisedRefused(f"a rotation after a compromised key has not finished; run `{RESUME_COMMAND}`. "
                                 "Nothing was changed")
    if kr.find(ring, fp1) is not None:
        raise CompromisedRefused("the new key was used before in this folder; use a new one. Nothing was changed")
    return ring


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
        if not retiring:
            return None, "no rotation after a compromised key is unfinished in this folder; nothing was changed", None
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
    from kompany.core.vault_admin import folder_alone

    if steps.get("new_backup_checked"):
        # Later cut-offs (L4 and after): the key file is still always a copy of the current key.
        with folder_alone(data_dir) as held:
            _ensure_key_file(data_dir, progress, k1, held.conn)
        return
    with folder_alone(data_dir) as held:
        _reencrypt_live(data_dir, held.conn, progress, k0, k1)
        _new_backup(data_dir, held.conn, progress, k1)
    lines.append(f"The live database uses the new key {kr.key_id(progress['to'])}; a new backup was made and "
                 "checked")


def _ensure_key_file(data_dir: Path, progress: dict, k1: str, conn) -> None:
    """Make .vault-master.key a copy of the current key K1 (section 10); update the replaced time if it changed."""
    steps = progress.setdefault("steps", {})
    if kr.read_key_file(data_dir) != k1:
        kr.set_key_file(data_dir, k1)
        steps["key_file_replaced_at"] = time.time()
        _write_progress(data_dir, progress)
        return
    if "key_file_replaced_at" not in steps:
        try:
            steps["key_file_replaced_at"] = os.stat(kr.key_file_path(data_dir)).st_mtime
        except OSError:
            steps["key_file_replaced_at"] = time.time()
        _write_progress(data_dir, progress)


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
    elif fp_db == fp1:
        # A cut-off resume: an old program may have written a row under another ring key (K0) meanwhile.
        ring = kr.load_keyring(data_dir)
        if ring is not None:
            conn.execute("PRAGMA synchronous=FULL")
            lost = _all_rows_to_the_new_key(conn, ring, progress, k1)
            if lost:
                raise CompromisedRefused(f"{len(lost)} stored credentials open with no known key "
                                         f"({', '.join(lost)}); set them again with `kompany credential-set <name>` "
                                         "first. Nothing was changed in the database")
    else:
        raise CompromisedRefused(f"the database uses key {kr.key_id(fp_db) if fp_db else 'none'}, neither the "
                                 "compromised nor the new one; run `kompany vault status`. Nothing was changed")
    steps.setdefault("database", kr.now())
    _write_progress(data_dir, progress)
    _ensure_key_file(data_dir, progress, k1, conn)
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
    # immutable: no -shm/-wal is left beside the new backup (it would look like a live database).
    check = sqlite3.connect(kr.sqlite_uri(meta["path"], "mode=ro&immutable=1"), uri=True)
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

def _has_fingerprint(path: Path) -> bool:
    """Does the file, or its check file, say which key it uses?"""
    import sqlite3

    from kompany.state import backup_rekey

    if backup_rekey.sidecar_of(path) is not None:
        return True
    conn = sqlite3.connect(kr.sqlite_uri(path, "mode=ro&immutable=1"), uri=True)
    try:
        return kr.db_fingerprint(conn) is not None
    finally:
        conn.close()


def _finish_cut_off_backups(data_dir: Path, progress: dict, ask: Callable[[str], str]) -> None:
    """Backups whose replacement was noted: decided from their SHA-256 now (rows L6b, L7a to L7c)."""
    from kompany.state import backup_rekey

    for path_text, record in progress["backups"].items():
        if record.get("state") != "noting":
            continue
        path = Path(path_text)
        if not path.is_file():
            # Row L7c: not found may mean an unmounted disk: a person confirms in writing that it is deleted.
            sentence = f"{path} is deleted"
            typed = (ask(f"The backup {path} noted before is not found: maybe its disk is not mounted. If it is "
                         f"deleted for good, type exactly: {sentence}\n> ") or "").strip()
            if typed != sentence:
                raise CompromisedStopped(
                    f"The backup {path} noted before is not found: maybe its disk is not mounted. Type exactly "
                    f"`{sentence}` when it is deleted for good, then run `{RESUME_COMMAND}`")
            with contextlib.suppress(Exception):
                backup_rekey.delete_backup(path)
            record["state"] = "deleted"
            record["not_found_confirmed_deleted"] = True
            _write_progress(data_dir, progress)
            _audit_short(data_dir, "credential_vault.compromised_backup_deleted",
                         "An old backup was not found and a person confirmed it deleted after a compromised vault key",
                         {**_ids(progress), "backup": path_text, "not_found": True, "confirmed_deleted": True})
            continue
        try:
            what = backup_rekey.resume_reencrypt(path, record)
        except backup_rekey.BackupChanged as exc:
            raise CompromisedStopped(
                f"{exc}. The new key {kr.key_id(progress['to'])} is in use; the re-encryption of this backup was cut "
                f"off before. Delete it, or put the right file back, then run `{RESUME_COMMAND}`") from exc
        record["state"] = "again" if what == "again" else "reencrypted"
        _write_progress(data_dir, progress)


def _old_backups(data_dir: Path, progress: dict, k0: str, k1: str, also: list[Path],
                 ask: Callable[[str], str]) -> list[str]:
    from kompany.state import backup_rekey

    lines: list[str] = []
    k0_id = kr.key_id(progress["from"])
    noted = progress.setdefault("backups", {})
    with _file_lock_alone(data_dir):
        _finish_cut_off_backups(data_dir, progress, ask)
        found = backup_rekey.find_backups(data_dir, also)
        for b in found:
            # A work file of a re-encryption that was cut off before its note (row L6a): it holds the old rows.
            if b.problem == "leftover" and b.leftover_of is not None and b.leftover_of.is_file():
                try:
                    backup_rekey.resume_reencrypt(b.leftover_of, {})
                except backup_rekey.BackupChanged as exc:
                    lines.append(f"{exc}. Its left-over work file {b.path} stays; look at both")
        for b in found:
            name = str(b.path)
            if b.problem == "leftover":
                if b.path.exists():
                    lines.append(f"Left over from an interrupted step, delete it: {name}")
                continue
            if b.problem == "unseen":  # not read (disk not mounted, unreadable, symlink): never offered for delete
                lines.append(f"Not seen (not offered for delete): {name}: {b.why}")
                continue
            if b.problem in ("other-data-folder", "maybe-live"):  # never offered for a change
                lines.append(f"Not touched: {name}: {b.why}")
                continue
            if not b.may_need(k0_id):
                continue
            record = noted.get(name, {})
            if record.get("state") == "kept" and record.get("sha256") == backup_rekey.sha256_of(b.path):
                lines.append(f"Kept, as confirmed before (it still opens with the compromised key): {name}")
                continue
            if b.logs_beside:
                lines.append(_backup_with_a_log(data_dir, progress, b, k0_id, ask))
            elif b.opened_by != k0_id:
                lines.append(_backup_not_known(data_dir, progress, b, k0_id, ask))
            else:
                lines.append(_backup_under_the_key(data_dir, progress, b, k0, k1, ask))
    lines.append("Folders searched for backups: " + ", ".join([str(data_dir)] + [str(a) for a in also])
                 + ". Copies you made elsewhere are not found; name more places with `--also <folder>`")
    return lines


def _delete_when_typed(data_dir: Path, progress: dict, path: Path, ask: Callable[[str], str], extra: str = "") -> str:
    from kompany.state import backup_rekey

    sentence = f"delete {path.name}"
    typed = (ask(f"Deleting {path}{extra} cannot be undone. Type `{sentence}` to delete it: ") or "").strip()
    if typed != sentence:
        return _left(data_dir, progress, path, "the text was not typed exactly, so it was not deleted")
    try:
        backup_rekey.delete_backup(path)
    except (backup_rekey.BackupRekeyRefused, OSError) as exc:
        return _left(data_dir, progress, path, str(exc))
    if path.exists() or path.is_symlink():
        return _left(data_dir, progress, path, f"{path} is still there after deleting")
    progress["backups"][str(path)] = {"state": "deleted"}
    _write_progress(data_dir, progress)
    _audit_short(data_dir, "credential_vault.compromised_backup_deleted",
                 "An old backup was deleted after a compromised vault key", {**_ids(progress), "backup": str(path)})
    return f"Deleted: {path}"


def _left(data_dir: Path, progress: dict, path: Path, why: str = "") -> str:
    progress["backups"][str(path)] = {"state": "left"}
    _write_progress(data_dir, progress)
    return (f"Left for now{f' ({why})' if why else ''}: {path}. The compromised key cannot be retired before this is "
            "settled")


def _backup_under_the_key(data_dir: Path, progress: dict, b, k0: str, k1: str, ask: Callable[[str], str]) -> str:
    from kompany.state import backup_rekey

    name, noted = str(b.path), progress["backups"]
    if noted.get(name, {}).get("state") == "again":
        answer = "r"  # chosen before; it was cut off before the file was replaced
    else:
        answer = (ask(f"The backup {name} uses the compromised key {kr.key_id(progress['from'])}. Re-encrypt it with "
                      "the new key [r], delete it [d], or leave it for now [l]? ") or "").strip().lower()
    if answer in ("d", "delete"):
        return _delete_when_typed(data_dir, progress, b.path, ask)
    if answer not in ("r", "re-encrypt"):
        return _left(data_dir, progress, b.path)

    def note(shas: dict) -> None:
        noted[name] = {"state": "noting", **shas}
        _write_progress(data_dir, progress)

    try:
        shas = backup_rekey.reencrypt_backup(b.path, k0, k1, note)
    except backup_rekey.BackupRekeyRefused as exc:
        return _left(data_dir, progress, b.path, str(exc))
    noted[name] = {"state": "reencrypted", **shas}
    _write_progress(data_dir, progress)
    fingerprint = _has_fingerprint(b.path)
    _audit_short(data_dir, "credential_vault.compromised_backup_reencrypted",
                 "An old backup was re-encrypted with the new vault key",
                 {**_ids(progress), "backup": name, "fingerprint": fingerprint})
    return f"Re-encrypted: {name}" + ("" if fingerprint else (
        ". It has no fingerprint: nothing in it or beside it says which key it uses. It can only be recognised by "
        f"trying keys, and it opens no more once key {kr.key_id(progress['to'])} is retired one day"))


def _backup_with_a_log(data_dir: Path, progress: dict, b, k0_id: str, ask: Callable[[str], str]) -> str:
    """A non-empty ``-wal`` or ``-journal`` beside it: never converted; a person deletes it or keeps it in writing."""
    from kompany.state import backup_rekey

    logs = ", ".join(b.logs_beside)
    answer = (ask(f"The backup {b.path} has a log file beside it ({logs}) and may need the compromised key {k0_id}. "
                  "The log also holds data encrypted with the old key, so the backup is not re-encrypted. Delete it "
                  "together with its log files [d], keep it as it is for good [k], or leave it for now [l]? ")
              or "").strip().lower()
    if answer in ("d", "delete"):
        return _delete_when_typed(data_dir, progress, b.path, ask, extra=" and its log files")
    if answer in ("k", "keep"):
        sentence = f"keep {b.path.name}"
        if (ask(f"Anyone who has the compromised key can still read {b.path}, and Kompany can never open it again once "
                f"the key is retired. Type `{sentence}` to keep it: ") or "").strip() == sentence:
            progress["backups"][str(b.path)] = {"state": "kept", "sha256": backup_rekey.sha256_of(b.path)}
            _write_progress(data_dir, progress)
            _audit_short(data_dir, "credential_vault.compromised_backup_kept",
                         "An old backup with a log beside it was kept as it is, confirmed in writing",
                         {**_ids(progress), "backup": str(b.path), "logs": list(b.logs_beside)})
            return f"Kept as it is, confirmed (it and its log hold data encrypted with the compromised key): {b.path}"
        return _left(data_dir, progress, b.path, "the text was not typed exactly")
    return _left(data_dir, progress, b.path)


def _backup_not_known(data_dir: Path, progress: dict, b, k0_id: str, ask: Callable[[str], str]) -> str:
    """Damaged, mixed or opened by no known key: it may hold rows under the compromised key."""
    what = {"damaged": "is damaged and cannot be read", "mixed": "holds rows under more than one key"}.get(
        b.problem, "is not opened by any known key")
    answer = (ask(f"The backup {b.path} {what}; it may hold data encrypted with the compromised key {k0_id}. Delete it "
                  "[d], or leave it for now [l]? ") or "").strip().lower()
    if answer in ("d", "delete"):
        return _delete_when_typed(data_dir, progress, b.path, ask)
    return _left(data_dir, progress, b.path, what)


# -- step 5: keychain and the list for the owner -----------------------------------------

def _keychain_and_owner_list(data_dir: Path, progress: dict, k0: str, ask: Callable[[str], str]) -> list[str]:
    import sqlite3

    from kompany.core import keychain_cleanup

    lines: list[str] = []
    steps = progress["steps"]
    if steps.get("keychain") != "deleted":
        with _file_lock_alone(data_dir):
            state, texts = keychain_cleanup.delete_leaked_entry(k0, data_dir, ask)
            steps["keychain"] = state
            _write_progress(data_dir, progress)
            _audit_short(data_dir, "credential_vault.compromised_keychain", "Keychain after a compromised vault key",
                         {**_ids(progress), "state": state})
            lines += [f"Keychain: {t}" for t in texts]
    since = progress.get("started_at") or "this rotation"
    owner = ["For the owner:",
             f"- remote backups and exported bundles made before {since} were very likely made with the compromised "
             f"key {kr.key_id(progress['from'])}. This command did not look at the remote store. Delete them where "
             "they are kept, then make a new remote backup"]
    if steps["keychain"] == "unknown":
        owner.append("- the keychain could not be read: it is not known whether it still holds the compromised key")
    elif steps["keychain"] != "deleted":
        owner.append("- the keychain still holds the compromised key")
    conn = sqlite3.connect(kr.sqlite_uri(Path(data_dir) / "kompany.db"), uri=True, timeout=10)
    try:
        names = sorted(n for n, _t in _rows(conn))
    finally:
        conn.close()
    owner.append("- stored credentials (names only): " + (", ".join(names) or "none") + ". " + PROVIDERS_TEXT)
    return lines + owner


# -- step 6: retire the compromised key (only in a --resume run) --------------------------

RESTARTED_SENTENCE = ("I restarted the daemon, the remote read-only service, the desktop app, every scheduled "
                      "task and every script that uses the SDK")
ENVIRONMENT_SENTENCE = "no start settings of Kompany 0.1.40 set KOMPANY_VAULT_KEY to the compromised key"


def own_chain() -> set[int]:
    """This process and its chain of parents, by process number only (``uv run kompany ...`` names kompany too).

    Process 1 is never part of it: in a container it can be an older engine.
    """
    import subprocess
    import sys

    chain: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in chain:
        chain.add(pid)
        try:
            if sys.platform.startswith("linux"):
                # "pid (name) state ppid ...": the name may hold spaces and brackets
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            else:
                pid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                                         timeout=10).stdout.strip())
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            break
    return chain


def _short(command: str) -> str:
    """A command line up to the word that names kompany; the arguments after it may hold secrets."""
    words = []
    for word in command.split():
        words.append(word)
        if "kompany" in word.lower():
            break
    return " ".join(words)[:160]


def _older_programs(data_dir: Path, progress: dict) -> tuple[bool, list[str]]:
    """``(restarted, problems)`` for point 3: no program from before the key file was replaced."""
    from kompany.core import process_age

    when = progress["steps"].get("key_file_replaced_at") or os.stat(kr.key_file_path(data_dir)).st_mtime
    booted = process_age.boot_time()
    if booted is not None and booted > when:
        return True, []
    older = process_age.kompany_processes_started_before(when)
    if older is None:
        return False, ["the start times of the running programs cannot be read, so a Kompany program from before the "
                       "rotation cannot be ruled out. Restart the computer (recommended)"]
    own = own_chain()
    older = [(pid, command) for pid, command in older if pid not in own]
    if older:
        return False, ["these programs were started before the key file was replaced and still run: "
                       + ", ".join(f"{_short(c)} (process {pid})" for pid, c in older)
                       + f" ({process_age.WHAT_IT_IS}). Restart the computer (recommended), or stop and start each of "
                       "them"]
    return False, []


def _open_backups(data_dir: Path, progress: dict, also: list[Path], k0: str):
    """B2's shared check, without the backups a person kept in writing (unchanged since)."""
    from kompany.core.vault_retire import check_backups
    from kompany.state.backup_rekey import sha256_of

    check = check_backups(data_dir, also, k0)
    kept = [p for p, r in progress.get("backups", {}).items()
            if r.get("state") == "kept" and Path(p).is_file() and r.get("sha256") == sha256_of(Path(p))]
    check.hard = [t for t in check.hard if not any(t == f"{p} (uses it)" for p in kept)]
    check.to_confirm = [p for p in check.to_confirm if p not in kept]
    return check, kept


def _retire_if_allowed(data_dir: Path, progress: dict, k0: str, k1: str, also: list[Path],
                       ask: Callable[[str], str]) -> list[str]:
    """Section 5 step 6: every condition, or a list of what is missing; the key stays retiring then."""
    from kompany.core import keychain_cleanup
    from kompany.core.vault_admin import VaultCommandRefused, folder_alone
    from kompany.core.vault_retire import UNSEEN_WARNING, confirm_unneeded

    fp0 = progress["from"]
    k0_id = kr.key_id(fp0)

    def not_yet(*why: str) -> list[str]:
        return [f"The compromised key {k0_id} is not retired yet, it stays retiring:"] + [f"- {w}" for w in why] + [
            f"Settle this, then run `{RESUME_COMMAND}` again"]

    check, kept = _open_backups(data_dir, progress, also, k0)
    unseen = [t for t in check.other_folders if "could not be checked:" in t]
    missing = [f"this file may still need it: {t}" for t in check.hard]
    missing += [f"this backup place could not be checked: {t}" for t in check.unseen]
    missing += [f"this backup place could not be checked: {t}" for t in unseen]
    holds = keychain_cleanup.keychain_holds(k0)
    if holds != "no":
        missing.append("the keychain still holds it" if holds == "yes" else
                       "the keychain could not be read, so it may still hold it")
    if os.environ.get("KOMPANY_VAULT_KEY", "").strip() == k0:
        missing.append("KOMPANY_VAULT_KEY of this program is the compromised key; remove it from the start settings")
    restarted, older = _older_programs(data_dir, progress)
    missing += older
    others = [f"Another data folder still uses the compromised key and needs its own compromised rotation: {t}"
              for t in check.other_folders if t not in unseen]
    if missing:
        return others + not_yet(*missing)
    try:
        confirmed = confirm_unneeded(check.to_confirm, ask, check.reasons)
    except VaultCommandRefused as exc:
        return others + not_yet(str(exc))
    questions = []
    if not restarted:
        questions.append((RESTARTED_SENTENCE, "The computer was not restarted since the rotation. Every Kompany "
                          "program has to be started again (with systemd, restarting all Kompany services counts). "
                          "Restarting the computer is the safest way."))
    questions.append((ENVIRONMENT_SENTENCE, "Kompany sees only its own environment. Check the start settings of every "
                      "Kompany 0.1.40 program."))
    questions.append((k0_id, f"Retiring key {k0_id} deletes it for good; {UNSEEN_WARNING}."))
    for sentence, prompt in questions:
        if (ask(f"{prompt}\nType exactly: {sentence}\n> ") or "").strip() != sentence:
            return others + not_yet(f"this was not typed exactly: {sentence}")
    with folder_alone(data_dir) as held:
        conn = held.conn
        ring = kr.load_keyring(data_dir)  # read again with the folder alone
        entry = kr.find(ring, fp0) if ring else None
        if entry is None or entry["status"] != "retiring" or kr.db_fingerprint(conn) != progress["to"] \
                or kr.current(ring)["fingerprint"] != progress["to"]:
            return others + not_yet("the database or the key ring changed meanwhile; look at `kompany vault status`")
        again, _kept = _open_backups(data_dir, progress, also, k0)
        new = again.hard + [p for p in again.to_confirm if p not in confirmed]
        if new:
            return others + not_yet(*[f"found meanwhile: {t}" for t in new])
        lost = _all_rows_to_the_new_key(conn, ring, progress, k1)
        if lost:
            return others + not_yet(f"no known key opens these stored credentials: {', '.join(lost)}. Set them again "
                                    "with `kompany credential-set <name>`")
        entry["status"] = "retired"
        entry.pop("key", None)
        entry["retired_at"] = kr.now()
        kr.save_keyring(data_dir, ring)
        _audit_conn(conn, "credential_vault.key_retired", "The compromised vault key was retired and deleted",
                    {**_ids(progress), "was": "retiring", "restarted": restarted, "confirmed_not_needed": confirmed,
                     "kept": kept, "other_folders": check.other_folders})
    _progress_path(data_dir).unlink(missing_ok=True)
    return others + [f"The compromised key {k0_id} is retired: it is deleted from the key ring and never used again. "
                     "The rotation after the compromised key is finished", f"Note: {UNSEEN_WARNING}"]


def _all_rows_to_the_new_key(conn, ring: dict, progress: dict, k1: str) -> list[str]:
    """Rows under another key of the ring are changed to K1 (one transaction); returns the names no key opens."""
    others = [e["key"] for e in kr.usable(ring) if e["key"] != k1]
    fix, lost = [], []
    for name, token in _rows(conn):
        if _opens(k1, token):
            continue
        opener = next((k for k in others if _opens(k, token)), None)
        if opener is None:
            lost.append(name)
        else:
            fix.append((name, Fernet(k1.encode()).encrypt(Fernet(opener.encode()).decrypt(token)).decode()))
    if lost or not fix:
        return lost
    conn.execute("BEGIN IMMEDIATE")
    try:
        for name, token in fix:
            conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?", (token, name))
        conn.execute("INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                     ("credential_vault.rows_reencrypted", "Stored credentials under an older key were encrypted with "
                      "the current key", json.dumps({"names": [n for n, _ in fix], "current": kr.key_id(progress["to"])})))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return []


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
