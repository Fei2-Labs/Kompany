"""Rotating the vault key also changes the key stored on this machine.

The engine reads the key at start from ``KOMPANY_VAULT_KEY``, the key file
``.vault-master.key`` or the keychain. A rotation must leave, after a failure
or a crash at any step, a stored key that opens the vault, and the next start
must read the vault. The keychain here is always a fake backed by a file in
the test folder: no test reaches a real keychain.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.core.approval_identity import CLI, Actor, ApprovalRefused, VaultKeyRotationRefused
from kompany.core.engine import KompanyEngine
from kompany.state import vault_keys, vault_rotation
from kompany.state.credentials import KEY_CHANGED_ELSEWHERE_TEXT, CredentialVaultError
from tests.approval_cards import audit_rows

SECRET = "example-secret-0123456789"
SERVICE = "kompany-test-rotation"
ACCOUNT = "test-vault-key"

FAKE_KEYRING = textwrap.dedent('''
    """A keychain stand-in for tests: a JSON file, never a real keychain."""
    import json, os

    def _path():
        return os.environ["FAKE_KEYRING_FILE"]

    def _load():
        try:
            with open(_path()) as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def get_password(service, account):
        return _load().get(service + "/" + account)

    def set_password(service, account, value):
        if os.path.exists(_path() + ".fail"):
            raise RuntimeError("keychain refused")
        data = _load()
        if not os.path.exists(_path() + ".lie"):
            data[service + "/" + account] = value
        with open(_path(), "w") as fh:
            json.dump(data, fh)
''')


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Data folder, fake keychain and an environment without a vault key."""
    keyring_dir = tmp_path / "fake-keyring"
    keyring_dir.mkdir()
    (keyring_dir / "keyring.py").write_text(FAKE_KEYRING)
    keyring_file = tmp_path / "keyring.json"
    monkeypatch.setenv("FAKE_KEYRING_FILE", str(keyring_file))
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN_SERVICE", SERVICE)
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN_ACCOUNT", ACCOUNT)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    sys.path.insert(0, str(keyring_dir))
    sys.modules.pop("keyring", None)
    import keyring as fake

    assert fake.__file__.startswith(str(keyring_dir))
    monkeypatch.setattr(vault_keys, "_load_keyring", lambda: fake)

    class World:
        data_dir = Path(os.environ["KOMPANY_DATA_DIR"])
        paths = vault_rotation.KeyPaths(Path(os.environ["KOMPANY_DATA_DIR"]))

        def keychain(self):
            return fake.get_password(SERVICE, ACCOUNT)

        def set_keychain(self, value):
            fake.set_password(SERVICE, ACCOUNT, value)

        def keychain_fails(self, on=True):
            flag = Path(str(keyring_file) + ".fail")
            flag.touch() if on else flag.unlink(missing_ok=True)

        def keychain_lies(self):
            Path(str(keyring_file) + ".lie").touch()

        def child_env(self):
            env = dict(os.environ)
            # Child processes only ever see the test's own data folder.
            assert Path(env["KOMPANY_DATA_DIR"]).resolve() == self.data_dir.resolve()
            assert str(tmp_path) in env["KOMPANY_DATA_DIR"]
            env["PYTHONPATH"] = os.pathsep.join([str(keyring_dir), str(Path(__file__).resolve().parents[1])])
            return env

        def leftovers(self):
            return sorted(p.name for p in (self.paths.new, self.paths.old) if p.exists())

    yield World()
    sys.path.remove(str(keyring_dir))
    sys.modules.pop("keyring", None)


def _open() -> KompanyEngine:
    return KompanyEngine()


def _close(engine: KompanyEngine) -> None:
    engine.db.close()


def _new_key() -> str:
    return Fernet.generate_key().decode()


def _restart_and_read(world) -> dict:
    """Open the data folder in a fresh process and read the secret back."""
    script = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine()
        try:
            value = e.credentials.get("telegram_bot_token")
        except Exception as exc:
            value = "ERROR: " + str(exc)
        print(json.dumps({"value": value, "key": e.settings.vault_key, "source": e._vault_key_source}))
    ''')
    out = subprocess.run([sys.executable, "-c", script], env=world.child_env(), capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _key_file(world) -> str | None:
    return vault_rotation.read_key_file(world.paths.key)


# --- Every source ------------------------------------------------------------

def test_file_source_rotation_changes_the_key_file_and_survives_a_restart(world):
    engine = _open()
    assert engine._vault_key_source == "generated"
    old = engine.settings.vault_key
    assert _key_file(world) == old
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    new = _new_key()

    result = engine.rotate_credential_key(new, actor=Actor(CLI))

    assert result["rotated"] == 1
    assert _key_file(world) == new
    assert vault_rotation.read_key_file(world.paths.previous) == old
    assert world.leftovers() == []
    assert oct(world.paths.key.stat().st_mode & 0o777) == "0o600"
    assert engine.credentials.get("telegram_bot_token") == SECRET
    assert new not in json.dumps(result) and old not in json.dumps(result)
    rows = audit_rows(engine, "credential_vault.key_rotated")
    assert rows and rows[-1]["entrance"] == CLI
    assert new not in json.dumps(rows) and old not in json.dumps(rows)
    _close(engine)

    after = _restart_and_read(world)
    assert after == {"value": SECRET, "key": new, "source": "file"}


def test_keychain_source_rotation_changes_the_keychain_and_the_file(world):
    old = _new_key()
    world.set_keychain(old)
    engine = _open()
    assert engine._vault_key_source == "keychain"
    assert _key_file(world) == old  # the start copies the key into the file
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    new = _new_key()

    result = engine.rotate_credential_key(new, actor=Actor(CLI))

    assert result["keychain"] == "changed"
    assert world.keychain() == new
    assert _key_file(world) == new
    _close(engine)
    assert _restart_and_read(world)["value"] == SECRET
    # Without the file, the keychain alone still opens the vault.
    world.paths.key.unlink()
    after = _restart_and_read(world)
    assert after["value"] == SECRET and after["source"] == "keychain"


def test_a_keychain_entry_with_another_key_is_left_alone(world):
    engine = _open()
    other = _new_key()
    world.set_keychain(other)
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))

    result = engine.rotate_credential_key(_new_key(), actor=Actor(CLI))

    assert result["keychain"] == "holds another key; not changed"
    assert world.keychain() == other
    _close(engine)
    assert _restart_and_read(world)["value"] == SECRET


def test_environment_source_is_refused_plainly_and_nothing_changes(world, monkeypatch):
    key = _new_key()
    monkeypatch.setenv("KOMPANY_VAULT_KEY", key)
    engine = _open()
    assert engine._vault_key_source == "given"
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    before = engine.db.execute("SELECT ciphertext FROM credential_vault").fetchall()

    with pytest.raises(VaultKeyRotationRefused) as refused:
        engine.rotate_credential_key(_new_key(), actor=Actor(CLI))

    assert "KOMPANY_VAULT_KEY" in str(refused.value) and "nothing was changed" in str(refused.value)
    assert isinstance(refused.value, ApprovalRefused)  # 403 with the text at the API
    assert engine.db.execute("SELECT ciphertext FROM credential_vault").fetchall() == before
    assert engine.settings.vault_key == key
    assert not world.paths.key.exists() and world.leftovers() == []
    assert audit_rows(engine, "credential_vault.key_rotation_refused")
    assert key not in json.dumps(audit_rows(engine, "credential_vault.key_rotation_refused"))
    _close(engine)
    assert _restart_and_read(world)["value"] == SECRET


def test_an_entrance_that_may_not_rotate_hears_that_first(world, monkeypatch):
    monkeypatch.setenv("KOMPANY_VAULT_KEY", _new_key())
    engine = _open()
    with pytest.raises(ApprovalRefused) as refused:
        engine.rotate_credential_key(_new_key(), actor=Actor("api"))
    assert not isinstance(refused.value, VaultKeyRotationRefused)


def test_invalid_or_same_new_key_is_refused_before_anything_changes(world):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    old = engine.settings.vault_key
    for bad in ("not-a-key", old):
        with pytest.raises(CredentialVaultError):
            engine.rotate_credential_key(bad, actor=Actor(CLI))
    assert _key_file(world) == old and world.leftovers() == []
    assert engine.credentials.get("telegram_bot_token") == SECRET


# --- A failure at every step -------------------------------------------------

def _fail_when(monkeypatch, module, name, predicate):
    real = getattr(module, name)

    def wrapper(*args, **kwargs):
        if predicate(*args, **kwargs):
            raise OSError(f"injected failure in {name}")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)


STEPS = ("write_old", "write_new", "keychain_set", "keychain_readback", "reencrypt", "audit", "commit",
         "replace_key")


@pytest.mark.parametrize("step", STEPS)
def test_a_failure_at_any_step_keeps_the_old_key_working(world, monkeypatch, step):
    old = _new_key()
    world.set_keychain(old)
    engine = _open()
    assert engine._vault_key_source == "keychain"
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    new = _new_key()

    if step == "write_old":
        _fail_when(monkeypatch, vault_rotation, "write_key_file", lambda p, k: p.name.endswith(".old"))
    elif step == "write_new":
        _fail_when(monkeypatch, vault_rotation, "write_key_file", lambda p, k: p.name.endswith(".new"))
    elif step == "keychain_set":
        world.keychain_fails()
    elif step == "keychain_readback":
        world.keychain_lies()
    elif step == "reencrypt":
        _fail_when(monkeypatch, vault_rotation, "store_fingerprint", lambda *a: True)
    elif step == "audit":
        real_record = engine.audit.record

        def record(event_type, *args, **kwargs):
            if event_type == "credential_vault.key_rotated":
                raise OSError("injected failure in the audit row")
            return real_record(event_type, *args, **kwargs)

        monkeypatch.setattr(engine.audit, "record", record)
    elif step == "commit":
        _fail_commit_once(engine)
    elif step == "replace_key":
        _fail_when(monkeypatch, vault_rotation, "replace_file", lambda src, dst: dst.name == ".vault-master.key")

    with pytest.raises((OSError, CredentialVaultError)):
        engine.rotate_credential_key(new, actor=Actor(CLI))

    world.keychain_fails(False)
    assert engine.settings.vault_key == old
    assert engine.credentials.get("telegram_bot_token") == SECRET
    assert _key_file(world) == old
    if step != "keychain_readback":  # a keychain that drops writes never held the new key
        assert world.keychain() == old
    assert world.leftovers() == []
    assert not audit_rows(engine, "credential_vault.key_rotated") or step == "replace_key"
    _close(engine)
    after = _restart_and_read(world)
    assert after["value"] == SECRET and after["key"] == old


def _fail_commit_once(engine):
    """Make the next COMMIT of this engine's connection fail."""

    class Connection:
        def __init__(self, real):
            self._real = real

        def commit(self):
            engine.db._conn = self._real
            raise OSError("injected failure in commit")

        def __getattr__(self, name):
            return getattr(self._real, name)

    engine.db._conn = Connection(engine.db.conn)


def test_replace_failure_with_a_failed_roll_back_keeps_the_new_key_for_the_next_start(world, monkeypatch):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    old = engine.settings.vault_key
    new = _new_key()
    real_rotate = type(engine.credentials).rotate_key

    def rotate(store, key):
        if key == old:
            raise OSError("injected failure in the roll-back")
        return real_rotate(store, key)

    # A local patch only: undoing the fixture's patches would point the
    # child process at another data folder.
    with pytest.MonkeyPatch.context() as local:
        _fail_when(local, vault_rotation, "replace_file", lambda src, dst: dst.name == ".vault-master.key")
        local.setattr(type(engine.credentials), "rotate_key", rotate)
        with pytest.raises(CredentialVaultError) as failed:
            engine.rotate_credential_key(new, actor=Actor(CLI))

    assert "next start finishes the rotation" in str(failed.value)
    assert engine.credentials.get("telegram_bot_token") == SECRET  # the running engine uses the new key
    assert vault_rotation.read_key_file(world.paths.new) == new
    _close(engine)
    after = _restart_and_read(world)
    assert after["value"] == SECRET and after["key"] == new
    assert _key_file(world) == new and world.leftovers() == []


# --- A crash at every step, then a restart -----------------------------------

CRASH_CHILD = textwrap.dedent('''
    import os, sys
    from kompany.core.approval_identity import Actor
    from kompany.core.engine import KompanyEngine
    from kompany.state import vault_keys, vault_rotation

    point, new_key = sys.argv[1], sys.argv[2]

    def crash():
        os._exit(17)

    real_write = vault_rotation.write_key_file
    def write_key_file(path, key):
        real_write(path, key)
        if (point == "after_old" and path.name.endswith(".old")) or (
                point == "after_new" and path.name.endswith(".new")):
            crash()
    vault_rotation.write_key_file = write_key_file

    real_set = vault_keys.set_vault_key_in_keychain
    def set_vault_key_in_keychain(key, service, account):
        ok = real_set(key, service, account)
        if point == "after_keychain":
            crash()
        return ok
    vault_keys.set_vault_key_in_keychain = set_vault_key_in_keychain

    real_store = vault_rotation.store_fingerprint
    def store_fingerprint(db, key):
        real_store(db, key)
        if point == "before_commit":
            crash()
    vault_rotation.store_fingerprint = store_fingerprint

    real_replace = vault_rotation.replace_file
    def replace_file(src, dst):
        if point == "after_commit":
            crash()
        real_replace(src, dst)
        if point == "after_key_replace" and dst.name == ".vault-master.key":
            crash()
    vault_rotation.replace_file = replace_file

    e = KompanyEngine()
    if os.environ.get("DROP_KEY_FILE"):
        os.unlink(vault_rotation.KeyPaths(e.settings.data_dir).key)
    e.rotate_credential_key(new_key, actor=Actor("cli"))
    print("finished without a crash")
''')

CRASH_POINTS = ("after_old", "after_new", "after_keychain", "before_commit", "after_commit",
                "after_key_replace")


@pytest.mark.parametrize("point", CRASH_POINTS)
@pytest.mark.parametrize("keychain_only", (False, True), ids=("file", "keychain-only"))
def test_a_crash_at_any_step_is_finished_or_undone_at_the_next_start(world, point, keychain_only):
    old = _new_key()
    world.set_keychain(old)
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    _close(engine)
    new = _new_key()
    env = world.child_env()
    if keychain_only:
        env["DROP_KEY_FILE"] = "1"

    crashed = subprocess.run([sys.executable, "-c", CRASH_CHILD, point, new], env=env,
                             capture_output=True, text=True, timeout=120)
    assert crashed.returncode == 17, crashed.stdout + crashed.stderr

    after = _restart_and_read(world)
    committed = point in ("after_commit", "after_key_replace")
    expected = new if committed else old
    assert after["value"] == SECRET
    assert after["key"] == expected
    assert _key_file(world) == expected
    assert world.keychain() == expected
    assert world.leftovers() == []
    if committed:
        assert vault_rotation.read_key_file(world.paths.previous) == old
    # And once more: the state after the recovery is stable.
    assert _restart_and_read(world)["value"] == SECRET


# --- Two processes -----------------------------------------------------------

HOLDER_CHILD = textwrap.dedent('''
    import sys
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    print("open", flush=True)
    sys.stdin.readline()
    try:
        e.set_credential("openai_api_key", "example-value")
        print("written", flush=True)
    except Exception as exc:
        print("refused: " + str(exc), flush=True)
''')


def test_another_process_with_the_old_key_cannot_write_the_vault_after_a_rotation(world):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    holder = subprocess.Popen([sys.executable, "-c", HOLDER_CHILD], env=world.child_env(),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        engine.rotate_credential_key(_new_key(), actor=Actor(CLI))
        out, err = holder.communicate("go\n", timeout=120)
    finally:
        if holder.poll() is None:
            holder.kill()
    assert out.strip() == "refused: " + KEY_CHANGED_ELSEWHERE_TEXT, err
    _close(engine)
    assert _restart_and_read(world)["value"] == SECRET


def test_an_older_engine_object_in_this_process_cannot_write_the_vault_after_a_rotation(world):
    first = _open()
    first.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    second = _open()
    first.rotate_credential_key(_new_key(), actor=Actor(CLI))
    with pytest.raises(CredentialVaultError, match="changed by another program"):
        second.set_credential("openai_api_key", "example-value")
    with pytest.raises(CredentialVaultError):
        second.rotate_credential_key(_new_key(), actor=Actor(CLI))
    assert first.credentials.get("telegram_bot_token") == SECRET
    assert world.leftovers() == []


ROTATE_CHILD = textwrap.dedent('''
    import os, sys, time, json
    from kompany.core.approval_identity import Actor
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    go = sys.argv[2]
    open(go + "." + str(os.getpid()), "w").close()
    while not os.path.exists(go):
        time.sleep(0.01)
    try:
        e.rotate_credential_key(sys.argv[1], actor=Actor("cli"))
        print(json.dumps({"ok": True}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}))
''')


def test_two_processes_rotating_at_once_leave_one_working_key(world, tmp_path):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    _close(engine)
    go = tmp_path / "go"
    keys = [_new_key(), _new_key()]
    children = [subprocess.Popen([sys.executable, "-c", ROTATE_CHILD, key, str(go)], env=world.child_env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for key in keys]
    deadline = time.time() + 120
    while len(list(tmp_path.glob("go.*"))) < 2 and time.time() < deadline:
        time.sleep(0.05)
    go.touch()
    results = []
    for child in children:
        out, err = child.communicate(timeout=120)
        assert child.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1]))
    assert sorted(r["ok"] for r in results) == [False, True], results
    winner = keys[[r["ok"] for r in results].index(True)]
    loser = [r for r in results if not r["ok"]][0]
    assert "changed by another program" in loser["error"]
    after = _restart_and_read(world)
    assert after["value"] == SECRET and after["key"] == winner
    assert world.leftovers() == []


OPEN_CHILD = textwrap.dedent('''
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    print("opened", flush=True)
''')


def test_an_engine_start_waits_while_a_rotation_holds_the_key_lock(world):
    engine = _open()
    _close(engine)
    with vault_rotation.key_file_lock(world.data_dir):
        child = subprocess.Popen([sys.executable, "-c", OPEN_CHILD], env=world.child_env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(3)
        assert child.poll() is None  # still waiting for the lock
    out, err = child.communicate(timeout=120)
    assert child.returncode == 0, err
    assert out.strip() == "opened"


# --- The start-up recovery on its own ----------------------------------------

def test_a_new_key_file_that_opens_nothing_is_removed_and_the_old_key_stays(world):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    old = engine.settings.vault_key
    _close(engine)
    vault_rotation.write_key_file(world.paths.new, _new_key())
    after = _restart_and_read(world)
    assert after["value"] == SECRET and after["key"] == old
    assert world.leftovers() == []


def test_when_neither_key_opens_the_vault_nothing_is_deleted(world):
    engine = _open()
    engine.set_credential("telegram_bot_token", SECRET, actor=Actor(CLI))
    _close(engine)
    stray_new, stray_old = _new_key(), _new_key()
    vault_rotation.write_key_file(world.paths.new, stray_new)
    vault_rotation.write_key_file(world.paths.old, stray_old)
    _restart_and_read(world)
    assert vault_rotation.read_key_file(world.paths.new) == stray_new
    assert vault_rotation.read_key_file(world.paths.old) == stray_old


def test_the_fingerprint_never_contains_the_key():
    key = _new_key()
    fingerprint = vault_rotation.key_fingerprint(key)
    assert key not in fingerprint and len(fingerprint) == 64
    assert fingerprint == vault_rotation.key_fingerprint(key)
    assert fingerprint != vault_rotation.key_fingerprint(_new_key())
