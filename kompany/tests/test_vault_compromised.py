"""The rotation after a compromised key (design v10, section 5; table L1 to L9; CISO section 2 point 2, section 3 point 2).

Every run is a child process (as the command line would be), so a cut-off
can kill it. Each cut-off runs twice: the program is killed at that point,
and a disk write fails there. Then Kompany starts in a fresh process; then
``--resume`` finishes; the end is always: every stored credential opens
with the new key, the compromised key is retired (its key deleted), and no
key value is in any output, progress file or audit row.

The parts of B2 (keychain, process age) and B3 (old backups) run as the
stand-ins of ``tests/vault_standins.py`` until they are merged.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

sys.path.insert(0, str(Path(__file__).parent))
import vault_standins  # noqa: E402

SECRET = "example-secret-value"
RESUME = "kompany vault rotate-key --compromised --resume"


@pytest.fixture
def data(monkeypatch, tmp_path):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("STANDIN_KEYCHAIN", str(tmp_path / "keychain.json"))
    monkeypatch.setenv("STANDIN_OLD_PROCESSES", "[]")
    folder = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("openai_api_key", "example-secret-value")
        e.credentials.set("smtp_password", "example-second")
        e.backups.create_backup(label="old-a")
        e.backups.create_backup(label="old-b")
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
                              "second": e.credentials.get("smtp_password"), "notes": e._vault_start.notes,
                              "unopened": e._vault_start.unopened}))
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__, "text": str(exc)}))
    ''')
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


RUN = vault_standins.PRELUDE + textwrap.dedent('''
    import json, os, sys, time
    point, mode, resume = sys.argv[1], sys.argv[2], sys.argv[3] == "resume"
    answers = json.loads(os.environ.get("ANSWERS", "{}"))
    from kompany.core import vault_compromised, vault_rotate
    from kompany.state import vault_keyring as kr

    def stop():
        if mode == "kill":
            os._exit(17)
        raise OSError("disk write failed (test)")

    vault_compromised.boot_time = lambda: time.time() + 60 if os.environ.get("REBOOTED") else 0.0

    real_atomic = kr.write_private_atomic
    def atomic(path, data):
        ring_write = path.name == ".vault-keyring.json"
        if (point == "L1" and ring_write and b'"retiring"' in data) or (
                point == "L9" and ring_write and b'"retired"' in data):
            tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT, 0o600)
            os.write(fd, data[: len(data) // 2]); os.close(fd)
            stop()
        real_atomic(path, data)
        if point == "L9-after" and ring_write and b'"retired"' in data:
            stop()
    kr.write_private_atomic = atomic

    real_re = vault_rotate._reencrypt
    def reencrypt(*a):
        if point == "L2":
            stop()
        real_re(*a)
        if point == "L3":
            stop()
    vault_rotate._reencrypt = reencrypt

    real_vacuum = vault_compromised.vacuum
    def vacuum(conn):
        if point == "L4":
            stop()
        return real_vacuum(conn)
    vault_compromised.vacuum = vacuum

    from kompany.state.backup import BackupManager
    real_create = BackupManager.create_backup
    def create(self, label="manual", kind="manual", source=None):
        if point == "L5" and label == vault_compromised.NEW_BACKUP_LABEL:
            (self.backups_dir / f"20000101T000000-{label}.db").write_bytes(b"SQLite format 3\\x00 half")
            stop()
        return real_create(self, label=label, kind=kind, source=source)
    BackupManager.create_backup = create

    from kompany.core import keychain_cleanup
    real_delete = keychain_cleanup.delete_leaked_entry
    def delete(key, data_dir, ask):
        if point == "L8":
            stop()
        return real_delete(key, data_dir, ask)
    keychain_cleanup.delete_leaked_entry = delete

    def ask(text):
        kind = ("backup" if "[r]" in text else "delete" if text.startswith("Deleting") else
                "retire" if "retire the compromised key" in text else "keychain" if "keychain" in text else "other")
        queue = answers.get(kind, [])
        return queue.pop(0) if queue else ""

    from kompany.config.settings import KompanySettings
    source = json.loads(os.environ.get("SOURCE", "{}"))
    try:
        lines = vault_compromised.run_compromised(KompanySettings.load(None).data_dir, resume=resume,
                                                  source=source, also=[], ask=ask)
        print(json.dumps({"lines": lines}))
    except Exception as exc:
        print(json.dumps({"stopped": type(exc).__name__, "text": str(exc)}))
''')


def answers(backup=(), delete=(), keychain=(), retire=()) -> dict:
    """What the person types, by the kind of question (backups in the order they are asked)."""
    return {"backup": list(backup), "delete": list(delete), "keychain": list(keychain), "retire": list(retire)}


ALL = answers(backup=["r", "r"], keychain=[vault_standins.KEYCHAIN_SENTENCE])


def _run(*, resume=False, point="none", mode="kill", answers=None, env=None, stdin=None):
    environ = dict(os.environ, ANSWERS=json.dumps(answers or {}), **(env or {}))
    out = subprocess.run([sys.executable, "-c", RUN, point, mode, "resume" if resume else "first"],
                         capture_output=True, text=True, timeout=300, env=environ, input=stdin)
    if out.returncode == 17:
        return {"killed": True, "out": out.stdout + out.stderr}
    assert out.returncode == 0, out.stdout + out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    result["out"] = out.stdout + out.stderr
    return result


def _backups(data: Path, label: str) -> list[Path]:
    return sorted((data / "backups").glob(f"*-{label}.db"))


def _fp_of(path: Path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def _retire_answers(data: Path, rebooted: bool = False) -> dict:
    from kompany.core import vault_compromised

    progress = json.loads((data / ".vault-rotation.json").read_text()) if (data / ".vault-rotation.json").exists() \
        else {"steps": {}}
    when = progress["steps"].get("key_file_replaced_at") or os.stat(data / ".vault-master.key").st_mtime
    return answers(retire=[vault_compromised.retire_sentence(when, rebooted)])


def _no_key_anywhere(data: Path, keys: list[str], outputs: list[str]) -> None:
    allowed = {kr.KEYRING_FILENAME, kr.KEY_FILENAME}
    for path in data.rglob("*"):
        if not path.is_file() or path.name in allowed or ".replaced-" in path.name or path.suffix == ".db" \
                or path.name.startswith("kompany.db"):
            continue
        text = path.read_bytes()
        for key in keys:
            assert key.encode() not in text, path
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        audit = json.dumps(conn.execute("SELECT event_type, action, detail FROM audit_log").fetchall())
    finally:
        conn.close()
    for key in keys:
        assert key not in audit
        for out in outputs:
            assert key not in out


# --- the whole flow ---------------------------------------------------------------------------

def test_compromised_flow_leaves_no_leaked_key_and_lists_everything(data, tmp_path):
    k0 = kr.read_key_file(data)
    (tmp_path / "keychain.json").write_text(json.dumps({"key": k0}))
    old_a, old_b = _backups(data, "old-a")[0], _backups(data, "old-b")[0]
    first = _run(answers=answers(backup=["r", "d"], delete=[f"delete {old_b.name}"],
                                 keychain=[vault_standins.KEYCHAIN_SENTENCE]))
    assert "lines" in first, first
    text = "\n".join(first["lines"])
    ring = kr.load_keyring(data)
    k1 = kr.current(ring)["key"]
    assert k1 != k0 and kr.find(ring, key_fingerprint(k0))["status"] == "retiring"
    assert kr.read_key_file(data) == k1
    # The new backup opens with the new key; the old ones are re-encrypted or gone.
    new = _backups(data, "after-compromised-rotation")
    assert len(new) == 1 and _fp_of(new[0]) == key_fingerprint(k1)
    assert _fp_of(old_a) == key_fingerprint(k1) and not old_b.exists()
    assert json.loads(old_a.with_suffix(".json").read_text())["sha256"] == vault_standins._sha(old_a)
    # The list for the owner: names only, providers, remote backups; the keychain was cleaned.
    assert "openai_api_key" in text and "smtp_password" in text and SECRET not in text
    assert "revoked and issued again" in text and "remote backups" in text
    assert json.loads((tmp_path / "keychain.json").read_text()) == {}
    assert RESUME in text  # retiring is a step of its own
    started = _start()
    assert started["value"] == SECRET and any("has not finished" in n for n in started["notes"])
    # Step 6, in a --resume run, with the typed sentence.
    second = _run(resume=True, answers=_retire_answers(data))
    assert "lines" in second and "is retired" in "\n".join(second["lines"]), second
    ring = kr.load_keyring(data)
    entry = kr.find(ring, key_fingerprint(k0))
    assert entry["status"] == "retired" and "key" not in entry and entry.get("retired_at")
    assert not (data / ".vault-rotation.json").exists()
    after = _start()
    assert after["value"] == SECRET and after["second"] == "example-second"
    assert not any("has not finished" in n for n in after["notes"])
    _no_key_anywhere(data, [k0, k1], [first["out"], second["out"]])
    # The retired key is never chosen again, from no source.
    kr.write_key_file(data, k0)
    again = _start()
    assert again["key"] == k1 and kr.read_key_file(data) == k1


def test_resume_needs_no_key(data):
    k0 = kr.read_key_file(data)
    cut = _run(point="L2")
    assert cut.get("killed")
    resumed = _run(resume=True, answers=answers(backup=["l", "l"]), stdin="")
    assert "lines" in resumed, resumed
    assert kr.db_fingerprint(sqlite3.connect(str(data / "kompany.db"))) == kr.current(kr.load_keyring(data))["fingerprint"]
    assert kr.read_key_file(data) != k0


def test_a_cut_off_compromised_flow_refuses_the_start_and_names_the_command(data):
    k0 = kr.read_key_file(data)
    assert _run(point="L2").get("killed")
    refused = _start()
    assert refused.get("error") == "VaultStartRefused" and RESUME in refused["text"]
    assert "Stop the engine first" in refused["text"] and k0 not in refused["text"]
    k1 = kr.current(kr.load_keyring(data))["key"]
    assert k1 not in refused["text"]
    # The command, run again, finishes; then retiring makes the key retired.
    assert "lines" in _run(resume=True, answers=ALL)
    assert _start()["value"] == SECRET
    assert "lines" in _run(resume=True, answers=_retire_answers(data))
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_the_first_run_never_retires_the_key(data):
    k0 = kr.read_key_file(data)
    first = _run(answers=ALL, env={"REBOOTED": "1"})
    assert "lines" in first
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"


def test_a_routine_rotation_is_refused_while_a_key_is_retiring(data):
    assert "lines" in _run(answers=answers(backup=["l", "l"]))
    out = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", "vault",
                          "rotate-key"], capture_output=True, text=True, timeout=300)
    assert out.returncode == 1 and "--compromised --resume" in out.stdout


def test_a_second_compromised_run_while_one_is_unfinished_is_refused(data):
    assert "lines" in _run(answers=answers(backup=["l", "l"]))
    again = _run()
    assert again.get("stopped") == "CompromisedRefused" and RESUME in again["text"]


# --- step 6: what stops the retirement ------------------------------------------------------

def _ready_to_retire(data: Path) -> str:
    k0 = kr.read_key_file(data)
    assert "lines" in _run(answers=ALL)
    return k0


@pytest.mark.parametrize("case", ["backup-left", "keychain-holds", "keychain-unknown", "older-program",
                                  "unknown-start-time", "not-confirmed", "env-key", "mixed-row-lost"])
def test_retiring_is_refused(data, tmp_path, case):
    k0 = kr.read_key_file(data)
    env: dict[str, str] = {}
    first = answers(backup=["l", "r"]) if case == "backup-left" else ALL
    assert "lines" in _run(answers=first)
    typed = _retire_answers(data)
    if case == "keychain-holds":
        (tmp_path / "keychain.json").write_text(json.dumps({"key": k0}))
    elif case == "keychain-unknown":
        env["STANDIN_KEYCHAIN_MODE"] = "unknown"
    elif case == "older-program":
        env["STANDIN_OLD_PROCESSES"] = json.dumps([[4242, "kompany daemon"]])
    elif case == "unknown-start-time":
        env["STANDIN_OLD_PROCESSES"] = "unknown"
    elif case == "not-confirmed":
        typed = answers(retire=[typed["retire"][0][:-1]])
    elif case == "env-key":
        env["KOMPANY_VAULT_KEY"] = k0
    elif case == "mixed-row-lost":
        conn = sqlite3.connect(str(data / "kompany.db"))
        conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                     (Fernet(Fernet.generate_key()).encrypt(b"x").decode(),))
        conn.commit()
        conn.close()
    result = _run(resume=True, answers=typed, env=env)
    assert "lines" in result, result
    text = "\n".join(result["lines"])
    assert "is not retired yet" in text or "not typed exactly" in text, text
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"
    assert (data / ".vault-rotation.json").exists()
    if case == "older-program":
        assert "kompany daemon (4242)" in text
    assert k0 not in result["out"]


def test_retiring_after_a_restart_of_the_computer(data):
    k0 = _ready_to_retire(data)
    # The computer was restarted: no process check; the sentence still asks about KOMPANY_VAULT_KEY.
    result = _run(resume=True, answers=_retire_answers(data, rebooted=True),
                  env={"REBOOTED": "1", "STANDIN_OLD_PROCESSES": "unknown"})
    assert "is retired" in "\n".join(result["lines"]), result
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_a_mixed_row_under_the_retiring_key_is_changed_before_the_retirement(data):
    k0 = _ready_to_retire(data)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(k0.encode()).encrypt(b"example-second").decode(),))  # an older program wrote it
    conn.commit()
    conn.close()
    result = _run(resume=True, answers=_retire_answers(data))
    assert "is retired" in "\n".join(result["lines"]), result
    assert _start()["second"] == "example-second"


def test_a_row_with_the_deleted_key_is_reported_and_can_be_entered_again(data):
    k0 = _ready_to_retire(data)
    assert "lines" in _run(resume=True, answers=_retire_answers(data))
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(k0.encode()).encrypt(b"x").decode(),))  # written later with the retired key
    conn.commit()
    conn.close()
    started = _start()
    assert "error" not in started, started
    assert started["unopened"] == ["smtp_password"] and started["value"] == SECRET
    assert any("credential-set" in n for n in started["notes"])
    out = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()",
                          "credential-set", "smtp_password"], input="example-new\n",
                         capture_output=True, text=True, timeout=120)
    assert _start()["second"] == "example-new", out.stdout + out.stderr


# --- table L1 to L9 ----------------------------------------------------------------------------

#: What the next start shows: "starts" (with a note), "refuses" (table C), "not-begun" (L1).
NEXT_START = {"L1": "not-begun", "L2": "refuses", "L3": "starts", "L4": "starts", "L5": "starts",
              "L6a": "starts", "L6b": "starts", "L7a": "starts", "L7b": "starts", "L8": "starts",
              "L9": "starts", "L9-after": "starts"}


@pytest.mark.parametrize("mode", ["kill", "disk"])
@pytest.mark.parametrize("point", sorted(NEXT_START))
def test_cut_off(data, tmp_path, point, mode):
    k0 = kr.read_key_file(data)
    outputs = []
    env = {}
    if point in ("L6a", "L6b", "L7a", "L7b"):
        env = {"STANDIN_CUT": point, "STANDIN_CUT_MODE": mode}
    if point == "L8":
        (tmp_path / "keychain.json").write_text(json.dumps({"key": k0}))
    if point.startswith("L9"):
        assert "lines" in _run(answers=ALL)
        cut = _run(resume=True, point=point, mode=mode, answers=_retire_answers(data))
    else:
        cut = _run(point="none" if env else point, mode=mode, answers=ALL, env=env)
    outputs.append(cut["out"])
    if mode == "kill":
        assert cut.get("killed"), cut
    else:
        assert cut.get("stopped"), cut
    after = _start()
    if "error" in after:
        outputs.append(after["text"])
    expected = NEXT_START[point]
    if expected == "refuses":
        assert after.get("error") == "VaultStartRefused" and RESUME in after["text"], after
    else:
        assert "error" not in after, after
        assert after["value"] == SECRET
    if expected == "not-begun":
        assert after["key"] == k0 and any("did not begin" in n for n in after["notes"]), after
        assert not (data / ".vault-rotation.json").exists()
        fresh = _run(answers=ALL)
        assert "lines" in fresh, fresh
        outputs.append(fresh["out"])
    elif point.startswith("L9"):
        assert after["key"] != k0
    else:
        assert after["key"] != k0 and any("has not finished" in n for n in after["notes"]), after
    # The original backups are never lost: each one is old (under K0) or new (under K1).
    for label in ("old-a", "old-b"):
        for path in _backups(data, label):
            assert _fp_of(path) in (key_fingerprint(k0), kr.current(kr.load_keyring(data))["fingerprint"])
    # Finish: --resume (again where it stopped), then retire.
    for _ in range(3):
        ring = kr.load_keyring(data)
        entry = kr.find(ring, key_fingerprint(k0))
        if entry["status"] == "retired":
            break
        done = _run(resume=True, answers={**ALL, **_retire_answers(data)})
        outputs.append(done["out"])
    ring = kr.load_keyring(data)
    assert kr.find(ring, key_fingerprint(k0))["status"] == "retired", outputs[-1]
    final = _start()
    assert final["value"] == SECRET and final["second"] == "example-second" and not final["unopened"]
    assert not (data / ".vault-rotation.json").exists() or point == "L1"
    _no_key_anywhere(data, [k0, kr.current(ring)["key"]], outputs)


def test_cut_off_l7c_a_backup_changed_by_someone_else_stops_and_changes_nothing(data):
    k0 = kr.read_key_file(data)
    cut = _run(answers=ALL, env={"STANDIN_CUT": "L6b"})
    assert cut.get("killed")
    progress = json.loads((data / ".vault-rotation.json").read_text())
    noted = [p for p, r in progress["backups"].items() if r.get("state") == "noting"]
    assert len(noted) == 1
    changed = Path(noted[0])
    changed.write_bytes(changed.read_bytes() + b"changed")
    before = changed.read_bytes()
    stopped = _run(resume=True, answers=ALL)
    assert stopped.get("stopped") == "CompromisedStopped" and changed.name in stopped["text"], stopped
    assert changed.read_bytes() == before
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"
    changed.unlink()  # a backup that is gone is the same case
    gone = _run(resume=True, answers=ALL)
    assert gone.get("stopped") == "CompromisedStopped"


# --- the command line ---------------------------------------------------------------------------

def test_the_command_line_has_compromised_and_resume_and_shows_no_key(data):
    k0 = kr.read_key_file(data)
    cli = [sys.executable, "-c", vault_standins.PRELUDE + "from kompany.interfaces.cli import app; app()"]
    out = subprocess.run(cli + ["vault", "rotate-key", "--compromised"], capture_output=True, text=True,
                         timeout=300, input="")
    assert out.returncode == 0, out.stdout + out.stderr
    assert RESUME in out.stdout and k0 not in out.stdout
    k1 = kr.current(kr.load_keyring(data))["key"]
    assert k1 not in out.stdout
    again = subprocess.run(cli + ["vault", "rotate-key", "--compromised", "--resume", "--from-stdin"],
                           capture_output=True, text=True, timeout=300, input=Fernet.generate_key().decode())
    assert again.returncode == 1 and "takes no new key" in again.stdout
    plain = subprocess.run(cli + ["vault", "rotate-key", "--resume"], capture_output=True, text=True, timeout=300)
    assert plain.returncode == 1
    # Without a terminal nobody can type the sentence: the key stays retiring.
    resumed = subprocess.run(cli + ["vault", "rotate-key", "--compromised", "--resume"], capture_output=True,
                             text=True, timeout=300, input="")
    assert resumed.returncode == 0 and "stays retiring" in resumed.stdout
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"
