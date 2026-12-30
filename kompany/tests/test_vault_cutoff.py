"""Routine rotation on the command line, and a cut-off at every step (design v10, table R1 to R8, K1 to K3).

Each cut-off runs twice: the program is killed at that point, and a disk
write fails there. Then Kompany starts in a fresh process and must read
every stored credential with the key the data names; no key is ever lost.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

SECRET = "example-secret-value"
CLI = [sys.executable, "-c", "from kompany.interfaces.cli import app; app()"]


@pytest.fixture
def data(monkeypatch, tmp_path):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("openai_api_key", "example-secret-value")
        e.credentials.set("smtp_password", "example-second")
    ''')
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return folder


def _start() -> dict:
    script = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        try:
            e = KompanyEngine()
            print(json.dumps({"key": e.settings.vault_key, "value": e.credentials.get("openai_api_key"),
                              "notes": e._vault_start.notes}))
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__, "text": str(exc)}))
    ''')
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _cli(*args, stdin=None):
    return subprocess.run(CLI + list(args), capture_output=True, text=True, timeout=300, input=stdin)


# --- the routine rotation ---------------------------------------------------------------

def test_a_routine_rotation_makes_a_new_key_keeps_the_old_one_and_opens_everything(data):
    k0 = kr.read_key_file(data)
    out = _cli("vault", "rotate-key")
    assert out.returncode == 0, out.stdout + out.stderr
    ring = kr.load_keyring(data)
    k1 = kr.current(ring)["key"]
    assert k1 != k0 and kr.find(ring, key_fingerprint(k0))["status"] == "previous"
    assert kr.read_key_file(data) == k1
    assert k1 not in out.stdout and k0 not in out.stdout  # only ids are shown
    assert kr.key_id(key_fingerprint(k1)) in out.stdout
    after = _start()
    assert after["key"] == k1 and after["value"] == SECRET
    assert not (data / ".vault-rotation.json").exists()


def test_three_rotations_keep_every_older_key(data):
    keys = [kr.read_key_file(data)]
    for _ in range(3):
        assert _cli("vault", "rotate-key").returncode == 0
        keys.append(kr.read_key_file(data))
    ring = kr.load_keyring(data)
    assert [kr.find(ring, key_fingerprint(k))["status"] for k in keys] == ["previous"] * 3 + ["current"]
    assert _start()["value"] == SECRET


def test_from_stdin_and_from_a_0600_file(data, tmp_path):
    k1 = Fernet.generate_key().decode()
    assert _cli("vault", "rotate-key", "--from-stdin", stdin=k1 + "\n").returncode == 0
    assert kr.read_key_file(data) == k1
    k2 = Fernet.generate_key().decode()
    keyfile = tmp_path / "k2"
    keyfile.write_text(k2)
    os.chmod(keyfile, 0o644)
    refused = _cli("vault", "rotate-key", "--from-file", str(keyfile))
    assert refused.returncode == 1 and "0600" in refused.stdout and kr.read_key_file(data) == k1
    os.chmod(keyfile, 0o600)
    assert _cli("vault", "rotate-key", "--from-file", str(keyfile)).returncode == 0
    assert kr.read_key_file(data) == k2 and _start()["value"] == SECRET


def test_the_key_is_never_taken_from_the_command_line(data):
    k0 = kr.read_key_file(data)
    secret = Fernet.generate_key().decode()
    out = _cli("vault", "rotate-key", "--new-vault-key", secret)
    assert out.returncode != 0 and kr.read_key_file(data) == k0
    assert secret not in out.stdout + out.stderr


def test_save_new_key_to_writes_a_0600_copy_outside_the_data_folder(data, tmp_path):
    target = tmp_path / "outside" / "new.key"
    target.parent.mkdir()
    out = _cli("vault", "rotate-key", "--save-new-key-to", str(target))
    assert out.returncode == 0, out.stdout + out.stderr
    assert target.read_text() == kr.read_key_file(data)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert any(f["path"] == str(target.resolve()) for f in kr.load_keyring(data)["saved_files"])
    assert "store it in your password manager" in _start()["notes"][-1]
    # An existing file, a place inside the data folder, or another key source: refused.
    assert _cli("vault", "rotate-key", "--save-new-key-to", str(target)).returncode == 1
    assert _cli("vault", "rotate-key", "--save-new-key-to", str(data / "inside.key")).returncode == 1
    assert _cli("vault", "rotate-key", "--from-stdin", "--save-new-key-to", str(tmp_path / "x"),
                stdin=Fernet.generate_key().decode()).returncode == 1


def test_a_rotation_is_refused_while_another_program_has_the_folder(data):
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sys
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); print("open", flush=True); sys.stdin.readline()
    ''')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        k0 = kr.read_key_file(data)
        out = _cli("vault", "rotate-key")
        assert out.returncode == 1 and "another program uses this data folder" in out.stdout
        assert kr.read_key_file(data) == k0
    finally:
        holder.communicate("done\n", timeout=60)


def test_no_lock_means_no_rotation(data):
    lock = data / ".kompany.lock"
    lock.unlink()
    lock.mkdir()  # the lock file cannot be opened
    k0 = kr.read_key_file(data)
    out = _cli("vault", "rotate-key")
    assert out.returncode == 1 and "cannot be locked" in out.stdout
    assert kr.read_key_file(data) == k0


def test_at_most_ten_previous_keys(data):
    ring = kr.load_keyring(data)
    for _ in range(10):
        ring["keys"].append(kr.entry(Fernet.generate_key().decode(), "test", "previous"))
    kr.save_keyring(data, ring)
    out = _cli("vault", "rotate-key")
    assert out.returncode == 1 and "retire" in out.stdout


# --- a cut-off at every step --------------------------------------------------------------

CUT = textwrap.dedent('''
    import os, sys
    point, mode = sys.argv[1], sys.argv[2]
    from kompany.core import vault_rotate
    from kompany.state import vault_keyring as kr

    def stop():
        if mode == "kill":
            os._exit(17)
        raise OSError("disk write failed (test)")

    real_atomic = kr.write_private_atomic
    def atomic(path, data):
        name = path.name
        if (point == "R2" and name == ".vault-rotation.json") or (point == "R3" and name == ".vault-keyring.json") \\
                or (point == "R6" and name == ".vault-master.key"):
            tmp = path.with_name(f"{name}.tmp-{os.getpid()}")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT, 0o600)
            os.write(fd, data[: len(data) // 2]); os.close(fd)
            stop()
        real_atomic(path, data)
        if point == "R5" and name == ".vault-keyring.json" and stage["ring"]:
            pass
    kr.write_private_atomic = atomic
    stage = {"ring": False}

    real_load = kr.load_keyring
    if point == "R1":
        def load(d):
            ring = real_load(d)
            stop()
        kr.load_keyring = load

    real_re = vault_rotate._reencrypt
    def reencrypt(conn, k0, k1, rows, f0, f1):
        if point == "R4":
            stop()
        real_re(conn, k0, k1, rows, f0, f1)
        if point == "R5":
            stop()
    vault_rotate._reencrypt = reencrypt

    real_key_file = kr.write_key_file
    def write_key_file(d, k):
        real_key_file(d, k)
        if point == "R7":
            stop()
    kr.write_key_file = write_key_file

    real_report = vault_rotate._keychain_report
    def report(k):
        if point == "R8":
            stop()
        return real_report(k)
    vault_rotate._keychain_report = report

    from kompany.config.settings import KompanySettings
    try:
        vault_rotate.rotate(KompanySettings.load(None).data_dir)
        print("finished")
    except Exception as exc:
        print("stopped: " + type(exc).__name__ + ": " + str(exc))
''')

#: Which key the data uses after the cut-off: the old one (0) or the new one (1).
EXPECT = {"R1": 0, "R2": 0, "R3": 0, "R4": 0, "R5": 1, "R6": 1, "R7": 1, "R8": 1}


@pytest.mark.parametrize("mode", ["kill", "disk"])
@pytest.mark.parametrize("point", sorted(EXPECT))
def test_cut_off(data, point, mode):
    k0 = kr.read_key_file(data)
    out = subprocess.run([sys.executable, "-c", CUT, point, mode], capture_output=True, text=True, timeout=300)
    if mode == "kill":
        assert out.returncode == 17, out.stdout + out.stderr
    else:
        assert out.returncode == 0, out.stderr
        if point in ("R7", "R8"):
            assert "already uses the new key" in out.stdout or "stopped" in out.stdout, out.stdout
    after = _start()
    assert "error" not in after, after
    assert after["value"] == SECRET
    ring = kr.load_keyring(data)
    used = after["key"]
    assert (used == k0) == (EXPECT[point] == 0)
    assert kr.current(ring)["key"] == used and kr.read_key_file(data) == used
    assert not (data / ".vault-rotation.json").exists()
    # No key was lost: the old key is still in the ring.
    assert kr.find(ring, key_fingerprint(k0)) is not None
    # And the next start is quiet and the same.
    again = _start()
    assert again["key"] == used and again["value"] == SECRET
