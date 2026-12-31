"""The rotation after a compromised key (design v10, section 5; table L1 to L9; CISO section 2 point 2, section 3 point 2).

Every run is a child process (as the command line would be), so a cut-off
can kill it. Each cut-off runs twice: the program is killed at that point,
and a disk write fails there. Then Kompany starts in a fresh process; then
``--resume`` finishes; the end is always: every stored credential opens
with the new key, the compromised key is retired (its key deleted), and no
key value is in any output, progress file or audit row.

The keychain is a JSON file behind ``keychain_cleanup._read`` and ``_delete``;
no test reaches a real one. Old backups, folder checks and the retirement
run through the real code.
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
from kompany.state.backup_rekey import sha256_of
from kompany.state.vault_check import key_fingerprint

from kompany.core.keychain_cleanup import UNREGISTERED_SENTENCE
from kompany.core.vault_compromised import ENVIRONMENT_SENTENCE, RESTARTED_SENTENCE

SECRET = "example-secret-value"
RESUME = "kompany vault rotate-key --compromised --resume"


@pytest.fixture
def data(monkeypatch, tmp_path):
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("FAKE_KEYCHAIN", str(tmp_path / "keychain.json"))
    monkeypatch.setenv("OLD_PROCESSES", "[]")
    monkeypatch.setenv("COLUMNS", "2000")  # one message, one line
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
        def get(e, name):
            try:
                return e.credentials.get(name)
            except Exception:
                return None
        try:
            e = KompanyEngine()
            print(json.dumps({"key": e.settings.vault_key, "value": get(e, "openai_api_key"),
                              "second": get(e, "smtp_password"), "notes": e._vault_start.notes,
                              "unopened": e._vault_start.unopened}))
        except Exception as exc:
            print(json.dumps({"error": type(exc).__name__, "text": str(exc)}))
    ''')
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


FAKES = textwrap.dedent('''
    import json, os, sys, time
    from pathlib import Path
    from kompany.core import keychain_cleanup, process_age
    store = Path(os.environ["FAKE_KEYCHAIN"])
    def read():
        if os.environ.get("FAKE_KEYCHAIN_MODE") == "unknown":
            return {"answer": "unknown", "why": "locked (test)"}
        key = json.loads(store.read_text()).get("key") if store.exists() else None
        return {"answer": "found", "key": key} if key else {"answer": "none", "why": "no entry"}
    def delete(key):
        if os.environ.get("FAKE_KEYCHAIN_MODE") == "no-delete":
            return {"answer": "unknown", "why": "test"}
        store.write_text("{}")
        return {"answer": "deleted"}
    keychain_cleanup._read, keychain_cleanup._delete = read, delete
    old = os.environ.get("OLD_PROCESSES", "[]")
    if old != "real":
        process_age.kompany_processes_started_before = lambda when: (
            None if old == "unknown" else [tuple(x) for x in json.loads(old)])
    process_age.boot_time = lambda: time.time() + 60 if os.environ.get("REBOOTED") else 0.0
''')

RUN = FAKES + textwrap.dedent('''
    point, mode, resume = sys.argv[1], sys.argv[2], sys.argv[3] == "resume"
    answers = json.loads(os.environ.get("ANSWERS", "{}"))
    from kompany.core import vault_compromised, vault_rotate
    from kompany.state import backup_rekey, vault_keyring as kr

    def stop():
        if mode == "kill":
            os._exit(17)
        raise OSError("disk write failed (test)")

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

    def around(module, name, before=None, after=None):
        real = getattr(module, name)
        def hooked(*a, **k):
            if point == before:
                stop()
            out = real(*a, **k)
            if point == after:
                stop()
            return out
        setattr(module, name, hooked)
    around(vault_rotate, "_reencrypt", "L2", "L3")
    around(vault_compromised, "vacuum", "L4")
    around(backup_rekey, "_check_converted", "L6a")   # the work files are there, nothing is noted
    around(backup_rekey, "_replace_synced", "L6b", "L7a")
    around(backup_rekey, "_write_sidecar", None, "L7b")
    around(keychain_cleanup, "delete_leaked_entry", "L8")

    from kompany.state.backup import BackupManager
    real_create = BackupManager.create_backup
    def create(self, label="manual", kind="manual", source=None):
        if point == "L5" and label == vault_compromised.NEW_BACKUP_LABEL:
            (self.backups_dir / f"20000101T000000-{label}.db").write_bytes(b"SQLite format 3\\x00 half")
            stop()
        return real_create(self, label=label, kind=kind, source=source)
    BackupManager.create_backup = create

    asked = []
    def ask(text):
        asked.append(text)
        if "ype exactly: " in text:
            wanted = text.split("ype exactly: ", 1)[1].split("\\n")[0]
            return "" if any(r in wanted for r in answers.get("refuse", [])) or not answers.get("type") else wanted
        if text.startswith("Deleting") or "to keep it" in text:
            return text.split("`")[1] if answers.get("type") else ""
        kind = "log" if "[k]" in text else "backup" if "[r]" in text else "unknown"
        queue = answers.get(kind, [])
        return queue.pop(0) if queue else ""

    from kompany.config.settings import KompanySettings
    try:
        lines = vault_compromised.run_compromised(
            KompanySettings.load(None).data_dir, resume=resume, source=json.loads(os.environ.get("SOURCE", "{}")),
            also=[Path(a) for a in json.loads(os.environ.get("ALSO", "[]"))], ask=ask)
        print(json.dumps({"lines": lines, "asked": asked}))
    except Exception as exc:
        print(json.dumps({"stopped": type(exc).__name__, "text": str(exc), "asked": asked}))
''')

#: The person re-encrypts every backup and types every sentence.
ALL = {"backup": ["r"] * 6, "type": True}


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


def _text(result: dict) -> str:
    assert "lines" in result, result
    return "\n".join(result["lines"])


def _backups(data: Path, label: str) -> list[Path]:
    return sorted((data / "backups").glob(f"*-{label}.db"))


def _fp_of(path: Path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return kr.db_fingerprint(conn)
    finally:
        conn.close()


def _no_key_anywhere(data: Path, keys: list[str], outputs: list[str]) -> None:
    allowed = {kr.KEYRING_FILENAME, kr.KEY_FILENAME}
    for path in data.rglob("*"):
        if not path.is_file() or path.name in allowed or ".replaced-" in path.name \
                or ".interrupted-" in path.name or path.suffix == ".db" \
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
    first = _run(answers={"backup": ["r", "d"], "type": True})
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
    assert json.loads(old_a.with_suffix(".json").read_text())["sha256"] == sha256_of(old_a)
    # The list for the owner: names only, providers, remote backups; the keychain was cleaned.
    assert "openai_api_key" in text and "smtp_password" in text and SECRET not in text
    assert "revoked and issued again" in text and "remote backups" in text
    assert json.loads((tmp_path / "keychain.json").read_text()) == {}
    assert RESUME in text  # retiring is a step of its own
    started = _start()
    assert started["value"] == SECRET and any("has not finished" in n for n in started["notes"])
    # Step 6, in a --resume run, with the typed sentence.
    second = _run(resume=True, answers=ALL)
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
    resumed = _run(resume=True, answers={}, stdin="")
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
    assert "lines" in _run(resume=True, answers=ALL)
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_the_first_run_never_retires_the_key(data):
    k0 = kr.read_key_file(data)
    first = _run(answers=ALL, env={"REBOOTED": "1"})
    assert "lines" in first
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"


def test_a_routine_rotation_is_refused_while_a_key_is_retiring(data):
    assert "lines" in _run(answers={})
    out = subprocess.run([sys.executable, "-c", "from kompany.interfaces.cli import app; app()", "vault",
                          "rotate-key"], capture_output=True, text=True, timeout=300)
    assert out.returncode == 1 and "--compromised --resume" in out.stdout


def test_a_second_compromised_run_while_one_is_unfinished_is_refused(data):
    assert "lines" in _run(answers={})
    again = _run()
    assert again.get("stopped") == "CompromisedRefused" and RESUME in again["text"]


# --- step 6: what stops the retirement ------------------------------------------------------

def _ready_to_retire(data: Path) -> str:
    k0 = kr.read_key_file(data)
    assert "lines" in _run(answers=ALL)
    return k0


#: Step 6, one case per condition: what is missing, and a word of the text that names it.
STOPS = {"backup-left": "uses it", "keychain-holds": "keychain still holds it",
         "keychain-unknown": "keychain could not be read", "older-program": "started before the key file",
         "unknown-start-time": "start times", "restart-not-confirmed": RESTARTED_SENTENCE,
         "settings-not-confirmed": ENVIRONMENT_SENTENCE, "id-not-typed": "not typed exactly",
         "env-key": "KOMPANY_VAULT_KEY of this program", "row-no-key-opens": "smtp_password"}


@pytest.mark.parametrize("case", sorted(STOPS))
def test_retiring_is_refused(data, tmp_path, case):
    k0 = kr.read_key_file(data)
    k0_id = kr.key_id(key_fingerprint(k0))
    _text(_run(answers={"backup": ["l", "r"], "type": True} if case == "backup-left" else ALL))
    env: dict[str, str] = {}
    typed = {"type": True}
    if case == "keychain-holds":
        (tmp_path / "keychain.json").write_text(json.dumps({"key": k0}))
        env["FAKE_KEYCHAIN_MODE"] = "no-delete"
    elif case == "keychain-unknown":
        env["FAKE_KEYCHAIN_MODE"] = "unknown"
    elif case == "older-program":
        env["OLD_PROCESSES"] = json.dumps([[4242, "/usr/bin/kompany serve --token=example-token"]])
    elif case == "unknown-start-time":
        env["OLD_PROCESSES"] = "unknown"
    elif case in ("restart-not-confirmed", "settings-not-confirmed", "id-not-typed"):
        typed["refuse"] = [{"restart-not-confirmed": RESTARTED_SENTENCE,
                            "settings-not-confirmed": ENVIRONMENT_SENTENCE, "id-not-typed": k0_id}[case]]
    elif case == "env-key":
        env["KOMPANY_VAULT_KEY"] = k0
    elif case == "row-no-key-opens":
        _put_row(data, Fernet.generate_key().decode(), "x")
    result = _run(resume=True, answers=typed, env=env)
    text = _text(result)
    assert "is not retired yet" in text and STOPS[case] in text and "finished" not in text, text
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["key"] == k0
    assert (data / ".vault-rotation.json").exists()
    assert k0 not in result["out"] and "example-token" not in result["out"]


def _put_row(data: Path, key: str, value: str) -> None:
    """``smtp_password`` as another program would write it with ``key``."""
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(key.encode()).encrypt(value.encode()).decode(),))
    conn.commit()
    conn.close()


def _audit(data: Path, event: str) -> list[dict]:
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT detail FROM audit_log WHERE event_type = ? ORDER BY id", (event,)).fetchall()]
    finally:
        conn.close()


def test_the_own_process_and_its_parents_are_left_out_by_number_only(data):
    """The command and its parents name kompany here (the path of this tree); another old program still refuses."""
    _ready_to_retire(data)
    chain = subprocess.run([sys.executable, "-c", "import os; from kompany.core.vault_compromised import own_chain; "
                            "print(os.getpid() in own_chain(), os.getppid() in own_chain(), 1 in own_chain())"],
                           capture_output=True, text=True, timeout=60)
    assert chain.stdout.split() == ["True", "True", "False"], chain.stdout + chain.stderr
    own = {"OLD_PROCESSES": json.dumps([[os.getpid(), "uv run kompany vault rotate-key"]])}
    other = {"OLD_PROCESSES": json.dumps([[os.getpid(), "uv run kompany vault"], [999999, "uv run kompany vault"]])}
    refused = _text(_run(resume=True, answers=ALL, env=other))
    assert "process 999999" in refused and f"process {os.getpid()}" not in refused
    assert "is retired" in _text(_run(resume=True, answers=ALL, env=own))


@pytest.mark.parametrize("case", ["damaged", "mixed"])
def test_p7_p11_a_backup_not_known_needs_a_written_confirmation_and_is_audited(data, case):
    k0 = _ready_to_retire(data)
    k1 = kr.read_key_file(data)
    odd = data / "backups" / "odd.db"
    if case == "damaged":
        odd.write_bytes(b"SQLite format 3\x00" + b"\x01" * 5000)
    else:
        conn = sqlite3.connect(str(odd))
        conn.execute("CREATE TABLE company_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute("CREATE TABLE credential_vault (name TEXT PRIMARY KEY, ciphertext TEXT)")
        for name, key in (("a", k0), ("b", k1)):
            conn.execute("INSERT INTO credential_vault VALUES (?, ?)",
                         (name, Fernet(key.encode()).encrypt(b"x").decode()))
        kr.write_db_fingerprint(conn, k1)  # the recorded fingerprint names the new key only
        conn.commit()
        conn.close()
    refused = _text(_run(resume=True, answers={"type": True, "refuse": ["is not needed"]}))
    assert "is not retired yet" in refused and str(odd) in refused
    assert "is retired" in _text(_run(resume=True, answers=ALL))
    assert _audit(data, "credential_vault.key_retired")[-1]["confirmed_not_needed"] == [str(odd)]


@pytest.mark.parametrize("log", ["-wal", "-journal"])
@pytest.mark.parametrize("choice", ["l", "k", "d"])
def test_a_backup_with_a_log_beside_it_is_kept_or_deleted_in_writing(data, log, choice):
    k0 = kr.read_key_file(data)
    old_a = _backups(data, "old-a")[0]
    beside = Path(str(old_a) + log)
    beside.write_bytes(b"old pages")
    before = old_a.read_bytes()
    first = _run(answers={"backup": ["r"], "log": [choice], "type": True})
    text = _text(first)
    question = next(q for q in first["asked"] if "[k]" in q)
    assert "The log also holds data encrypted with the old key" in question and "[r]" not in question
    retired = _text(_run(resume=True, answers={"type": True}))
    if choice == "l":
        assert "Left for now" in text and "is not retired yet" in retired and old_a.read_bytes() == before
    elif choice == "k":
        assert old_a.read_bytes() == before and beside.exists() and "is retired" in retired
        kept = _audit(data, "credential_vault.compromised_backup_kept")
        assert kept and kept[-1]["backup"] == str(old_a)
        assert _audit(data, "credential_vault.key_retired")[-1]["kept"] == [str(old_a)]
    else:
        assert not old_a.exists() and not beside.exists() and "is retired" in retired
    status = kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"]
    assert status == ("retiring" if choice == "l" else "retired")


def test_an_old_backup_without_a_check_file_is_reported_as_without_a_fingerprint(data):
    old_a = _backups(data, "old-a")[0]
    old_a.with_suffix(".json").unlink()
    conn = sqlite3.connect(str(old_a))
    conn.execute("DROP TABLE company_config")  # as made before 0.1.41
    conn.commit()
    conn.close()
    text = _text(_run(answers=ALL))
    line = next(x for x in text.splitlines() if str(old_a) in x)
    assert line.startswith("Re-encrypted") and "no fingerprint" in line


def test_a_live_database_of_another_folder_is_never_offered(data, tmp_path):
    k0 = kr.read_key_file(data)
    other = tmp_path / "parent" / "other"
    out = subprocess.run([sys.executable, "-c", "from kompany.core.engine import KompanyEngine; e = KompanyEngine(); "
                          "e.credentials.set('openai_api_key', 'example-other')"], capture_output=True, text=True,
                         timeout=120, env=dict(os.environ, KOMPANY_DATA_DIR=str(other), KOMPANY_VAULT_KEY=k0))
    assert out.returncode == 0, out.stderr
    before = (other / "kompany.db").read_bytes()
    env = {"ALSO": json.dumps([str(tmp_path / "parent")])}
    first = _run(answers=ALL, env=env)
    assert f"Not touched: {other / 'kompany.db'}" in _text(first)
    assert not any(str(other) in q for q in first["asked"] if "[d]" in q)
    second = _text(_run(resume=True, answers=ALL, env=env))
    assert str(other) in second and "Another data folder" in second and "is retired" in second
    assert (other / "kompany.db").read_bytes() == before
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_the_first_run_is_refused_in_words_while_another_program_has_the_folder(data):
    holder = subprocess.Popen([sys.executable, "-c", "import sys; from kompany.core.engine import KompanyEngine; "
                               "e = KompanyEngine(); print('open', flush=True); sys.stdin.readline()"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        ring = kr.keyring_path(data).read_text()
        result = _run(answers=ALL)
        assert result["stopped"] == "FolderInUse" and "another program uses this data folder" in result["text"]
        assert kr.keyring_path(data).read_text() == ring and not (data / ".vault-rotation.json").exists()
    finally:
        holder.communicate("done\n", timeout=60)


def test_retiring_after_a_restart_of_the_computer(data):
    k0 = _ready_to_retire(data)
    # The computer was restarted: no process check; the sentence still asks about KOMPANY_VAULT_KEY.
    result = _run(resume=True, answers=ALL,
                  env={"REBOOTED": "1", "OLD_PROCESSES": "unknown"})
    assert not any(RESTARTED_SENTENCE in q for q in result["asked"])
    assert "is retired" in "\n".join(result["lines"]), result
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_a_mixed_row_under_the_retiring_key_is_changed_before_the_retirement(data):
    k0 = _ready_to_retire(data)
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(k0.encode()).encrypt(b"example-second").decode(),))  # an older program wrote it
    conn.commit()
    conn.close()
    result = _run(resume=True, answers=ALL)
    assert "is retired" in "\n".join(result["lines"]), result
    assert _start()["second"] == "example-second"


def test_a_row_with_the_deleted_key_is_reported_and_can_be_entered_again(data):
    k0 = _ready_to_retire(data)
    assert "lines" in _run(resume=True, answers=ALL)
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
    if point == "L8":
        (tmp_path / "keychain.json").write_text(json.dumps({"key": k0}))
    if point.startswith("L9"):
        assert "lines" in _run(answers=ALL)
        cut = _run(resume=True, point=point, mode=mode, answers=ALL)
    else:
        cut = _run(point=point, mode=mode, answers=ALL)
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
    elif expected == "refuses":
        pass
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
        done = _run(resume=True, answers=ALL)
        outputs.append(done["out"])
    ring = kr.load_keyring(data)
    assert kr.find(ring, key_fingerprint(k0))["status"] == "retired", outputs[-1]
    final = _start()
    assert final["value"] == SECRET and final["second"] == "example-second" and not final["unopened"]
    assert not (data / ".vault-rotation.json").exists() or point == "L1"
    _no_key_anywhere(data, [k0, kr.current(ring)["key"]], outputs)


def test_cut_off_l7c_a_backup_changed_by_someone_else_stops_and_changes_nothing(data):
    k0 = kr.read_key_file(data)
    cut = _run(answers=ALL, point="L6b")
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
    changed.unlink()  # row L7c: the person deleted it as the text says; the resume settles it and goes on
    gone = _run(resume=True, answers=ALL)
    assert "lines" in gone, gone
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"
    assert any(r.get("backup") == str(changed) for r in _audit(data, "credential_vault.compromised_backup_deleted"))


# --- the command line ---------------------------------------------------------------------------

def test_the_command_line_has_compromised_and_resume_and_shows_no_key(data):
    k0 = kr.read_key_file(data)
    cli = [sys.executable, "-c", FAKES + "from kompany.interfaces.cli import app; app()"]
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


@pytest.mark.parametrize("mode", ["kill", "disk"])
def test_l1_stale_progress_a_new_compromised_run_starts_again(data, mode):
    """L1: the progress file exists but the ring was not written; --compromised must start again, --resume says so."""
    k0 = kr.read_key_file(data)
    cut = _run(point="L1", mode=mode, answers=ALL)
    if mode == "kill":
        assert cut.get("killed"), cut
    else:
        assert cut.get("stopped"), cut
    assert (data / ".vault-rotation.json").exists()
    ring = kr.load_keyring(data)
    assert kr.current(ring)["key"] == k0 and len(ring["keys"]) == 1
    resumed = _run(resume=True, answers=ALL)
    assert resumed.get("stopped") == "CompromisedRefused" and "--compromised" in resumed["text"], resumed
    assert (data / ".vault-rotation.json").exists()
    again = _run(answers=ALL)
    assert "lines" in again, again
    assert kr.current(kr.load_keyring(data))["key"] != k0
    started = _start()
    assert "error" not in started and started["value"] == SECRET and started["second"] == "example-second"


def test_l3_mixed_row_written_after_the_commit_is_changed_on_resume(data):
    """L3 + a row an old program wrote under K0 after the commit: --resume fixes it and does not loop."""
    k0 = kr.read_key_file(data)
    cut = _run(point="L3", mode="kill", answers=ALL)
    assert cut.get("killed"), cut
    conn = sqlite3.connect(str(data / "kompany.db"))
    conn.execute("UPDATE credential_vault SET ciphertext = ? WHERE name = 'smtp_password'",
                 (Fernet(k0.encode()).encrypt(b"example-second").decode(),))
    conn.commit()
    conn.close()
    first = _run(resume=True, answers=ALL)
    assert "lines" in first, first
    second = _run(resume=True, answers=ALL)
    assert "lines" in second, second
    ring = kr.load_keyring(data)
    assert kr.find(ring, key_fingerprint(k0))["status"] == "retired"
    started = _start()
    assert "error" not in started and started["value"] == SECRET and started["second"] == "example-second"
    assert not started["unopened"]


@pytest.mark.parametrize("case", ["new-0600", "exists-refused", "inside-a-data-folder-refused",
                                  "deleted-when-still-old", "kept-when-already-new",
                                  "reminder-until-gone", "resume"])
def test_the_saved_key_file(data, tmp_path, case):
    saved = (tmp_path / "outside" / "new.key").resolve()
    saved.parent.mkdir(exist_ok=True)
    source = {"save_to": str(saved)}
    if case == "new-0600":
        res = _run(answers=ALL, env={"SOURCE": json.dumps(source)})
        assert "lines" in res, res
        assert saved.exists() and stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert saved.read_text().strip() == kr.current(kr.load_keyring(data))["key"]
        assert any(f.get("path") == str(saved) for f in kr.load_keyring(data)["saved_files"])
        assert any(str(saved) in line for line in res["lines"])
    elif case == "exists-refused":
        saved.write_text("x")
        before = kr.keyring_path(data).read_bytes()
        res = _run(answers=ALL, env={"SOURCE": json.dumps(source)})
        assert res.get("stopped") == "CompromisedRefused" and "already exists" in res["text"], res
        assert saved.read_text() == "x" and kr.keyring_path(data).read_bytes() == before
        assert not (data / ".vault-rotation.json").exists()
    elif case == "inside-a-data-folder-refused":
        inside = data / "inside.key"
        res = _run(answers=ALL, env={"SOURCE": json.dumps({"save_to": str(inside)})})
        assert res.get("stopped") == "CompromisedRefused" and "inside the data folder" in res["text"], res
        assert not inside.exists() and not (data / ".vault-rotation.json").exists()
    elif case == "deleted-when-still-old":
        res = _run(point="L1", mode="disk", answers=ALL, env={"SOURCE": json.dumps(source)})
        assert res.get("stopped") == "CompromisedStopped", res
        assert not saved.exists()
        assert "deleted" in res["text"].lower() and "Nothing was changed" not in res["text"], res
    elif case == "kept-when-already-new":
        res = _run(point="L4", mode="disk", answers=ALL, env={"SOURCE": json.dumps(source)})
        assert res.get("stopped") == "CompromisedStopped", res
        assert saved.exists() and saved.read_text().strip() == kr.current(kr.load_keyring(data))["key"]
        assert "already uses the new key" in res["text"] and "store" in res["text"].lower(), res
    elif case == "reminder-until-gone":
        res = _run(point="L1", mode="kill", answers=ALL, env={"SOURCE": json.dumps(source)})
        assert res.get("killed"), res
        assert saved.exists()
        after = _start()
        assert any(str(saved) in n and "not in use" in n for n in after["notes"]), after
        saved.unlink()
        again = _start()
        assert not any(str(saved) in n for n in again["notes"]), again
        ring = kr.load_keyring(data)
        assert not any(f.get("path") == str(saved) for f in ring.get("saved_files", [])), ring
    elif case == "resume":
        res = _run(point="L2", mode="kill", answers=ALL, env={"SOURCE": json.dumps(source)})
        assert res.get("killed"), res
        assert saved.exists()
        resumed = _run(resume=True, answers=ALL)
        assert "lines" in resumed, resumed
        assert saved.exists() and saved.read_text().strip() == kr.current(kr.load_keyring(data))["key"]
        after = _start()
        assert any(str(saved) in n and "current vault key" in n for n in after["notes"]), after


def test_l9_after_an_error_says_the_key_is_retired(data):
    """L9-after: the ring already marked the key retired; the error text must say so, not "still retiring"."""
    k0 = kr.read_key_file(data)
    assert "lines" in _run(answers=ALL)
    cut = _run(resume=True, point="L9-after", mode="disk", answers=ALL)
    assert cut.get("stopped") == "CompromisedStopped", cut
    ring = kr.load_keyring(data)
    assert kr.find(ring, key_fingerprint(k0))["status"] == "retired"
    assert "retired" in cut["text"] and "still kept as retiring" not in cut["text"], cut
    assert kr.current(ring)["key"] != k0



def test_a_noted_backup_deleted_before_resume_is_settled_and_audited(data):
    """F6: row L7c with the noted file deleted: --resume does not stop again, it retires the key and audits."""
    k0 = kr.read_key_file(data)
    cut = _run(answers=ALL, point="L6b")
    assert cut.get("killed")
    progress = json.loads((data / ".vault-rotation.json").read_text())
    noted = [p for p, r in progress["backups"].items() if r.get("state") == "noting"]
    assert len(noted) == 1
    gone_path = Path(noted[0])
    gone_path.unlink()
    resumed = _run(resume=True, answers=ALL)
    assert "lines" in resumed, resumed
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"
    rows = [r for r in _audit(data, "credential_vault.compromised_backup_deleted") if r.get("backup") == str(gone_path)]
    assert rows, rows


@pytest.mark.parametrize("case", ["changed", "missing"])
def test_resume_repairs_the_key_file_after_the_backup_was_checked(data, case):
    """O1: the key file is always a copy of the current key, also on a late --resume."""
    k0 = kr.read_key_file(data)
    assert "lines" in _run(answers=ALL)
    k1 = kr.read_key_file(data)
    if case == "changed":
        kr.write_private_atomic(kr.key_file_path(data), k0.encode())
    else:
        kr.key_file_path(data).unlink()
    resumed = _run(resume=True, answers=ALL)
    assert "lines" in resumed, resumed
    assert kr.read_key_file(data) == k1
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_resume_with_only_an_old_retired_key_does_not_call_it_the_compromised_key(data):
    """O2: --resume on a folder with a retired previous key only states that no compromised flow is unfinished."""
    ring = kr.load_keyring(data)
    k_old = kr.read_key_file(data)
    ring["keys"][0]["status"] = "retired"
    ring["keys"][0].pop("key")
    ring["keys"][0]["retired_at"] = kr.now()
    ring["keys"].append(kr.entry(Fernet.generate_key().decode(), "test", "current"))
    kr.save_keyring(data, ring)
    res = _run(resume=True, answers=ALL)
    assert "lines" in res, res
    text = "\n".join(res["lines"])
    assert "no rotation after a compromised key is unfinished" in text and "The compromised key" not in text


def test_the_first_run_reminds_when_koompany_vault_key_is_set(data):
    """O3: the result reminds to remove KOMPANY_VAULT_KEY after a key change."""
    k0 = kr.read_key_file(data)
    res = _run(answers=ALL, env={"KOMPANY_VAULT_KEY": k0})
    assert "lines" in res, res
    assert any("KOMPANY_VAULT_KEY is still set" in line for line in res["lines"]), res["lines"]
    assert k0 not in "\n".join(res["lines"])


def test_a_missing_also_folder_refuses_the_retirement(data, tmp_path):
    """O5: an unchecked backup place refuses the retirement and is named as such."""
    missing = tmp_path / "not-mounted"
    env = {"ALSO": json.dumps([str(missing)])}
    k0 = kr.read_key_file(data)
    assert "lines" in _run(answers=ALL, env=env)
    refused = _run(resume=True, answers=ALL, env=env)
    text = "\n".join(refused.get("lines", [])) + refused.get("text", "")
    assert "is not retired yet" in text and str(missing) in text and "could not be checked" in text, refused
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"
    missing.mkdir()
    done = _run(resume=True, answers=ALL, env=env)
    assert "lines" in done, done
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


@pytest.mark.parametrize("case", ["import", "rotate", "unreadable"])
def test_compromised_does_not_overwrite_another_unfinished_flow(data, case):
    """B1-C1: only a compromised record with an untouched ring may be replaced; others are refused unchanged."""
    path = data / ".vault-rotation.json"
    if case == "unreadable":
        path.write_bytes(b"\xff\xfe{")
    elif case == "import":
        path.write_text(json.dumps({"flow": "import", "import_id": "i1", "target": "example",
                                    "files": [], "folders": [], "stage": ".kompany-import-i1"}))
    else:
        path.write_text(json.dumps({"flow": "rotate", "from": "a" * 64, "to": "b" * 64,
                                    "started_at": "2026-12-31T00:00:00+00:00"}))
    before = path.read_bytes()
    ring_before = kr.keyring_path(data).read_bytes()
    res = _run(answers=ALL)
    assert res.get("stopped") == "CompromisedRefused", res
    assert "start Kompany once first" in res["text"], res
    assert path.read_bytes() == before and kr.keyring_path(data).read_bytes() == ring_before


def test_a_missing_noted_backup_needs_a_typed_confirmation(data):
    """B1-C2: not found may be an unmounted disk; nothing is settled or audited until a person confirms."""
    k0 = kr.read_key_file(data)
    cut = _run(answers=ALL, point="L6b")
    assert cut.get("killed")
    progress = json.loads((data / ".vault-rotation.json").read_text())
    noted = [p for p, r in progress["backups"].items() if r.get("state") == "noting"]
    assert len(noted) == 1
    path = Path(noted[0])
    path.unlink()
    stopped = _run(resume=True, answers={"type": False})
    assert stopped.get("stopped") == "CompromisedStopped", stopped
    assert "not found" in stopped["text"] and "not mounted" in stopped["text"], stopped
    assert not [r for r in _audit(data, "credential_vault.compromised_backup_deleted")
                if r.get("backup") == str(path)]
    assert json.loads((data / ".vault-rotation.json").read_text())["backups"][str(path)]["state"] == "noting"
    done = _run(resume=True, answers=ALL)
    assert "lines" in done, done
    rows = [r for r in _audit(data, "credential_vault.compromised_backup_deleted") if r.get("backup") == str(path)]
    assert rows and rows[-1].get("not_found") is True and rows[-1].get("confirmed_deleted") is True
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


def test_a_noted_backup_whose_disk_comes_back_continues(data, tmp_path):
    """B1-C2: the file comes back (the disk is mounted again): the resume goes on without any confirmation."""
    k0 = kr.read_key_file(data)
    cut = _run(answers=ALL, point="L6b")
    assert cut.get("killed")
    progress = json.loads((data / ".vault-rotation.json").read_text())
    path = Path([p for p, r in progress["backups"].items() if r.get("state") == "noting"][0])
    parked = tmp_path / "parked.db"
    path.replace(parked)
    stopped = _run(resume=True, answers={"type": False})
    assert stopped.get("stopped") == "CompromisedStopped" and "not found" in stopped["text"], stopped
    parked.replace(path)
    done = _run(resume=True, answers=ALL)
    assert "lines" in done, done
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"


@pytest.mark.parametrize("case", ["missing", "unreadable", "symlink"])
def test_unseen_backup_places_are_not_offered_for_delete(data, tmp_path, case):
    """B1-C3: an unseen place is only described, never offered for delete; the retirement refuses."""
    k0 = kr.read_key_file(data)
    if case == "missing":
        unseen = tmp_path / "unmounted"
        env = {"ALSO": json.dumps([str(unseen)])}
        restore = None
    elif case == "unreadable":
        ext = tmp_path / "ext"
        ext.mkdir()
        unseen = ext / "u.db"
        unseen.write_bytes((data / "kompany.db").read_bytes())
        unseen.chmod(0)
        env = {"ALSO": json.dumps([str(ext)])}
        restore = lambda: unseen.chmod(0o600)
    else:
        real = tmp_path / "real-backups"
        (data / "backups").rename(real)
        unseen = data / "backups"
        unseen.symlink_to(real, target_is_directory=True)
        env = {}
        restore = None
    try:
        first = _run(answers=ALL, env=env)
        assert "lines" in first, first
        assert not any("[d]" in q and str(unseen) in q for q in first["asked"]), first["asked"]
        assert not [r for r in _audit(data, "credential_vault.compromised_backup_deleted")
                    if str(unseen) in str(r.get("backup", ""))]
        assert any(str(unseen) in line for line in first["lines"]), first["lines"]
        refused = _run(resume=True, answers=ALL, env=env)
        text = "\n".join(refused.get("lines", [])) + refused.get("text", "")
        assert "is not retired yet" in text and str(unseen) in text and "could not be checked" in text, refused
        assert not [r for r in _audit(data, "credential_vault.compromised_backup_deleted")
                    if str(unseen) in str(r.get("backup", ""))]
        assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retiring"
        if case == "symlink":
            assert unseen.is_symlink() and any(real.iterdir())
    finally:
        if restore is not None:
            restore()


def test_saved_cleanup_only_cleans_the_run_that_wrote_the_progress(data, tmp_path):
    """B1-C4: another run's progress and saved copy are never removed by a refused command."""
    from kompany.core import vault_compromised

    k0 = kr.read_key_file(data)
    other_key = Fernet.generate_key().decode()
    saved = (tmp_path / "other.key").resolve()
    saved.write_text(other_key)
    saved.chmod(0o600)
    progress = {"flow": "compromised", "from": key_fingerprint(k0), "to": key_fingerprint(other_key),
                "started_at": "2026-12-31T01:00:00+00:00",
                "saved_file": {"path": str(saved), "id": kr.key_id(key_fingerprint(other_key))}}
    path = data / ".vault-rotation.json"
    kr.write_private_atomic(path, json.dumps(progress).encode())
    before = path.read_bytes()
    # Not this run's progress (a refused command that wrote nothing): touches nothing.
    assert vault_compromised._saved_after_error(data, progress, mine={}) == ("", False)
    assert vault_compromised._saved_after_error(
        data, progress, mine={"flow": "compromised", "from": key_fingerprint(k0),
                              "to": key_fingerprint(other_key), "started_at": "other"}) == ("", False)
    assert saved.exists() and path.read_bytes() == before
    # This run's own progress: the useless copy and the progress go, as designed.
    note, deleted = vault_compromised._saved_after_error(
        data, progress, mine={"flow": "compromised", "from": key_fingerprint(k0),
                              "to": key_fingerprint(other_key),
                              "started_at": "2026-12-31T01:00:00+00:00"})
    assert deleted and "was deleted" in note and not saved.exists() and not path.exists()


def test_restarting_with_the_same_key_as_the_saved_copy_keeps_it(data, tmp_path):
    """B1-C5: --from-file with the same key as the old saved copy does not delete that copy."""
    saved = (tmp_path / "same.key").resolve()
    saved.parent.mkdir(exist_ok=True)
    cut = _run(point="L1", mode="kill", answers=ALL, env={"SOURCE": json.dumps({"save_to": str(saved)})})
    assert cut.get("killed") and saved.exists()
    res = _run(answers=ALL, env={"SOURCE": json.dumps({"from_file": str(saved)})})
    assert "lines" in res, res
    assert saved.exists() and saved.read_text().strip() == kr.read_key_file(data)
    assert any(f.get("path") == str(saved) for f in kr.load_keyring(data)["saved_files"])


def test_a_saved_copy_on_a_disk_that_is_not_mounted_is_not_forgotten(data, tmp_path):
    """B1-C6: a missing file whose folder is gone stays in the table; a missing file in a present folder is removed."""
    usb = tmp_path / "usb"
    usb.mkdir()
    saved = usb / "new.key"
    k_other = Fernet.generate_key().decode()
    saved.write_text(k_other)
    saved.chmod(0o600)
    ring = kr.load_keyring(data)
    ring["saved_files"].append({"path": str(saved), "id": kr.key_id(key_fingerprint(k_other))})
    kr.save_keyring(data, ring)
    assert any(str(saved) in n for n in _start()["notes"])
    saved.unlink()
    usb.rmdir()
    missing_usb = _start()
    assert not any(str(saved) in n for n in missing_usb["notes"])
    assert any(f.get("path") == str(saved) for f in kr.load_keyring(data)["saved_files"])
    usb.mkdir()
    saved.write_text(k_other)
    saved.chmod(0o600)
    assert any(str(saved) in n for n in _start()["notes"])
    saved.unlink()
    gone = _start()
    assert not any(str(saved) in n for n in gone["notes"])
    assert not any(f.get("path") == str(saved) for f in kr.load_keyring(data)["saved_files"])


def test_the_confirmation_for_a_backup_carries_the_reason(data):
    """B3-8 in the compromised flow: confirm_unneeded receives check.reasons and shows why the backup is uncertain."""
    import shutil

    k0 = kr.read_key_file(data)
    loose = data / "loose.db"
    shutil.copyfile(data / "kompany.db", loose)
    Path(str(loose) + "-shm").write_bytes(b"x")
    first = _run(answers=ALL)
    assert "lines" in first, first
    done = _run(resume=True, answers=ALL)
    assert "lines" in done, done
    prompt = next((q for q in done["asked"] if "could not prove that" in q), "")
    assert "The reason:" in prompt and "-shm" in prompt and "Delete it by hand" in prompt, done["asked"]
    assert kr.find(kr.load_keyring(data), key_fingerprint(k0))["status"] == "retired"
