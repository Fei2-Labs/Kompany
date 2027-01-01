"""The start chooses the vault key from the data (design v10, sections 3, 6 and 10).

Table A to I, the first start of 0.1.41 on a 0.1.40 folder, the key ring's
rules and rights, the only case where the key file is rewritten, rows that
still use another key, ``kompany vault repair`` and ``kompany vault status``.
No real keychain: a fake ``keyring`` module where one is needed.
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

from kompany.core.vault_start import VaultStartRefused
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint


@pytest.fixture
def data(monkeypatch, tmp_path):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    return Path(os.environ["KOMPANY_DATA_DIR"])


def _fake_keyring(monkeypatch, folder: Path) -> None:
    """The probe's child loads the fake ``keyring`` of ``folder`` (the real child is isolated and would not)."""
    from kompany.state import keychain_probe

    monkeypatch.setenv("PYTHONPATH", str(folder))
    monkeypatch.setattr(keychain_probe, "probe_command",
                        lambda: [sys.executable, "-P", "-m", "kompany.state.keychain_probe"])
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "on")


def _key() -> str:
    return Fernet.generate_key().decode()


def _open():
    from kompany.core.engine import KompanyEngine

    return KompanyEngine()


def _close(e) -> None:
    e.db.close()


def _db_fp(data: Path):
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def _make_0140_folder(data: Path, key: str | None, rows: dict[str, str] | None = None) -> None:
    """A data folder as 0.1.40 leaves it: no ring, no fingerprint, rows under ``key``."""
    from kompany.state.database import Database

    db = Database(data)
    for name, value in (rows or {}).items():
        db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES (?, ?, 'x')",
                   (name, Fernet(key.encode()).encrypt(value.encode()).decode()))
    db.commit()
    db.close()


# --- I: a new installation and the first start on a 0.1.40 folder ----------------------

def test_a_new_installation_makes_one_key_and_writes_ring_key_file_and_fingerprint(data):
    e = _open()
    ring = kr.load_keyring(data)
    cur = kr.current(ring)
    assert e.settings.vault_key == cur["key"] == kr.read_key_file(data)
    assert _db_fp(data) == cur["fingerprint"] and cur["source"] == "generated"
    assert stat.S_IMODE(kr.keyring_path(data).stat().st_mode) == 0o600  # under umask 022
    _close(e)
    again = _open()
    assert again.settings.vault_key == cur["key"]


@pytest.mark.parametrize("where", ["environment", "key file"])
def test_the_first_start_on_a_0140_folder_takes_the_key_that_opens_every_row(data, monkeypatch, where):
    k0 = _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    if where == "environment":
        monkeypatch.setenv("KOMPANY_VAULT_KEY", k0)
    else:
        kr.write_key_file(data, k0)
    e = _open()
    assert e.settings.vault_key == k0 and e.credentials.get("openai_api_key") == "example-value"
    ring = kr.load_keyring(data)
    assert kr.current(ring)["source"] == where and kr.read_key_file(data) == k0
    assert _db_fp(data) == key_fingerprint(k0)


def test_other_legal_keys_of_env_and_key_file_are_kept_as_previous(data, monkeypatch):
    k0, other = _key(), _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    kr.write_key_file(data, other)  # an older key in the file
    monkeypatch.setenv("KOMPANY_VAULT_KEY", k0)
    e = _open()
    ring = kr.load_keyring(data)
    assert kr.current(ring)["key"] == k0
    assert [x["status"] for x in ring["keys"] if x["key"] == other] == ["previous"]
    assert e.settings.vault_key == k0


def test_rows_and_no_key_that_opens_them_refuse_and_make_no_key(data, monkeypatch):
    _make_0140_folder(data, _key(), {"openai_api_key": "example-value"})
    kr.write_key_file(data, _key())  # a key that does not open the rows
    with pytest.raises(VaultStartRefused, match="does not make a new key"):
        _open()
    assert not kr.keyring_path(data).exists()


def test_a_fingerprint_without_a_ring_is_a_lost_key_not_a_new_installation(data):
    e = _open()
    _close(e)
    kr.keyring_path(data).unlink()
    (data / ".vault-master.key").unlink()
    with pytest.raises(VaultStartRefused, match="kompany vault repair"):
        _open()
    assert not kr.keyring_path(data).exists() and not (data / ".vault-master.key").exists()


def test_an_unreadable_keychain_refuses_a_new_looking_installation(data, monkeypatch, tmp_path):
    fake = tmp_path / "fake-keyring"
    fake.mkdir()
    (fake / "keyring.py").write_text(textwrap.dedent('''
        class _B: pass
        def get_keyring(): return _B()
        def get_password(s, a): raise RuntimeError("locked")
    '''))
    _fake_keyring(monkeypatch, fake)
    with pytest.raises(VaultStartRefused, match="keychain cannot be read"):
        _open()
    assert not kr.keyring_path(data).exists()


def test_a_keychain_only_folder_moves_its_key_once(data, monkeypatch, tmp_path):
    k0 = _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    fake = tmp_path / "fake-keyring"
    fake.mkdir()
    (fake / "keyring.py").write_text(textwrap.dedent(f'''
        class SecretServiceKeyring: pass
        def get_keyring(): return SecretServiceKeyring()
        def get_password(s, a): return {k0!r}
        def set_password(*a): raise AssertionError("never written")
    '''))
    _fake_keyring(monkeypatch, fake)
    e = _open()
    assert e.credentials.get("openai_api_key") == "example-value"
    assert kr.current(kr.load_keyring(data))["source"] == "keychain" and kr.read_key_file(data) == k0


# --- the key ring's rules and rights -------------------------------------------------

def test_a_key_ring_that_is_not_0600_refuses_the_start_and_is_not_changed(data):
    _close(_open())
    os.chmod(kr.keyring_path(data), 0o644)
    with pytest.raises(VaultStartRefused, match="chmod 600"):
        _open()
    assert stat.S_IMODE(kr.keyring_path(data).stat().st_mode) == 0o644


@pytest.mark.parametrize("damage", ["half-written", "two-current", "wrong-fingerprint", "retired-with-key"])
def test_a_broken_key_ring_refuses_and_names_repair(data, damage):
    _close(_open())
    path = kr.keyring_path(data)
    ring = json.loads(path.read_text())
    if damage == "half-written":
        text = path.read_text()[: len(path.read_text()) // 2]
    else:
        if damage == "two-current":
            ring["keys"].append(kr.entry(_key(), "test", "current"))
        elif damage == "wrong-fingerprint":
            ring["keys"][0]["fingerprint"] = key_fingerprint(_key())
        else:
            ring["keys"].append({"fingerprint": key_fingerprint(_key()), "status": "retired", "key": _key(),
                                 "created_at": "x", "source": "x"})
        text = json.dumps(ring)
    path.write_text(text)
    os.chmod(path, 0o600)
    with pytest.raises(VaultStartRefused, match="kompany vault repair"):
        _open()


def test_a_half_written_temporary_ring_never_replaces_a_good_one(data, monkeypatch):
    _close(_open())
    good = kr.keyring_path(data).read_text()
    real_fdopen = os.fdopen

    def failing_write(fd, mode="r", *a, **k):
        fh = real_fdopen(fd, mode, *a, **k)
        if "w" in mode:
            fh.write(b"{\"version\": 1, \"ke")
            fh.close()
            raise OSError("disk full (test)")
        return fh

    ring = kr.load_keyring(data)
    ring["keys"].append(kr.entry(_key(), "test", "previous"))
    monkeypatch.setattr(os, "fdopen", failing_write)
    with pytest.raises(OSError):
        kr.save_keyring(data, ring)
    monkeypatch.undo()
    assert kr.keyring_path(data).read_text() == good


# --- A, B, C, D, E, G, H ---------------------------------------------------------------

def _ring_with(data: Path, ring: dict) -> None:
    kr.save_keyring(data, ring)


def test_b_the_data_uses_a_previous_key_and_it_becomes_current_again(data):
    k0, k1 = _key(), _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    kr.write_key_file(data, k0)
    _close(_open())  # ring with k0
    ring = kr.load_keyring(data)
    kr.current(ring)["status"] = "previous"
    ring["keys"].append(kr.entry(k1, "test", "current"))
    _ring_with(data, ring)
    kr.write_key_file(data, k1)  # as if a rotation stopped before the database changed
    e = _open()
    assert e.settings.vault_key == k0 and e.credentials.get("openai_api_key") == "example-value"
    ring = kr.load_keyring(data)
    assert kr.current(ring)["key"] == k0 and kr.find(ring, key_fingerprint(k1))["status"] == "previous"
    assert kr.read_key_file(data) == k0
    rows = e.db.execute("SELECT 1 FROM audit_log WHERE event_type = 'credential_vault.key_from_data'").fetchall()
    assert rows


@pytest.mark.parametrize("status,needle", [("retiring", "--compromised --resume"), ("retired", "retired")])
def test_c_and_d_a_compromised_or_retired_key_in_the_database_refuses(data, status, needle):
    k0 = _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    kr.write_key_file(data, k0)
    _close(_open())
    ring = kr.load_keyring(data)
    ring["keys"][0]["status"] = status
    if status == "retired":
        ring["keys"][0]["key"] = None
    k1 = _key()
    ring["keys"].append(kr.entry(k1, "test", "current"))
    _ring_with(data, ring)
    with pytest.raises(VaultStartRefused, match=needle.replace("-", r"\-")):
        _open()


def test_e_a_fingerprint_that_is_not_in_the_ring_refuses(data):
    _close(_open())
    conn = sqlite3.connect(str(data / "kompany.db"))
    kr.write_db_fingerprint(conn, _key())
    conn.commit()
    conn.close()
    with pytest.raises(VaultStartRefused, match="not in the key ring"):
        _open()


def test_g_a_matching_fingerprint_whose_rows_none_open_refuses_with_from_stdin(data):
    e = _open()
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('openai_api_key', ?, 'x')",
                 (Fernet(_key().encode()).encrypt(b"x").decode(),))  # changed with 0.1.40, say
    conn.commit()
    conn.close()
    _close(e)
    with pytest.raises(VaultStartRefused, match="repair --from-stdin"):
        _open()


def test_h_a_cut_off_first_set_up_is_finished(data):
    k0 = _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    _ring_with(data, kr.new_ring(k0, "key file"))  # ring written, key file and fingerprint not
    e = _open()
    assert e.settings.vault_key == k0 and kr.read_key_file(data) == k0 and _db_fp(data) == key_fingerprint(k0)


def test_a_key_file_that_differs_is_corrected_and_its_old_key_kept(data):
    _close(_open())
    stranger = _key()
    kr.write_key_file(data, stranger)
    e = _open()
    assert kr.read_key_file(data) == e.settings.vault_key
    assert kr.find(kr.load_keyring(data), key_fingerprint(stranger))["status"] == "previous"


def test_a_key_file_with_garbage_is_kept_aside(data):
    _close(_open())
    (data / ".vault-master.key").write_text("not a key")
    e = _open()
    aside = list(data.glob(".vault-master.key.replaced-*"))
    assert aside and aside[0].read_text() == "not a key" and stat.S_IMODE(aside[0].stat().st_mode) == 0o600
    assert kr.read_key_file(data) == e.settings.vault_key


def test_an_environment_key_that_differs_is_not_used(data, monkeypatch):
    first = _open()
    key = first.settings.vault_key
    _close(first)
    monkeypatch.setenv("KOMPANY_VAULT_KEY", _key())
    e = _open()
    assert e.settings.vault_key == key and e._vault_start.env_differs


def test_an_empty_vault_with_several_keys_never_picks_a_retired_one(data):
    k0, k1 = _key(), _key()
    from kompany.state.database import Database

    Database(data).close()
    ring = kr.new_ring(k1, "test")
    ring["keys"].append({"fingerprint": key_fingerprint(k0), "status": "retired", "key": None,
                         "created_at": "x", "source": "x"})
    _ring_with(data, ring)
    kr.write_key_file(data, k0)  # the retired key in the file
    e = _open()
    assert e.settings.vault_key == k1


# --- rows that still use another key of the ring ----------------------------------------

def test_rows_under_an_older_ring_key_are_reencrypted_at_start(data):
    e = _open()
    k_old = _key()
    ring = kr.load_keyring(data)
    ring["keys"].append(kr.entry(k_old, "test", "previous"))
    _ring_with(data, ring)
    e.credentials.set("openai_api_key", "example-current")  # one row under the current key: mixed, not G
    e.db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('smtp_password', ?, 'x')",
                 (Fernet(k_old.encode()).encrypt(b"example-old").decode(),))
    e.db.commit()
    _close(e)
    e._data_folder().release()  # this test process stands for a stopped program
    again = _open()
    assert again.credentials.get("smtp_password") == "example-old"
    assert not again._vault_start.waiting and not again._vault_start.unopened


def test_rows_no_key_opens_are_reported_by_name_and_do_not_block_the_start(data):
    e = _open()
    e.db.execute("INSERT INTO credential_vault (name, ciphertext, updated_at) VALUES ('smtp_password', ?, 'x')",
                 (Fernet(_key().encode()).encrypt(b"x").decode(),))
    e.credentials.set("openai_api_key", "example-good")
    _close(e)
    again = _open()
    assert again._vault_start.unopened == ["smtp_password"]


# --- repair and status ------------------------------------------------------------------

def _cli(*args, stdin=None):
    return subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", *args],
                          capture_output=True, text=True, timeout=300, input=stdin)


def test_repair_connects_a_lost_ring_from_the_key_file(data):
    e = _open()
    e.credentials.set("openai_api_key", "example-value")
    key = e.settings.vault_key
    _close(e)
    e._data_folder().release()
    kr.keyring_path(data).unlink()
    out = _cli("vault", "repair")
    assert out.returncode == 0, out.stdout + out.stderr
    assert kr.current(kr.load_keyring(data))["key"] == key
    again = _open()
    assert again.credentials.get("openai_api_key") == "example-value"


def test_repair_from_stdin_takes_a_key_that_opens_every_row(data):
    e = _open()
    e.credentials.set("openai_api_key", "example-value")
    key = e.settings.vault_key
    _close(e)
    e._data_folder().release()
    kr.keyring_path(data).unlink()
    (data / ".vault-master.key").unlink()
    out = _cli("vault", "repair", "--from-stdin", stdin=key + "\n")
    assert out.returncode == 0, out.stdout + out.stderr
    assert kr.read_key_file(data) == key
    assert key not in out.stdout + out.stderr


def test_repair_without_a_fitting_key_changes_nothing(data):
    e = _open()
    e.credentials.set("openai_api_key", "example-value")
    _close(e)
    e._data_folder().release()
    kr.keyring_path(data).unlink()
    (data / ".vault-master.key").unlink()
    out = _cli("vault", "repair", "--from-stdin", stdin=_key() + "\n")
    assert out.returncode == 1 and "Nothing was changed" in out.stdout
    assert not kr.keyring_path(data).exists()


def test_status_shows_ids_never_keys(data):
    e = _open()
    key = e.settings.vault_key
    _close(e)
    e._data_folder().release()
    out = _cli("vault", "status", "--json")
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    assert result["database_key"] == kr.key_id(key_fingerprint(key))
    assert key not in out.stdout


def test_the_old_rotate_command_changes_nothing_and_does_not_repeat_the_key(data):
    e = _open()
    _close(e)
    e._data_folder().release()
    secret = _key()
    out = _cli("credential-rotate-key", "--new-vault-key", secret)
    assert out.returncode == 1 and "kompany vault rotate-key" in out.stdout
    assert secret not in out.stdout + out.stderr


def test_two_programs_starting_a_new_folder_at_once_end_with_one_key(data, tmp_path):
    script = textwrap.dedent('''
        import json, os, sys, time
        while not os.path.exists(sys.argv[1]): time.sleep(0.005)
        from kompany.core.engine import KompanyEngine
        try:
            e = KompanyEngine(); print(json.dumps({"key": e.settings.vault_key}))
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__}))
    ''')
    go = tmp_path / "go"
    kids = [subprocess.Popen([sys.executable, "-c", script, str(go)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True) for _ in range(2)]
    go.touch()
    answers = [json.loads(k.communicate(timeout=120)[0].strip().splitlines()[-1]) for k in kids]
    keys = {a["key"] for a in answers if "key" in a}
    assert len(keys) == 1, answers
    assert kr.current(kr.load_keyring(data))["key"] in keys


# --- corrections after the review of steps 1 and 2 (F1, F2, F2b, F4, I1S-2) --------------

def _plant(data: Path, text: str) -> None:
    """Put ``text`` into the key file the way another program would (not through Kompany)."""
    data.mkdir(parents=True, exist_ok=True)
    path = data / ".vault-master.key"
    path.write_text(text)
    os.chmod(path, 0o600)


FAKE_NONE = textwrap.dedent('''
    class SecretServiceKeyring: pass
    def get_keyring(): return SecretServiceKeyring()
    def get_password(s, a): return None
    def set_password(*a): raise AssertionError("never written")
''')


@pytest.mark.parametrize("keychain", ["off", "on"])
@pytest.mark.parametrize("content", ["", "  \n\t "])
def test_f1_an_empty_key_file_means_a_lost_key_and_never_recurses(data, monkeypatch, tmp_path, content, keychain):
    if keychain == "on":
        fake = tmp_path / "fake-keyring"
        fake.mkdir()
        (fake / "keyring.py").write_text(FAKE_NONE)
        _fake_keyring(monkeypatch, fake)
    _plant(data, content)
    with pytest.raises(VaultStartRefused) as refused:
        _open()
    text = str(refused.value)
    assert "key file: empty" in text and "keychain:" in text and "does not make a new key" in text
    assert not kr.keyring_path(data).exists() and (data / ".vault-master.key").read_text() == content


def test_f1_choose_key_entered_a_second_time_again_refuses(data):
    from kompany.core.vault_start import choose_key
    from kompany.state.database import Database

    db = Database(data)
    try:
        with pytest.raises(VaultStartRefused, match="changed twice"):
            choose_key(data, db, None, 2)
    finally:
        db.close()


def test_f2_write_key_file_never_overwrites_a_usable_key_that_is_in_no_ring(data):
    _close(_open())
    stranger = _key()
    _plant(data, stranger)
    with pytest.raises(kr.KeyringError, match="not in the key ring"):
        kr.write_key_file(data, kr.current(kr.load_keyring(data))["key"])
    assert kr.read_key_file(data) == stranger
    # The shared function puts it into the ring first, then writes.
    assert kr.set_key_file(data, kr.current(kr.load_keyring(data))["key"]) is True
    assert kr.find(kr.load_keyring(data), key_fingerprint(stranger))["status"] == "previous"


def _assert_kept(data: Path, stranger: str) -> None:
    entry = kr.find(kr.load_keyring(data), key_fingerprint(stranger))
    assert entry is not None and entry["status"] == "previous" and entry["key"] == stranger


def test_f2_case_a_keeps_a_usable_key_from_the_key_file(data):
    _close(_open())
    stranger = _key()
    _plant(data, stranger)
    e = _open()
    assert e._vault_start.case == "A" and kr.read_key_file(data) == e.settings.vault_key
    _assert_kept(data, stranger)


def test_f2b_case_b_keeps_a_usable_key_from_the_key_file(data):
    k0, k1, stranger = _key(), _key(), _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    _plant(data, k0)
    _close(_open())
    ring = kr.load_keyring(data)
    kr.current(ring)["status"] = "previous"
    ring["keys"].append(kr.entry(k1, "test", "current"))
    _ring_with(data, ring)
    _plant(data, stranger)  # a usable key in no ring
    e = _open()
    assert e._vault_start.case == "B" and e.settings.vault_key == k0 and kr.read_key_file(data) == k0
    _assert_kept(data, stranger)


def test_f2_case_h_keeps_a_usable_key_from_the_key_file(data):
    e = _open()  # a new installation: key k1, empty vault
    k1 = e.settings.vault_key
    _close(e)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("DELETE FROM company_config WHERE key = ?", (kr.FINGERPRINT_KEY,))
    conn.commit()
    conn.close()
    stranger = _key()
    _plant(data, stranger)
    again = _open()
    assert again._vault_start.case == "H" and kr.read_key_file(data) == k1
    _assert_kept(data, stranger)
    assert not list(data.glob(".vault-master.key.replaced-*"))


def test_f2_case_i_keeps_every_usable_key_of_the_key_file(data, monkeypatch):
    k0, stranger = _key(), _key()
    _make_0140_folder(data, k0, {"openai_api_key": "example-value"})
    _plant(data, stranger)  # the file holds another usable key; the environment holds the one that opens
    monkeypatch.setenv("KOMPANY_VAULT_KEY", k0)
    e = _open()
    assert e._vault_start.case == "I" and kr.read_key_file(data) == k0
    _assert_kept(data, stranger)


def test_f4_a_cut_off_rotation_with_a_wide_ring_refuses_in_words(data):
    _close(_open())
    (data / ".vault-rotation.json").write_text(json.dumps({"flow": "rotate", "from": "x", "to": "y"}))
    os.chmod(kr.keyring_path(data), 0o644)
    with pytest.raises(VaultStartRefused, match="chmod 600"):
        _open()


def test_f4_a_ring_with_a_wrong_saved_files_entry_refuses_in_words(data):
    _close(_open())
    ring = json.loads(kr.keyring_path(data).read_text())
    ring["saved_files"] = ["x"]
    kr.keyring_path(data).write_text(json.dumps(ring))
    with pytest.raises(VaultStartRefused, match="kompany vault repair"):
        _open()


def test_f4_doctor_still_reports_without_an_engine(data):
    e = _open()
    _close(e)
    e._data_folder().release()  # this test process stands for a stopped program
    (data / ".vault-rotation.json").write_text(json.dumps({"flow": "rotate", "from": "x", "to": "y"}))
    os.chmod(kr.keyring_path(data), 0o644)
    out = _cli("doctor")
    assert "Traceback" not in out.stdout + out.stderr, out.stdout + out.stderr
    assert "chmod 600" in out.stdout + out.stderr


def test_i1s2_only_a_missing_table_counts_as_nothing_there():
    class Broken:
        def __init__(self, exc):
            self.exc = exc

        def execute(self, *a):
            raise self.exc

    assert kr.db_fingerprint(Broken(sqlite3.OperationalError("no such table: company_config"))) is None
    assert kr.vault_rows(Broken(sqlite3.OperationalError("no such table: credential_vault"))) == 0
    for exc in (sqlite3.DatabaseError("database disk image is malformed"), sqlite3.OperationalError("disk I/O error")):
        with pytest.raises(sqlite3.DatabaseError):
            kr.db_fingerprint(Broken(exc))
        with pytest.raises(sqlite3.DatabaseError):
            kr.vault_rows(Broken(exc))
        from kompany.core.vault_start import _rows

        with pytest.raises(sqlite3.DatabaseError):
            _rows(Broken(exc))


def test_an_unknown_keychain_answer_counts_as_not_known(monkeypatch):
    from kompany.state import keychain_probe

    class Out:
        stdout = json.dumps({"answer": "maybe"})

    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "on")
    monkeypatch.setattr(keychain_probe.subprocess, "run", lambda *a, **k: Out())
    assert keychain_probe.read_keychain()["answer"] == "unknown"
    assert "-I" in keychain_probe.probe_command()


def test_a_vault_status_with_an_unreadable_progress_file_reports_it_and_repair_moves_it_aside(data):
    e = _open()
    _close(e)
    e._data_folder().release()
    bad = data / ".vault-rotation.json"
    bad.write_bytes(b"\xff\xfe{")
    before = bad.read_bytes()
    out = _cli("vault", "status", "--json")
    assert out.returncode == 0 and "Traceback" not in out.stdout + out.stderr, out.stdout + out.stderr
    result = json.loads(out.stdout)
    assert result["unfinished"] == "unreadable"
    assert any("progress file unreadable" in p for p in result["problems"]), result["problems"]
    text = _cli("vault", "status")
    assert text.returncode == 0 and "progress file unreadable" in text.stdout.lower().replace("\n", " ")
    repaired = _cli("vault", "repair")
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert not bad.exists()
    aside = list(data.glob(".vault-rotation.json.unreadable-*"))
    assert aside and aside[0].read_bytes() == before
    again = _open()
    assert again.settings.vault_key == kr.read_key_file(data)
    _close(again)
