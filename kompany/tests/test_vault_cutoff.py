"""Routine rotation on the command line, and a cut-off at every step (design v10, table R1 to R8, K1 to K3).

Each cut-off runs twice: the program is killed at that point, and a disk
write fails there. Then Kompany starts in a fresh process and must read
every stored credential with the key the data names; no key is ever lost.
"""

from __future__ import annotations

import json
import os
import sqlite3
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
    return subprocess.run(CLI + list(args), capture_output=True, text=True, timeout=300, input=stdin,
                          env=dict(os.environ, COLUMNS="2000"))  # one message, one line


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
    save_to = sys.argv[3] if len(sys.argv) > 3 else None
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
    def report(*a, **k):
        if point == "R8":
            stop()
        return real_report(*a, **k)
    vault_rotate._keychain_report = report

    real_save = vault_rotate.save_new_key
    def save(*a):
        if point == "K0":
            stop()
        path = real_save(*a)
        if point == "K1":
            stop()
        return path
    vault_rotate.save_new_key = save

    from kompany.config.settings import KompanySettings
    try:
        vault_rotate.rotate(KompanySettings.load(None).data_dir, save_to=save_to)
        print("finished")
    except Exception as exc:
        print("stopped: " + type(exc).__name__ + ": " + str(exc))
''')

#: Which key the data uses after the cut-off: the old one (0) or the new one (1).
EXPECT = {"R1": 0, "R2": 0, "R3": 0, "R4": 0, "R5": 1, "R6": 1, "R7": 1, "R8": 1}
#: What the person reads at the next start, per row of section 13.
NOTE = {"R2": "did not begin", "R3": "kept aside for a person to look at", "R4": "did not take effect",
        "R5": "already changed the database", "R6": "already changed the database"}


@pytest.mark.parametrize("mode", ["kill", "disk"])
@pytest.mark.parametrize("point", sorted(EXPECT))
def test_cut_off(data, point, mode):
    k0 = kr.read_key_file(data)
    out = subprocess.run([sys.executable, "-c", CUT, point, mode], capture_output=True, text=True, timeout=300)
    if mode == "kill":
        assert out.returncode == 17, out.stdout + out.stderr
    else:
        assert out.returncode == 0, out.stderr
        if point == "R7":  # the error came after the key file was replaced: the real state is said
            assert "already uses the new key" in out.stdout and "took effect" in out.stdout, out.stdout
        elif point == "R8":  # the keychain is only looked at for the report: the rotation is finished
            assert out.stdout.strip().endswith("finished"), out.stdout
        elif EXPECT[point] == 0:
            assert ("old key is still in use" in out.stdout or "still uses the old key" in out.stdout
                    or "Nothing was changed" in out.stdout), out.stdout
    after = _start()
    assert "error" not in after, after
    assert after["value"] == SECRET
    if point in NOTE and (mode == "kill" or point not in ("R2",)):
        assert any(NOTE[point] in n for n in after["notes"]), (point, after["notes"])
    ring = kr.load_keyring(data)
    used = after["key"]
    assert (used == k0) == (EXPECT[point] == 0)
    assert kr.current(ring)["key"] == used and kr.read_key_file(data) == used
    assert not (data / ".vault-rotation.json").exists()
    assert not list(data.glob(".vault-rotation.json.tmp-*"))
    # No key was lost: the old key is still in the ring.
    assert kr.find(ring, key_fingerprint(k0)) is not None
    # And the next start is quiet and the same.
    again = _start()
    assert again["key"] == used and again["value"] == SECRET
    # A new rotation is not told that an earlier one is unfinished.
    if point in ("R7", "R8"):
        assert _cli("vault", "rotate-key").returncode == 0


#: Rows K1 to K3 (``--save-new-key-to``): the cut-off point, and what the reminder says at the next start.
K_ROWS = {"K0": ("K0", None), "K1": ("K1", "not in use"), "K2": ("R4", "not in use"),
          "K3": ("R5", "holds the current vault key")}


@pytest.mark.parametrize("mode", ["kill", "disk"])
@pytest.mark.parametrize("row", sorted(K_ROWS))
def test_cut_off_with_a_saved_key_file(data, tmp_path, row, mode):
    point, reminder = K_ROWS[row]
    target = tmp_path / "outside" / "new.key"
    target.parent.mkdir()
    out = subprocess.run([sys.executable, "-c", CUT, point, mode, str(target)], capture_output=True, text=True,
                         timeout=300)
    assert out.returncode == (17 if mode == "kill" else 0), out.stdout + out.stderr
    if mode == "kill":
        progress = json.loads((data / ".vault-rotation.json").read_text())
        assert progress["saved_file"]["path"] == str(target.resolve())  # named before the copy is written
    after = _start()
    assert "error" not in after and after["value"] == SECRET, after
    ring = kr.load_keyring(data)
    if row == "K0":
        assert not target.exists() or mode == "disk"
    elif mode == "disk" and row in ("K1", "K2"):
        # design section 7: the database is still on the old key, so the unused copy is deleted and explained
        assert not target.exists()
        assert not any(f["path"] == str(target.resolve()) for f in ring["saved_files"])
        assert not (data / ".vault-rotation.json").exists()
    else:
        assert any(f["path"] == str(target.resolve()) for f in ring["saved_files"])
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert any(reminder in n for n in after["notes"]), after["notes"]
    assert not (data / ".vault-rotation.json").exists()


# --- corrections after the review of steps 1 and 2 (F3, F5, F6, F7) ------------------------

def _cli_patched(patch: str, *args, stdin=None):
    script = textwrap.dedent(patch) + "\nfrom kompany.interfaces.cli import app\napp()\n"
    return subprocess.run([sys.executable, "-c", script] + list(args), capture_output=True, text=True,
                          timeout=300, input=stdin, env=dict(os.environ, COLUMNS="2000"))


@pytest.mark.parametrize("change", ["previous-added", "key-retired"])
def test_f3_a_ring_changed_before_the_lock_is_read_again(data, change):
    k_other = Fernet.generate_key().decode()
    patch = f'''
        from kompany.core import vault_admin
        from kompany.state import vault_keyring as kr
        from pathlib import Path
        import os
        real = vault_admin.folder_alone
        def hooked(d):
            ring = kr.load_keyring(Path(d))
            if {change!r} == "previous-added":
                ring["keys"].append(kr.entry({k_other!r}, "test", "previous"))
            else:
                e = next(x for x in ring["keys"] if x["status"] == "previous")
                e["status"] = "retired"; e.pop("key"); e["retired_at"] = kr.now()
            kr.save_keyring(Path(d), ring)
            return real(d)
        vault_admin.folder_alone = hooked
    '''
    if change == "key-retired":
        assert _cli("vault", "rotate-key").returncode == 0  # one previous key to retire
        retired_fp = kr.find(kr.load_keyring(data), key_fingerprint(
            next(e["key"] for e in kr.load_keyring(data)["keys"] if e["status"] == "previous")))["fingerprint"]
    out = _cli_patched(patch, "vault", "rotate-key")
    assert out.returncode == 0, out.stdout + out.stderr
    ring = kr.load_keyring(data)
    if change == "previous-added":
        assert kr.find(ring, key_fingerprint(k_other))["status"] == "previous"
    else:
        entry = kr.find(ring, retired_fp)
        assert entry["status"] == "retired" and not entry.get("key")


def test_f5_an_error_after_the_rotation_took_effect_says_so_on_the_command_line(data):
    patch = '''
        from kompany.core import vault_rotate
        real_state = vault_rotate._state
        calls = {"n": 0}
        def state(d):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("reading back failed (test)")
            return real_state(d)
        vault_rotate._state = state
    '''
    out = _cli_patched(patch, "vault", "rotate-key")
    assert out.returncode == 1 and "Traceback" not in out.stdout + out.stderr, out.stdout + out.stderr
    assert "already uses the new key" in out.stdout and "took effect" in out.stdout
    assert not (data / ".vault-rotation.json").exists()  # the disk shows the new key everywhere
    assert _cli("vault", "rotate-key").returncode == 0  # not told that an earlier one is unfinished
    after = _start()
    assert after["value"] == SECRET and after["key"] == kr.current(kr.load_keyring(data))["key"]
    assert _cli("vault", "rotate-key").returncode == 0  # not told that an earlier one is unfinished


def test_f5_a_keychain_error_after_the_rotation_does_not_hide_that_it_took_effect(data):
    patch = '''
        from kompany.core import vault_rotate
        def broken(*a, **k):
            raise OSError("keychain look failed (test)")
        vault_rotate._keychain_report = broken
    '''
    out = _cli_patched(patch, "vault", "rotate-key")
    assert out.returncode == 0 and "Rotated" in out.stdout and "keychain was not looked at" in out.stdout
    assert not (data / ".vault-rotation.json").exists()


def test_ctrl_c_right_after_the_key_file_was_replaced_reports_the_real_state(data):
    patch = '''
        from kompany.state import vault_keyring as kr
        real = kr.write_key_file
        def write(d, k):
            real(d, k)
            raise KeyboardInterrupt
        kr.write_key_file = write
    '''
    out = _cli_patched(patch, "vault", "rotate-key")
    assert out.returncode == 130, out.stdout + out.stderr
    new_id = kr.key_id(kr.current(kr.load_keyring(data))["fingerprint"])
    assert "Stopped by the user" in out.stdout and new_id in out.stdout
    after = _start()
    assert after["value"] == SECRET and kr.key_id(key_fingerprint(after["key"])) == new_id


FAKE_KEYRING = textwrap.dedent('''
    import json, os
    class SecretServiceKeyring: pass
    def get_keyring(): return SecretServiceKeyring()
    def get_password(s, a):
        if os.environ.get("FAKE_LOCKED"):
            raise RuntimeError("locked")
        try:
            return json.load(open(os.environ["FAKE_KEYRING_FILE"])).get("key")
        except FileNotFoundError:
            return None
    def set_password(*a):
        open(os.environ["FAKE_KEYRING_FILE"] + ".written", "w").write("x")
        raise AssertionError("never written")
''')


#: The probe's child is isolated (-I) and would not load the fake; in these programs it is started without -I.
FAKE_CHILD = '''
import sys
from kompany.state import keychain_probe
keychain_probe.probe_command = lambda: [sys.executable, "-P", "-m", "kompany.state.keychain_probe"]
'''


@pytest.fixture
def keychain(monkeypatch, tmp_path):
    folder = tmp_path / "fake-keyring"
    folder.mkdir()
    (folder / "keyring.py").write_text(FAKE_KEYRING)
    store = tmp_path / "keychain.json"
    monkeypatch.setenv("PYTHONPATH", str(folder))
    monkeypatch.setenv("FAKE_KEYRING_FILE", str(store))
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "on")
    return store


def test_with_a_keyring_an_unreadable_keychain_does_not_stop_a_rotation_and_is_reported(data, keychain, monkeypatch):
    monkeypatch.setenv("FAKE_LOCKED", "1")
    k0 = kr.read_key_file(data)
    out = _cli_patched(FAKE_CHILD, "vault", "rotate-key")
    assert out.returncode == 0 and kr.read_key_file(data) != k0
    assert "not looked at" in out.stdout and "could not be read" in out.stdout
    conn = sqlite3.connect(str(data / "kompany.db"))
    detail = conn.execute("SELECT detail FROM audit_log WHERE event_type = 'credential_vault.keychain_looked_at'"
                          ).fetchone()[0]
    conn.close()
    assert json.loads(detail)["state"] == "not-looked-at"


def test_a_routine_rotation_in_b_leaves_a_working(data, keychain, tmp_path):
    k_b = kr.read_key_file(data)
    keychain.write_text(json.dumps({"key": k_b}))  # 0.1.40: the last folder made wrote its key there
    a = tmp_path / "folder-a"  # A opens only with the keychain entry
    env = dict(os.environ, KOMPANY_DATA_DIR=str(a))
    script = textwrap.dedent(f'''
        from cryptography.fernet import Fernet
        from kompany.state.database import Database
        from pathlib import Path
        db = Database(Path({str(a)!r}))
        db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES (?, ?, 'x')",
                   ("openai_api_key", Fernet({k_b!r}.encode()).encrypt(b"example-a").decode()))
        db.commit(); db.close()
    ''')
    assert subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, timeout=120).returncode == 0
    out = _cli_patched(FAKE_CHILD, "vault", "rotate-key")
    assert out.returncode == 0 and "still holds an older key" in out.stdout
    assert json.loads(keychain.read_text())["key"] == k_b and not Path(str(keychain) + ".written").exists()
    started = subprocess.run([sys.executable, "-c", FAKE_CHILD + "from kompany.core.engine import KompanyEngine; "
                              "print(KompanyEngine().credentials.get('openai_api_key'))"], env=env,
                             capture_output=True, text=True, timeout=120)
    assert started.stdout.strip().endswith("example-a"), started.stderr


def test_a_half_written_progress_temporary_file_is_found_at_start(data):
    tmp = data / ".vault-rotation.json.tmp-4242"
    tmp.write_text('{"flow": "rot')
    after = _start()
    assert "error" not in after and any("did not begin" in n for n in after["notes"])
    assert not tmp.exists()


def test_f7_too_little_disk_space_refuses_before_anything_changes(data):
    patch = '''
        import shutil, collections
        Usage = collections.namedtuple("Usage", "total used free")
        shutil.disk_usage = lambda p: Usage(1, 1, 1024)
    '''
    k0 = kr.read_key_file(data)
    ring = kr.keyring_path(data).read_text()
    out = _cli_patched(patch, "vault", "rotate-key")
    assert out.returncode == 1 and "not enough free disk space" in out.stdout and "Nothing was changed" in out.stdout
    assert kr.read_key_file(data) == k0 and kr.keyring_path(data).read_text() == ring
    assert not (data / ".vault-rotation.json").exists()


def test_f7_plain_refusals_for_an_existing_save_path_and_a_missing_key_file(data, tmp_path):
    existing = tmp_path / "exists.key"
    existing.write_text("x")
    out = _cli("vault", "rotate-key", "--save-new-key-to", str(existing))
    assert out.returncode == 1 and "already exists" in out.stdout and "Traceback" not in out.stdout + out.stderr
    assert existing.read_text() == "x" and not (data / ".vault-rotation.json").exists()
    missing = _cli("vault", "rotate-key", "--from-file", str(tmp_path / "nothing"))
    assert missing.returncode == 1 and "does not exist" in missing.stdout
    assert "Traceback" not in missing.stdout + missing.stderr


@pytest.mark.parametrize("case", ["no-known-key", "older-ring-key"])
def test_a_rotation_refuses_and_names_a_credential_that_does_not_open(data, case):
    ring = kr.load_keyring(data)
    other = Fernet.generate_key().decode()
    if case == "older-ring-key":
        ring["keys"].append(kr.entry(other, "test", "previous"))
        kr.save_keyring(data, ring)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(other.encode()).encrypt(b"example-second").decode(),))
    conn.commit()
    conn.close()
    k0 = kr.read_key_file(data)
    before = kr.keyring_path(data).read_text()
    out = _cli("vault", "rotate-key")
    assert out.returncode == 1 and "smtp_password" in out.stdout and "openai_api_key" not in out.stdout
    assert ("credential-set" in out.stdout) == (case == "no-known-key")
    assert kr.read_key_file(data) == k0 and kr.keyring_path(data).read_text() == before
    if case == "older-ring-key":  # the start changes the row; then the rotation goes on
        assert _start()["value"] == SECRET
        assert _cli("vault", "rotate-key").returncode == 0
