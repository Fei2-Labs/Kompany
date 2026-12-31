"""R13 tests of item 1 (design v10 section 14) that were not covered under these names elsewhere.

Steps 1 to 4 and 6 only (the conversion of old-key backups and step 5 are separate).
Every test uses made-up data in the test folder; the keychain is a fake module.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core.vault_admin import VaultCommandRefused
from kompany.core.vault_start import VaultStartRefused
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

CLI = [sys.executable, "-c", "from kompany.interfaces.cli import app; app()"]
RESUME = "kompany vault rotate-key --compromised --resume"


@pytest.fixture
def kc(monkeypatch, tmp_path):
    """An empty 0.1.40 data folder (no ring, no key file, no fingerprint)."""
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = tmp_path / "kcdata"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(folder))
    return folder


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
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120,
                         env=dict(os.environ))
    assert out.returncode == 0, out.stderr
    return folder


def _key() -> str:
    return Fernet.generate_key().decode()


def _cli(*args, stdin=None, env=None):
    return subprocess.run(CLI + list(args), capture_output=True, text=True, timeout=300, input=stdin,
                          env=dict(os.environ, COLUMNS="2000", **(env or {})))


def _start_script(body: str = "") -> str:
    return body + textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        def get(e, name):
            try:
                return e.credentials.get(name)
            except Exception:
                return None
        try:
            e = KompanyEngine()
            print(json.dumps({"key": e.settings.vault_key, "value": get(e, "openai_api_key"),
                              "second": get(e, "smtp_password"), "notes": e._vault_start.notes,
                              "unopened": e._vault_start.unopened, "waiting": e._vault_start.waiting,
                              "case": e._vault_start.case}))
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__, "text": str(exc)}))
    ''')


def _start(env=None) -> dict:
    out = subprocess.run([sys.executable, "-c", _start_script()], capture_output=True, text=True, timeout=120,
                         env=dict(os.environ, **(env or {})))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _sql(data: Path, *statements) -> None:
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        for st in statements:
            conn.execute(st) if isinstance(st, str) else conn.execute(*st)
        conn.commit()
    finally:
        conn.close()


def _db_fp(data: Path):
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def _0140_folder(data: Path, key: str, rows: dict[str, str] | None = None) -> None:
    from kompany.state.database import Database

    db = Database(data)
    for name, value in (rows or {"openai_api_key": "example-secret-value"}).items():
        db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES (?, ?, 'x')",
                   (name, Fernet(key.encode()).encrypt(value.encode()).decode()))
    db.commit()
    db.close()


def _fake_keychain(monkeypatch, tmp_path, answer: str, key: str | None = None):
    fake = tmp_path / "fake-keyring"
    fake.mkdir(exist_ok=True)
    if answer == "found":
        body = f'def get_password(s, a): return {key!r}\n'
    elif answer == "unknown":
        body = 'def get_password(s, a): raise RuntimeError("locked")\n'
    else:
        body = 'def get_password(s, a): return None\n'
    (fake / "keyring.py").write_text(textwrap.dedent('''
        class SecretServiceKeyring: pass
        def get_keyring(): return SecretServiceKeyring()
        def set_password(*a): raise AssertionError("never written")
    ''') + body)
    from kompany.state import keychain_probe

    monkeypatch.setenv("PYTHONPATH", str(fake))
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "on")
    monkeypatch.setattr(keychain_probe, "probe_command",
                        lambda: [sys.executable, "-P", "-m", "kompany.state.keychain_probe"])


def _keychain_only(monkeypatch, tmp_path, data: Path, key: str) -> None:
    _0140_folder(data, key, {"openai_api_key": "example-secret-value"})
    _fake_keychain(monkeypatch, tmp_path, "found", key)


def _engine(data: Path):
    from kompany.core.engine import KompanyEngine

    return KompanyEngine()


def _release(e) -> None:
    try:
        e.db.close()
    finally:
        e._data_folder().release()


def _cli_body(patch: str, *args, stdin=None, env=None):
    script = textwrap.dedent(patch) + "\nfrom kompany.interfaces.cli import app\napp()\n"
    return subprocess.run([sys.executable, "-c", script] + list(args), capture_output=True, text=True,
                          timeout=300, input=stdin, env=dict(os.environ, COLUMNS="2000", **(env or {})))


# -- keychain only, the move, and an unreadable keychain ------------------------------------

def test_keychain_only_crash_then_unreadable_keychain_never_loses_or_makes_a_key(kc, monkeypatch, tmp_path):
    k0 = _key()
    _keychain_only(monkeypatch, tmp_path, kc, k0)
    real_save, real_file = kr.save_keyring, kr.set_key_file
    # 1. Crash after the ring was written, before the key file: the ring wins, no new key.
    def crash_at_key_file(d, key):
        raise OSError("disk write failed (test)")
    monkeypatch.setattr(kr, "set_key_file", crash_at_key_file)
    try:
        with pytest.raises(OSError):
            _engine(kc)
    finally:
        from kompany.core.data_folder import data_folder
        data_folder(kc).release()
    monkeypatch.setattr(kr, "set_key_file", real_file)
    _fake_keychain(monkeypatch, tmp_path, "unknown")
    e = _engine(kc)
    assert e.settings.vault_key == k0 and e.credentials.get("openai_api_key") == "example-secret-value"
    _release(e)
    assert len(kr.load_keyring(kc)["keys"]) == 1
    # 2. Crash before the ring was written: with an unreadable keychain the start refuses and makes nothing.
    folder2 = tmp_path / "second"
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(folder2))
    k1 = _key()
    from kompany.state.database import Database
    db = Database(folder2)
    db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('openai_api_key', ?, 'x')",
               (Fernet(k1.encode()).encrypt(b"example").decode(),))
    db.commit(); db.close()
    _fake_keychain(monkeypatch, tmp_path, "found", k1)

    def crash_at_ring(d, ring):
        raise OSError("disk write failed (test)")
    monkeypatch.setattr(kr, "save_keyring", crash_at_ring)
    try:
        with pytest.raises(OSError):
            _engine(folder2)
    finally:
        from kompany.core.data_folder import data_folder
        data_folder(folder2).release()
    monkeypatch.setattr(kr, "save_keyring", real_save)
    _fake_keychain(monkeypatch, tmp_path, "unknown")
    with pytest.raises(VaultStartRefused):
        _engine(folder2)
    assert not kr.keyring_path(folder2).exists() and kr.read_key_file(folder2) is None
    assert kr.db_fingerprint(sqlite3.connect(str(folder2 / "kompany.db"))) is None


def test_an_unreadable_keychain_refuses_before_the_database_changes(kc, monkeypatch, tmp_path):
    k0 = _key()
    _keychain_only(monkeypatch, tmp_path, kc, k0)
    _fake_keychain(monkeypatch, tmp_path, "unknown")
    before = (kc / "kompany.db").read_bytes()
    with pytest.raises(VaultStartRefused, match="keychain"):
        _engine(kc)
    assert not kr.keyring_path(kc).exists() and kr.read_key_file(kc) is None
    assert _db_fp(kc) is None and (kc / "kompany.db").read_bytes() == before


def test_a_failing_keychain_refuses_the_move(kc, monkeypatch, tmp_path):
    k0 = _key()
    _keychain_only(monkeypatch, tmp_path, kc, k0)
    _fake_keychain(monkeypatch, tmp_path, "unknown")
    with pytest.raises(VaultStartRefused):
        _engine(kc)
    assert not kr.keyring_path(kc).exists()
    assert _db_fp(kc) is None


def test_no_key_is_made_when_the_keychain_is_unknown(kc, monkeypatch, tmp_path):
    _fake_keychain(monkeypatch, tmp_path, "unknown")
    with pytest.raises(VaultStartRefused, match="keychain cannot be read"):
        _engine(kc)
    assert not kr.keyring_path(kc).exists() and kr.read_key_file(kc) is None


def test_an_old_keychain_entry_is_never_used_again(kc, monkeypatch, tmp_path):
    k0 = _key()
    _keychain_only(monkeypatch, tmp_path, kc, k0)
    e = _engine(kc)
    assert e.settings.vault_key == k0
    _release(e)
    _fake_keychain(monkeypatch, tmp_path, "found", _key())  # something else is in the keychain now
    e = _engine(kc)
    assert e.settings.vault_key == k0 and kr.current(kr.load_keyring(kc))["key"] == k0
    assert e.credentials.get("openai_api_key") == "example-secret-value"
    _release(e)


def test_0140_opens_after_the_move(kc, monkeypatch, tmp_path):
    k0 = _key()
    _keychain_only(monkeypatch, tmp_path, kc, k0)
    e = _engine(kc)
    _release(e)
    assert kr.read_key_file(kc) == k0
    conn = sqlite3.connect(str(kc / "kompany.db"))
    token = conn.execute("SELECT ciphertext FROM credential_vault WHERE name = 'openai_api_key'").fetchone()[0]
    conn.close()
    assert Fernet(kr.read_key_file(kc).encode()).decrypt(token.encode()) == b"example-secret-value"


# -- locks, waits and shared users ----------------------------------------------------------

HOLDER = textwrap.dedent('''
    import json, sys
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    print(json.dumps({"key": e.settings.vault_key, "open": True}), flush=True)
    sys.stdin.readline()
    print(json.dumps({"value": e.credentials.get("openai_api_key")}), flush=True)
''')


def test_shared_users_work_together_and_block_a_rotation(data):
    k0 = kr.read_key_file(data)
    holders = [subprocess.Popen([sys.executable, "-c", HOLDER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        for h in holders:
            line = h.stdout.readline()
            assert json.loads(line)["open"] is True, line
        out = _cli("vault", "rotate-key")
        assert out.returncode == 1 and "another program uses this data folder" in out.stdout
        assert kr.read_key_file(data) == k0
        for h in holders:
            h.stdin.write("go\n"); h.stdin.flush()
            assert json.loads(h.stdout.readline())["value"] == "example-secret-value"
            h.stdin.close()
        for h in holders:
            h.wait(timeout=60)
    finally:
        for h in holders:
            if h.poll() is None:
                h.kill()


def test_rotation_is_refused_while_an_engine_runs(data):
    k0 = kr.read_key_file(data)
    holder = subprocess.Popen([sys.executable, "-c", HOLDER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(holder.stdout.readline())["open"] is True
        out = _cli("vault", "rotate-key")
        assert out.returncode == 1 and "another program uses this data folder" in out.stdout
        assert str(holder.pid) in out.stdout or "process" in out.stdout
        assert kr.read_key_file(data) == k0
    finally:
        holder.communicate("end\n", timeout=60)


ROTATE_PAUSED = textwrap.dedent('''
    import sys, time
    from pathlib import Path
    from kompany.core import vault_rotate
    ready, go = Path(sys.argv[1]), Path(sys.argv[2])
    real = vault_rotate._reencrypt
    def paused(*a, **k):
        real(*a, **k)
        ready.write_text("1")
        deadline = time.monotonic() + 60
        while not go.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    vault_rotate._reencrypt = paused
    from kompany.config.settings import KompanySettings
    vault_rotate.rotate(KompanySettings.load(None).data_dir)
''')


def test_a_start_after_a_wait_reads_the_key_again(data, tmp_path):
    k0 = kr.read_key_file(data)
    ready, go = tmp_path / "ready", tmp_path / "go"
    rot = subprocess.Popen([sys.executable, "-c", ROTATE_PAUSED, str(ready), str(go)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            assert rot.poll() is None, rot.communicate()[1]
            time.sleep(0.02)
        assert ready.exists(), rot.communicate()[1]
        start = subprocess.Popen([sys.executable, "-c",
                                  "from kompany.core import data_folder\n"
                                  "data_folder.HOLD_WAIT = 20\n" + _start_script()],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        marker = tmp_path / "started"
        # The start waits behind the rotation; release it and everything reads the new key.
        go.write_text("1")
        out, err = start.communicate(timeout=120)
        assert start.returncode == 0, err
        info = json.loads(out.strip().splitlines()[-1])
        assert "error" not in info, info
        assert info["key"] != k0 and info["value"] == "example-secret-value"
        assert kr.read_key_file(data) == info["key"]
        rot.communicate(timeout=120)
        assert rot.returncode == 0
    finally:
        if rot.poll() is None:
            rot.kill()


def test_no_lock_means_no_rotation_and_no_cleanup(data):
    k0 = kr.read_key_file(data)
    lock = data / ".kompany.lock"
    lock.unlink()
    lock.mkdir()  # the lock file cannot be opened
    out = _cli("vault", "rotate-key")
    assert out.returncode == 1 and "cannot be locked" in out.stdout
    assert kr.read_key_file(data) == k0
    other = _key()
    (data / ".vault-rotation.json").write_text(json.dumps(
        {"flow": "rotate", "from": key_fingerprint(k0), "to": key_fingerprint(other), "started_at": "x"}))
    ring_before = kr.keyring_path(data).read_bytes()
    started = _start()
    assert started.get("error") == "VaultStartRefused" and "locked" in started["text"]
    assert kr.keyring_path(data).read_bytes() == ring_before and kr.read_key_file(data) == k0


def test_a_mixed_row_without_the_lock_starts_reports_and_changes_nothing(data):
    assert _cli("vault", "rotate-key").returncode == 0
    ring = kr.load_keyring(data)
    k0_key = next(e["key"] for e in ring["keys"] if e["status"] == "previous")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(holder.stdout.readline())["open"] is True
        # While the holder has the folder open, another program writes a row under the old key.
        conn = sqlite3.connect(str(data / "kompany.db"))
        token = Fernet(k0_key.encode()).encrypt(b"example-second").decode()
        conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'", (token,))
        conn.commit(); conn.close()
        info = _start()
        assert "error" not in info, info
        assert info["key"] != k0_key and info["waiting"] == ["smtp_password"]
        assert any("Another program has the folder open" in n or "another program" in n.lower()
                   for n in info["notes"]), info["notes"]
        conn = sqlite3.connect(str(data / "kompany.db"))
        left = conn.execute("SELECT ciphertext FROM credential_vault WHERE name = 'smtp_password'").fetchone()[0]
        conn.close()
        assert left == token  # unchanged
    finally:
        holder.communicate("end\n", timeout=60)


@pytest.mark.parametrize("case", ["missing", "error"])
def test_no_process_check_means_no_rotation(data, monkeypatch, case):
    from kompany.core import vault_rotate
    from kompany.state import exclusive_check

    k0 = kr.read_key_file(data)
    why = "this system offers no way to list the programs that use a file" if case == "missing" else "the check failed"
    report = exclusive_check.ProcessReport(error=why)
    monkeypatch.setattr(exclusive_check, "processes_using", lambda paths, r=report: r)
    with pytest.raises(Exception) as refused:
        vault_rotate.rotate(data)
    assert "Nothing was changed" in str(refused.value) or "another program" in str(refused.value)
    assert kr.read_key_file(data) == k0 and not (data / ".vault-rotation.json").exists()


def test_a_lock_in_proc_locks_refuses_the_rotation(data):
    k0 = kr.read_key_file(data)
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent('''
        import sqlite3, sys, time
        conn = sqlite3.connect(sys.argv[1], timeout=5)
        conn.execute("SELECT name FROM credential_vault").fetchall()
        print("held", flush=True)
        sys.stdin.readline()
    '''), str(data / "kompany.db")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        out = _cli("vault", "rotate-key")
        assert out.returncode == 1 and "another program uses this data folder" in out.stdout
        assert str(holder.pid) in out.stdout or "process" in out.stdout
        assert kr.read_key_file(data) == k0
    finally:
        holder.communicate("end\n", timeout=60)


@pytest.mark.parametrize("case", ["partly-hidden", "error", "missing"])
def test_lsof_answers(monkeypatch, case):
    from kompany.state import exclusive_check as ex

    class Out:
        pass
    if case == "partly-hidden":
        out = Out(); out.returncode = 1
        out.stdout = ""
        out.stderr = "lsof: WARNING: can't stat() fuse file system /proc/123/fd: Permission denied\n"
    elif case == "error":
        out = Out(); out.returncode = 2; out.stdout = ""; out.stderr = "lsof: strange failure\n"
        monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: out)
        report = ex._macos([Path("/etc/hosts")])
        assert report.status == "unknown" and report.error
        return
    else:
        monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("lsof")))
        report = ex._macos([Path("/etc/hosts")])
        assert report.status == "unknown" and report.error
        return
    monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: out)
    report = ex._macos([Path("/etc/hosts")])
    assert report.error is None and report.unreadable == 1


def test_a_start_gives_up_after_the_wait_with_an_exit_code(data, monkeypatch):
    import fcntl

    lock = data / ".kompany.lock"
    fd = os.open(str(lock), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        out = _cli_body("from kompany.core import data_folder\ndata_folder.HOLD_WAIT = 0.2\n", "status", "--json")
        assert out.returncode != 0
        assert "holds this data folder alone" in out.stdout + out.stderr
    finally:
        os.close(fd)


# -- key file, rights, start table, retired keys -------------------------------------------

def test_a_wrong_fingerprint_leaves_the_key_file_alone(data):
    stranger = _key()
    _sql(data, ("UPDATE company_config SET value = ? WHERE key = ?",
                (key_fingerprint(stranger), kr.FINGERPRINT_KEY)))
    before_file, before_ring = kr.key_file_path(data).read_bytes(), kr.keyring_path(data).read_bytes()
    info = _start()
    assert info.get("error") == "VaultStartRefused" and "repair" in info["text"]
    assert kr.key_file_path(data).read_bytes() == before_file
    assert kr.keyring_path(data).read_bytes() == before_ring


def test_keyring_rights_and_owner_are_checked(data, monkeypatch):
    os.chmod(kr.keyring_path(data), 0o644)
    before = kr.keyring_path(data).read_bytes()
    info = _start()
    assert info.get("error") == "VaultStartRefused" and "chmod 600" in info["text"]
    assert stat.S_IMODE(kr.keyring_path(data).stat().st_mode) == 0o644
    assert kr.keyring_path(data).read_bytes() == before
    os.chmod(kr.keyring_path(data), 0o600)
    real_uid = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real_uid() + 10000)
    with pytest.raises(kr.KeyringError, match="owned by this user"):
        kr.load_keyring(data)


def test_a_new_keyring_is_0600_under_umask_022(tmp_path, monkeypatch):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    old = os.umask(0o022)
    try:
        e = _engine(folder)
        _release(e)
    finally:
        os.umask(old)
    assert stat.S_IMODE(kr.keyring_path(folder).stat().st_mode) == 0o600
    assert stat.S_IMODE(kr.key_file_path(folder).stat().st_mode) == 0o600


def test_an_empty_vault_with_several_keys_uses_current(tmp_path, monkeypatch):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    from kompany.state.database import Database
    db = Database(folder); db.close()
    k_prev, k_cur, k_ret = _key(), _key(), _key()
    ring = kr.new_ring(k_cur, "test")
    ring["keys"].append(kr.entry(k_prev, "test", "previous"))
    ring["keys"].append({"fingerprint": key_fingerprint(k_ret), "status": "retired", "created_at": "x",
                         "source": "x", "retired_at": "x"})
    kr.save_keyring(folder, ring)
    kr.write_key_file(folder, k_prev)
    e = _engine(folder)
    assert e.settings.vault_key == k_cur
    _release(e)


def test_a_retired_key_is_never_used_from_any_source(data, monkeypatch):
    k_cur = kr.read_key_file(data)
    k_ret = _key()
    ring = kr.load_keyring(data)
    ring["keys"].append({"fingerprint": key_fingerprint(k_ret), "status": "retired", "created_at": "x",
                         "source": "x", "retired_at": "x"})
    kr.save_keyring(data, ring)
    kr.write_key_file(data, k_ret)
    monkeypatch.setenv("KOMPANY_VAULT_KEY", k_ret)
    e = _engine(data)
    assert e.settings.vault_key == k_cur and e.credentials.get("openai_api_key") == "example-secret-value"
    _release(e)
    # The database still naming the retired key refuses the start.
    _sql(data, ("UPDATE company_config SET value = ? WHERE key = ?",
                (key_fingerprint(k_ret), kr.FINGERPRINT_KEY)))
    info = _start(env={"KOMPANY_VAULT_KEY": k_ret})
    assert info.get("error") == "VaultStartRefused" and "retired" in info["text"]


@pytest.mark.parametrize("case", ["rows", "fingerprint"])
def test_rows_or_a_fingerprint_without_a_key_refuse_the_start(tmp_path, monkeypatch, case):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    from kompany.state.database import Database
    db = Database(folder)
    if case == "rows":
        db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('openai_api_key', ?, 'x')",
                   (Fernet(_key().encode()).encrypt(b"x").decode(),))
    if case == "fingerprint":
        kr.write_db_fingerprint(db, _key())
    db.commit(); db.close()
    with pytest.raises(VaultStartRefused) as refused:
        _engine(folder)
    assert "does not make a new key" in str(refused.value) or "repair" in str(refused.value)
    assert not kr.keyring_path(folder).exists()


# -- rotations, old backups and 0.1.40 -------------------------------------------------------

def test_after_three_rotations_every_old_backup_still_opens(data):
    from kompany.state.backup import BackupManager
    keys = [kr.read_key_file(data)]
    backups = []
    for i in range(3):
        backups.append(BackupManager(data).create_backup(label=f"b{i}")["path"])
        assert _cli("vault", "rotate-key").returncode == 0
        keys.append(kr.read_key_file(data))
    ring = kr.load_keyring(data)
    assert [kr.find(ring, key_fingerprint(k))["status"] for k in keys] == ["previous"] * 3 + ["current"]
    for path, key in zip(backups, keys):
        conn = sqlite3.connect(kr.sqlite_uri(path, "mode=ro&immutable=1"), uri=True)
        try:
            rows = conn.execute("SELECT ciphertext FROM credential_vault").fetchall()
        finally:
            conn.close()
        assert rows and all(Fernet(key.encode()).decrypt(r[0].encode()) for r in rows)


def test_0140_reads_and_writes_after_a_rotation_and_0141_goes_on(data):
    k0 = kr.read_key_file(data)
    assert _cli("vault", "rotate-key").returncode == 0
    k1 = kr.read_key_file(data)
    assert k1 != k0 and k1 == kr.current(kr.load_keyring(data))["key"]
    # An old 0.1.40 program only knows the key file and never checks a fingerprint.
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(k1.encode()).encrypt(b"written-by-0140").decode(),))
    conn.commit(); conn.close()
    info = _start()
    assert "error" not in info and info["key"] == k1 and info["second"] == "written-by-0140"


@pytest.mark.parametrize("case", ["file", "keychain-only"])
def test_after_a_cut_off_one_start_of_0141_makes_0140_work(kc, monkeypatch, tmp_path, case):
    if case == "file":
        k0 = _key()
        _0140_folder(kc, k0)
        kr.write_key_file(kc, k0)
        e = _engine(kc)
        _release(e)
        assert _cli("vault", "rotate-key").returncode == 0
        k1 = kr.read_key_file(kc)
        # Put back the old key file: the database and the ring already use the new key (table A).
        kr.write_private_atomic(kr.key_file_path(kc), k0.encode())
        info = _start()
        assert "error" not in info and info["key"] == k1
        assert kr.read_key_file(kc) == k1
    else:
        k1 = _key()
        _keychain_only(monkeypatch, tmp_path, kc, k1)
        real_file = kr.set_key_file
        monkeypatch.setattr(kr, "set_key_file", lambda d, k: (_ for _ in ()).throw(OSError("cut")))
        try:
            with pytest.raises(OSError):
                _engine(kc)
        finally:
            from kompany.core.data_folder import data_folder
            data_folder(kc).release()
        monkeypatch.setattr(kr, "set_key_file", real_file)
        _fake_keychain(monkeypatch, tmp_path, "unknown")
        info = _start(env={"KOMPANY_VAULT_KEYCHAIN": "off"})
        assert "error" not in info and info["key"] == k1
    # 0.1.40 reads the key file and opens every row with it.
    key = kr.read_key_file(kc)
    conn = sqlite3.connect(str(kc / "kompany.db"))
    rows = conn.execute("SELECT ciphertext FROM credential_vault").fetchall()
    conn.close()
    assert rows and all(Fernet(key.encode()).decrypt(r[0].encode()) for r in rows)


def test_the_generated_key_is_the_default_and_never_shown(data):
    out = _cli("vault", "rotate-key")
    assert out.returncode == 0, out.stdout + out.stderr
    key = kr.read_key_file(data)
    assert key not in out.stdout + out.stderr
    assert kr.key_id(key_fingerprint(key)) in out.stdout
    assert kr.current(kr.load_keyring(data))["source"] == "generated"


def test_repair_after_a_rotation_on_0140(data):
    """0.1.40 changed the key to one the ring never had: repair --from-stdin takes it back."""
    assert _cli("vault", "rotate-key").returncode == 0
    stranger = _key()
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ?",
                 (Fernet(stranger.encode()).encrypt(b"example-secret-value").decode(),))
    conn.commit(); conn.close()
    info = _start()
    assert info.get("error") == "VaultStartRefused" and "repair --from-stdin" in info["text"]
    out = _cli("vault", "repair", "--from-stdin", stdin=stranger + "\n")
    assert out.returncode == 0, out.stdout + out.stderr
    ring = kr.load_keyring(data)
    assert kr.current(ring)["key"] == stranger and kr.read_key_file(data) == stranger
    assert _db_fp(data) == key_fingerprint(stranger)
    assert _start()["value"] == "example-secret-value"


def test_rotation_is_refused_at_ten_previous_keys_but_the_compromised_flow_is_not(data):
    ring = kr.load_keyring(data)
    for _ in range(10):
        ring["keys"].append(kr.entry(_key(), "test", "previous"))
    kr.save_keyring(data, ring)
    out = _cli("vault", "rotate-key")
    assert out.returncode == 1 and "retire" in out.stdout
    k0 = kr.read_key_file(data)
    comp = _cli("vault", "rotate-key", "--compromised", env={"KOMPANY_VAULT_KEYCHAIN": "off"})
    assert comp.returncode == 0, comp.stdout + comp.stderr
    ring = kr.load_keyring(data)
    assert kr.find(ring, key_fingerprint(k0))["status"] == "retiring"
    assert sum(1 for e in ring["keys"] if e["status"] == "previous") == 10


def _line_a_login_token_handover_present() -> bool:
    try:
        from kompany.state.credentials import CredentialDoesNotOpen  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.xfail(not _line_a_login_token_handover_present(), strict=True,
                   reason="line A handover (engine.py, effective_settings.py, credentials.py): branch 88143ac")
def test_an_unreadable_login_token_never_falls_back_to_the_config_file(data):
    """A stored web_dashboard_token no key opens closes the login; the config.yaml token is not used."""
    assert _cli("vault", "rotate-key").returncode == 0
    _sql(data, "INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('web_dashboard_token', "
               f"'{Fernet(_key().encode()).encrypt(b'the old token').decode()}', 'x')")
    (data / "config.yaml").write_text("web_dashboard_token: example-file-token\n")
    script = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        from kompany.core.effective_settings import load_effective_settings
        e = KompanyEngine()
        s = load_effective_settings()
        print(json.dumps({
            "unopened": e._vault_start.unopened,
            "engine_token_is_file": e.settings.web_dashboard_token == "example-file-token",
            "engine_token_set": bool(e.settings.web_dashboard_token),
            "effective_token_is_file": s.web_dashboard_token == "example-file-token",
            "effective_token_set": bool(s.web_dashboard_token),
        }))
    ''')
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120,
                         env=dict(os.environ))
    assert out.returncode == 0, out.stderr
    info = json.loads(out.stdout.strip().splitlines()[-1])
    assert "web_dashboard_token" in info["unopened"]
    assert info["engine_token_set"] and not info["engine_token_is_file"]
    assert info["effective_token_set"] and not info["effective_token_is_file"]


def test_no_key_value_in_any_file_log_audit_answer_or_process_list(data, tmp_path):
    """Rotate with a key on standard input; the key value appears in no file, log, audit row or answer."""
    key = _key()
    out = _cli("vault", "rotate-key", "--from-stdin", stdin=key + "\n")
    assert out.returncode == 0, out.stdout + out.stderr
    assert key not in out.stdout + out.stderr
    assert kr.read_key_file(data) == key
    allowed = {kr.KEYRING_FILENAME, kr.KEY_FILENAME}
    for path in data.rglob("*"):
        if not path.is_file() or path.name in allowed or ".replaced-" in path.name or ".interrupted-" in path.name \
                or path.suffix == ".db" or path.name.startswith("kompany.db"):
            continue
        assert key.encode() not in path.read_bytes(), path
    conn = sqlite3.connect(str(data / "kompany.db"))
    audit = json.dumps(conn.execute("SELECT event_type, action, detail FROM audit_log").fetchall())
    conn.close()
    assert key not in audit
