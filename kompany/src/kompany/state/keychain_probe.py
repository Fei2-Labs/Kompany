"""Read the vault key from the system keychain once, in a child process: three answers.

Used only when a data folder moves to the key ring (``core/vault_start.py``)
and never written to. ``found`` (with the key), ``none`` (the keychain can
be read and has no entry, ``keyring`` is not installed, its backend is
``fail``/``null``, or ``KOMPANY_VAULT_KEYCHAIN=off``) or ``unknown`` (a
backend exists but reading failed, was locked or took longer than 20
seconds). The child is this program itself (``kompany-sidecar
keychain-probe`` in the desktop build).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

TIMEOUT = 20.0


def _read_here(service: str, account: str) -> dict:
    try:
        import keyring
    except ImportError:
        return {"answer": "none", "why": "keyring is not installed"}
    try:
        backend = keyring.get_keyring()
        name = type(backend).__module__ + "." + type(backend).__name__
    except Exception as exc:  # noqa: BLE001
        return {"answer": "unknown", "why": f"no backend ({type(exc).__name__})"}
    if any(word in name.lower() for word in ("fail", "null")):
        return {"answer": "none", "why": f"backend {name}"}
    try:
        value = keyring.get_password(service, account)
    except Exception as exc:  # noqa: BLE001
        return {"answer": "unknown", "why": f"reading failed ({type(exc).__name__})"}
    if not value:
        return {"answer": "none", "why": "no entry"}
    return {"answer": "found", "key": value}


def probe_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "keychain-probe"]
    # -P: the current folder is not put on sys.path (-I would also drop PYTHONPATH,
    # which an installation may need to find its keyring backend).
    return [sys.executable, "-P", "-m", "kompany.state.keychain_probe"]


def read_keychain() -> dict:
    """``{"answer": "found"|"none"|"unknown", "key"?: ..., "why"?: ...}``; never shown or logged with the key."""
    if os.environ.get("KOMPANY_VAULT_KEYCHAIN", "").strip().lower() in ("off", "0", "no", "false"):
        return {"answer": "none", "why": "switched off in the settings"}
    try:
        out = subprocess.run(probe_command(), capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"answer": "unknown", "why": f"no answer within {TIMEOUT:.0f} seconds"}
    except OSError as exc:
        return {"answer": "unknown", "why": f"could not be started ({exc.strerror})"}
    try:
        answer = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"answer": "unknown", "why": "no clear answer"}
    if not isinstance(answer, dict) or answer.get("answer") not in ("found", "none", "unknown") or (
            answer["answer"] == "found" and not isinstance(answer.get("key"), str)):
        return {"answer": "unknown", "why": "no clear answer"}
    return answer


def main() -> int:
    service = os.environ.get("KOMPANY_VAULT_KEYCHAIN_SERVICE", "kompany")
    account = os.environ.get("KOMPANY_VAULT_KEYCHAIN_ACCOUNT", "vault-master-key")
    print(json.dumps(_read_here(service, account)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
