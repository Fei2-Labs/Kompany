"""Stand-ins for the parts of item 1 that B2 and B3 write (heads from the split file of 31 December).

``install()`` puts a stand-in module in place only where the real one does
not exist yet, so the same tests run against the real parts after the
merge. Behaviour is steered by environment variables, so child processes
(cut-off tests) see the same stand-ins:

``STANDIN_KEYCHAIN``        JSON file ``{"key": ...}``: what the keychain holds
``STANDIN_KEYCHAIN_MODE``   ``unknown`` (cannot be read) or ``no-delete``
``STANDIN_OLD_PROCESSES``   ``unknown`` or a JSON list of ``[pid, name]``
``STANDIN_CUT``             ``L6a`` / ``L6b`` / ``L7a`` / ``L7b``: stop inside a backup's re-encryption
``STANDIN_CUT_MODE``        ``kill`` (default) or ``disk``
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

KEYCHAIN_SENTENCE = "delete the compromised key from the keychain"


def _stop(point: str) -> None:
    if os.environ.get("STANDIN_CUT") == point:
        if os.environ.get("STANDIN_CUT_MODE", "kill") == "kill":
            os._exit(17)
        raise OSError(f"disk write failed (test, {point})")


# -- state/backup_rekey.py (B3) --------------------------------------------------------------

@dataclass
class BackupFile:
    path: Path
    fingerprint: str | None
    opened_by: str | None  # key id; None = no known key; "no-vault" = nothing stored


class BackupChanged(RuntimeError):
    pass


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def find_backups(data_dir: Path, also: list[Path] = ()) -> list[BackupFile]:
    from kompany.core.vault_start import _opens_all, _rows
    from kompany.state import vault_keyring as kr

    ring = kr.load_keyring(data_dir) or {"keys": []}
    places = [Path(data_dir) / "backups"] + [Path(a) for a in also]
    out = []
    for place in places:
        for path in sorted(place.rglob("*.db")) if place.exists() else []:
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    fp = kr.db_fingerprint(conn)
                    rows = _rows(conn)
                finally:
                    conn.close()
            except sqlite3.Error:
                out.append(BackupFile(path, None, None))
                continue
            if not rows:
                out.append(BackupFile(path, fp, "no-vault"))
                continue
            opener = next((e for e in kr.usable(ring) if _opens_all(e["key"], rows)), None)
            out.append(BackupFile(path, fp, kr.key_id(opener["fingerprint"]) if opener else None))
    return out


def _sidecar(path: Path, sha: str, fingerprint: str) -> None:
    sidecar = path.with_suffix(".json")
    if not sidecar.exists():
        return
    meta = json.loads(sidecar.read_text())
    meta["sha256"], meta["vault_key_fingerprint"], meta["size_bytes"] = sha, fingerprint, path.stat().st_size
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    tmp.write_text(json.dumps(meta, indent=2))
    _stop("L7b")
    os.replace(tmp, sidecar)


def reencrypt_backup(path: Path, key_from: str, key_to: str, note: Callable[[dict], None]) -> dict:
    from cryptography.fernet import Fernet

    from kompany.state import vault_keyring as kr

    path = Path(path)
    old_sha = _sha(path)
    copy = path.with_name(f".{path.name}.rekey-copy")
    new = path.with_name(f".{path.name}.rekey-new")
    for leftover in (copy, new):
        leftover.unlink(missing_ok=True)
    shutil.copyfile(path, copy)
    conn = sqlite3.connect(str(copy))
    try:
        f0, f1 = Fernet(key_from.encode()), Fernet(key_to.encode())
        for name, token in conn.execute("SELECT name, ciphertext FROM credential_vault").fetchall():
            conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = ?",
                         (f1.encrypt(f0.decrypt(token.encode())).decode(), name))
        kr.write_db_fingerprint(conn, key_to)
        conn.commit()
        _stop("L6a")
        conn.execute("VACUUM INTO ?", (str(new),))
    finally:
        conn.close()
    copy.unlink()
    new_sha = _sha(new)
    note({"old_sha256": old_sha, "new_sha256": new_sha})
    _stop("L6b")
    os.replace(new, path)
    _stop("L7a")
    _sidecar(path, new_sha, kr.db_fingerprint(sqlite3.connect(f"file:{path}?mode=ro", uri=True)))
    return {"old_sha256": old_sha, "new_sha256": new_sha}


def resume_reencrypt(path: Path, noted: dict) -> str:
    from kompany.state import vault_keyring as kr

    path = Path(path)
    if not path.exists():
        raise BackupChanged(f"{path.name} is gone")
    sha = _sha(path)
    if sha == noted.get("old_sha256"):
        return "again"
    if sha == noted.get("new_sha256"):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            fp = kr.db_fingerprint(conn)
        finally:
            conn.close()
        _sidecar(path, sha, fp)
        return "checksum-only"
    raise BackupChanged(f"{path.name} has neither the old nor the new SHA-256")


def delete_backup(path: Path) -> None:
    Path(path).unlink(missing_ok=True)
    Path(path).with_suffix(".json").unlink(missing_ok=True)


def converted_copy(path: Path, key_from: str, key_to: str, folder: Path) -> Path:
    raise NotImplementedError("stand-in: not needed by B1")


# -- core/keychain_cleanup.py (B2) ------------------------------------------------------------

def _keychain_file() -> Path | None:
    name = os.environ.get("STANDIN_KEYCHAIN")
    return Path(name) if name else None


def keychain_holds(key: str) -> str:
    if os.environ.get("STANDIN_KEYCHAIN_MODE") == "unknown":
        return "unknown"
    f = _keychain_file()
    if f is None or not f.exists():
        return "no"
    return "yes" if json.loads(f.read_text()).get("key") == key else "no"


def workspaces_that_need_it(key: str, data_dir: Path) -> list[tuple[Path, str]]:
    return []


def delete_leaked_entry(key: str, data_dir: Path, ask: Callable[[str], str]) -> tuple[str, list[str]]:
    holds = keychain_holds(key)
    if holds != "yes":
        return ("unknown" if holds == "unknown" else "deleted"), []
    if ask(f"Type `{KEYCHAIN_SENTENCE}`: ").strip() != KEYCHAIN_SENTENCE:
        return "kept", ["the keychain entry was not deleted (not confirmed)"]
    if os.environ.get("STANDIN_KEYCHAIN_MODE") == "no-delete":
        return "kept", ["the keychain entry could not be deleted"]
    _keychain_file().write_text(json.dumps({}))
    return "deleted", ["the compromised key was deleted from the keychain"]


# -- core/process_age.py (B2) -------------------------------------------------------------------

def kompany_processes_started_before(when: float) -> list[tuple[int, str]] | None:
    value = os.environ.get("STANDIN_OLD_PROCESSES", "[]")
    if value == "unknown":
        return None
    return [tuple(x) for x in json.loads(value)]


# -- installing -----------------------------------------------------------------------------------

_MODULES = {
    "kompany.state.backup_rekey": ("BackupFile", "BackupChanged", "find_backups", "reencrypt_backup",
                                   "resume_reencrypt", "delete_backup", "converted_copy"),
    "kompany.core.keychain_cleanup": ("keychain_holds", "workspaces_that_need_it", "delete_leaked_entry"),
    "kompany.core.process_age": ("kompany_processes_started_before",),
}


def install() -> list[str]:
    """Stand-ins for the modules that do not exist yet; returns their names."""
    placed = []
    here = sys.modules[__name__]
    for name, attrs in _MODULES.items():
        try:
            importlib.import_module(name)
            continue
        except ModuleNotFoundError:
            pass
        module = types.ModuleType(name)
        module.__doc__ = "stand-in (tests/vault_standins.py)"
        for attr in attrs:
            setattr(module, attr, getattr(here, attr))
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        setattr(importlib.import_module(parent), child, module)
        placed.append(name)
    return placed


PRELUDE = (f"import sys; sys.path.insert(0, {str(Path(__file__).parent)!r}); "
           "import vault_standins; vault_standins.install(); ")
