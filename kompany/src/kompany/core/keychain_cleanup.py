"""The compromised key in the system keychain (design v10 section 8, CISO R7, section 5 point 1).

Kompany never writes to the keychain. Only the compromised flow may delete
one entry from it, and only when the entry holds the compromised key, every
registered workspace has its own working key file, and a person confirmed
that no unregistered folder relies on it. Reading and deleting run in a
small child process; no answer within 20 seconds counts as "unknown".
Keys are passed in memory or on the child's standard input only, never in
an argument, a log, an error or an audit row.

The keychain has one place by default, shared by every data folder of this
computer; another folder may open only through it. That is why the
registered workspaces are checked first and read only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Callable

TIMEOUT = 20.0

UNREGISTERED_SENTENCE = "no other Kompany data folder relies on the keychain"


# -- reading ----------------------------------------------------------------------------

def _read() -> dict:
    """The probe's answer (``state/keychain_probe.py``); replaced in tests."""
    from kompany.state.keychain_probe import read_keychain

    return read_keychain()


#: Probe answers "none" that mean the keychain was not looked at although one may exist.
NOT_LOOKED_AT = ("switched off in the settings",)


def _state(key: str) -> tuple[str, str]:
    """``(yes|no|unknown, why)``; ``no`` only when the entry was read, or there is no keychain for Kompany at all."""
    answer = _read()
    why = str(answer.get("why") or "")
    if answer.get("answer") == "found":
        return ("yes", "") if answer.get("key") == key else ("no", "the keychain holds another key")
    if answer.get("answer") == "none":
        if why in NOT_LOOKED_AT:
            return "unknown", f"the keychain was not looked at ({why}; KOMPANY_VAULT_KEYCHAIN=off)"
        if why == "no entry":
            return "no", "the keychain has no Kompany entry"
        return "no", f"there is no keychain for Kompany on this computer ({why or 'no backend'})"
    return "unknown", f"the keychain could not be read ({why or 'no clear answer'})"


def keychain_holds(key: str) -> str:
    """``"yes"`` when the keychain entry holds ``key``, ``"no"`` when not (or no keychain), ``"unknown"``.

    Switched off in the settings is ``"unknown"``: a keychain may exist and
    hold the key, it was only not looked at (CISO R7: never "not there"
    unless it was really checked).
    """
    return _state(key)[0]


def keychain_info(current_key: str | None = None) -> dict:
    """What the keychain says for a report: answer, why, and whether it holds the current key (never the key)."""
    answer = _read()
    out = {"answer": answer.get("answer"), "why": answer.get("why") or ""}
    if answer.get("answer") == "found" and current_key:
        out["holds"] = "current" if answer.get("key") == current_key else "other"
    elif answer.get("answer") == "found":
        out["holds"] = "unknown"
    return out


# -- the registered workspaces ------------------------------------------------------------

def _registry_folders() -> tuple[list[Path], str | None]:
    """Registered folders read strictly; ``(folders, problem)``. A broken list is a problem, not a default."""
    from kompany.config.workspaces import registry_path

    path = registry_path()
    if not path.exists():
        return [], None
    try:
        data = json.loads(path.read_text())
        folders = [Path(str(w["data_dir"])).expanduser() for w in data["workspaces"].values()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [], f"the list of workspaces {path} cannot be read ({type(exc).__name__})"
    return folders, None


def _used_folder(folder: Path) -> tuple[Path | None, str | None]:
    """The folder the engine really uses for ``folder`` (a ``data_dir`` in its ``config.yaml``)."""
    config = folder / "config.yaml"
    if not config.is_file():
        return folder, None
    try:
        import yaml

        data = yaml.safe_load(config.read_text())
    except Exception as exc:  # noqa: BLE001 — unreadable: cannot tell where its data is
        return None, f"its config.yaml cannot be read ({type(exc).__name__})"
    if isinstance(data, dict) and data.get("data_dir"):
        return Path(str(data["data_dir"])).expanduser(), None
    return folder, None


def checked_folders(data_dir: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Every folder to check (registered, the default ``~/.kompany``, this one) and the problems found on the way."""
    from kompany.config.workspaces import DEFAULT_DATA_DIR

    registered, problem = _registry_folders()
    problems: list[tuple[Path, str]] = []
    if problem:
        from kompany.config.workspaces import registry_path

        problems.append((registry_path(), problem))
    out: list[Path] = []
    for folder in registered + [Path(DEFAULT_DATA_DIR).expanduser(), Path(data_dir)]:
        used, why = _used_folder(folder)
        if used is None:
            problems.append((folder, why or "cannot tell where its data is"))
            continue
        resolved = used.resolve() if used.exists() else used
        if resolved not in out:
            out.append(resolved)
        if not used.exists() and (folder in registered or used != folder):
            problems.append((folder, "the folder is not there (not mounted?)" if used == folder
                             else f"its data folder {used} is not there (not mounted?)"))
    return out, problems


def _opens_all(key: str, rows) -> bool:
    from kompany.core.vault_start import _opens_all as opens

    return opens(key, rows)


def _read_database(db: Path) -> tuple[str | None, list]:
    """Fingerprint and vault rows, read strictly: a file that is not a readable database raises."""
    uri = Path(db).absolute().as_uri()  # escapes #, ? and % in the folder name (CISO 7.3, B3-2)
    conn = sqlite3.connect(f"{uri}?mode=ro", uri=True, timeout=5)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        fp = None
        if "company_config" in tables:
            row = conn.execute("SELECT value FROM company_config WHERE key = 'vault_key_fingerprint'").fetchone()
            fp = row[0] if row else None
        rows = []
        if "credential_vault" in tables:
            for name, value in conn.execute("SELECT name, ciphertext FROM credential_vault"):
                rows.append((str(name), value.encode("utf-8") if isinstance(value, str) else value))
    finally:
        conn.close()
    return fp, rows


def _folder_problem(folder: Path) -> str | None:
    """Why ``folder`` may need the keychain entry; ``None`` when it opens with its own key file."""
    from kompany.state import vault_keyring as kr
    from kompany.state.vault_check import key_fingerprint

    db = folder / "kompany.db"
    if not folder.exists():
        return None  # reported as missing where it is registered
    if not db.exists():
        return None  # no data: needs no key
    file_key = kr.read_key_file(folder)
    if not file_key:
        return "it has no .vault-master.key of its own"
    if not kr.is_valid_key(file_key):
        return "its .vault-master.key holds no valid key"
    try:
        fp, rows = _read_database(db)
    except sqlite3.Error as exc:
        return f"its database cannot be read ({type(exc).__name__})"
    if fp is not None:
        return None if fp == key_fingerprint(file_key) else "its key file does not match its database"
    if rows and not _opens_all(file_key, rows):
        return "its key file does not open every stored credential"
    return None


def workspaces_that_need_it(key: str, data_dir: Path) -> list[tuple[Path, str]]:
    """Folders that may open only through the keychain entry, with the reason; empty = none.

    Read only. A broken list of workspaces, a folder that is not there or
    an unreadable database counts as "may need it".
    """
    folders, problems = checked_folders(data_dir)
    need = list(problems)
    for folder in folders:
        why = _folder_problem(folder)
        if why:
            need.append((folder, why))
    return need


def folders_with_the_same_key(key: str, data_dir: Path) -> list[Path]:
    """Other folders whose own key file holds the compromised key: each needs its own compromised flow."""
    from kompany.state import vault_keyring as kr

    folders, _ = checked_folders(data_dir)
    here = Path(data_dir).resolve() if Path(data_dir).exists() else Path(data_dir)
    return [f for f in folders if f != here and f.exists() and kr.read_key_file(f) == key]


# -- deleting ------------------------------------------------------------------------------

def _delete_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "keychain-delete"]
    # -I: neither the current folder nor PYTHON* variables can put code into the child (CISO 7.2).
    return [sys.executable, "-I", "-m", "kompany.core.keychain_cleanup"]


def _delete(key: str) -> dict:
    """Delete the entry in a child process if it still holds ``key``; replaced in tests."""
    try:
        out = subprocess.run(_delete_command(), input=key + "\n", capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"answer": "unknown", "why": f"no answer within {TIMEOUT:.0f} seconds"}
    except OSError as exc:
        return {"answer": "unknown", "why": f"could not be started ({exc.strerror})"}
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"answer": "unknown", "why": "no clear answer"}


def delete_leaked_entry(key: str, data_dir: Path, ask: Callable[[str], str]) -> tuple[str, list[str]]:
    """Delete the keychain entry holding the compromised ``key``: ``("deleted"|"kept"|"unknown", texts)``.

    ``"deleted"``: the keychain does not hold the key any more (read again
    after deleting, or it never did). ``"kept"``: it still does (refused,
    not confirmed, or the delete failed). ``"unknown"``: the keychain could
    not be read. Only ``"deleted"`` lets the compromised flow finish.
    """
    texts: list[str] = []
    held, why = _state(key)
    if held == "unknown":
        return "unknown", [f"{why}, so it is not known whether it still holds the compromised key; the compromised "
                           "rotation is not finished. Run `kompany vault rotate-key --compromised --resume` again in a "
                           "terminal of the logged-in desktop with the keychain unlocked and not switched off"]
    if held == "no":
        return "deleted", [f"{why}: it does not hold the compromised key"]
    same = folders_with_the_same_key(key, data_dir)
    if same:
        texts.append("these folders hold the compromised key in their own key file and need their own "
                     "compromised rotation: " + ", ".join(str(f) for f in same))
    need = workspaces_that_need_it(key, data_dir)
    if need:
        texts.append("the keychain entry with the compromised key is kept, because these folders may open only "
                     "through it: " + "; ".join(f"{f} ({why})" for f, why in need)
                     + ". Open each folder once with Kompany 0.1.41 (it writes the key into its own file), make "
                     "the list of workspaces readable, or mount the folder, then run "
                     "`kompany vault rotate-key --compromised --resume` again")
        return "kept", texts
    folders, _ = checked_folders(data_dir)
    prompt = ("Kompany checked these data folders: " + ", ".join(str(f) for f in folders) + ". Folders that are "
              "not registered (for example started with KOMPANY_DATA_DIR) cannot be seen. If none of them relies on "
              f"the keychain, type exactly: {UNREGISTERED_SENTENCE}")
    if (ask(prompt) or "").strip() != UNREGISTERED_SENTENCE:
        texts.append("not confirmed: the keychain entry with the compromised key is kept. Run "
                     "`kompany vault rotate-key --compromised --resume` again to delete it")
        return "kept", texts
    result = _delete(key)
    after = keychain_holds(key)
    if after == "no":
        texts.append("the keychain entry with the compromised key was deleted")
        return "deleted", texts
    if after == "unknown":
        texts.append("the keychain could not be read after deleting; it is not known whether the entry is gone. "
                     "Run `kompany vault rotate-key --compromised --resume` again")
        return "unknown", texts
    texts.append("the keychain entry with the compromised key could not be deleted"
                 + (f" ({result.get('why')})" if result.get("why") else "")
                 + "; delete it by hand in Keychain Access, then run `kompany vault rotate-key --compromised "
                 "--resume` again")
    return "kept", texts


def _delete_here(service: str, account: str, key: str) -> dict:
    try:
        import keyring
    except ImportError:
        return {"answer": "none", "why": "keyring is not installed"}
    try:
        value = keyring.get_password(service, account)
    except Exception as exc:  # noqa: BLE001
        return {"answer": "unknown", "why": f"reading failed ({type(exc).__name__})"}
    if not value:
        return {"answer": "none", "why": "no entry"}
    if value != key:
        return {"answer": "other", "why": "the entry holds another key; it was left alone"}
    try:
        keyring.delete_password(service, account)
    except Exception as exc:  # noqa: BLE001
        return {"answer": "failed", "why": f"deleting failed ({type(exc).__name__})"}
    return {"answer": "deleted"}


def main() -> int:
    service = os.environ.get("KOMPANY_VAULT_KEYCHAIN_SERVICE", "kompany")
    account = os.environ.get("KOMPANY_VAULT_KEYCHAIN_ACCOUNT", "vault-master-key")
    key = sys.stdin.readline().strip()
    print(json.dumps(_delete_here(service, account, key)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
