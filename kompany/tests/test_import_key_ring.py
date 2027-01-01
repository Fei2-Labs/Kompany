"""Import with a key ring, completely or not at all (design v10 section 9, table E3 to E7). Invented keys only.

A cut-off is a real stop: a child process ends itself (``os._exit``) at the named step. The start of the
engine calls ``import_state.settle`` through ``restore_cli.check_mark_at_start`` (line A's file); until
that line is in, these tests call the two in the same order themselves.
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

from kompany.state import export_bundle as eb
from kompany.state import import_state as ist
from kompany.state import vault_keyring as kr
from kompany.state.vault_check import key_fingerprint

PASS = "an invented passphrase"


def _run(code: str, *args: str, ok: bool = True):
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code), *map(str, args)], capture_output=True,
                         text=True, timeout=300)
    if ok:
        assert out.returncode == 0, out.stdout + out.stderr
    return out


MAKE = '''
    import os, sys
    os.environ["KOMPANY_DATA_DIR"] = sys.argv[1]
    from kompany.core.engine import KompanyEngine
    e = KompanyEngine()
    if sys.argv[2]:
        e.initialize_company(sys.argv[2], 5.0)
        e.credentials.set("openai_api_key", "value-of-" + sys.argv[2])
    e.db.close()
'''
IMPORT = '''
    import sys
    from pathlib import Path
    from kompany.state.export_bundle import import_bundle
    import_bundle(Path(sys.argv[1]), "an invented passphrase", Path(sys.argv[2]), force=True)
'''


@pytest.fixture
def sides(tmp_path, monkeypatch):
    """A bundle of company ``source`` with extra files, and a target with its own company and backup."""
    monkeypatch.delenv("KOMPANY_VAULT_KEY", raising=False)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    src, dst = tmp_path / "source", tmp_path / "target"
    _run(MAKE, src, "source")
    (src / "config.yaml").write_text("currency: SEK\n")
    (src / "extensions" / "deep").mkdir(parents=True, exist_ok=True)
    (src / "extensions" / "deep" / "one.txt").write_text("from the bundle")
    bundle = tmp_path / "source.kmp"
    eb.create_bundle(src, PASS, bundle)
    _run(MAKE, dst, "target")
    (dst / "config.yaml").write_text("currency: NOK\n")
    return bundle, src, dst


def _files(folder: Path) -> dict[str, bytes]:
    """Everything an import may change, without the database and the backups a restore may add."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and p.parts[len(folder.parts)] != "backups" and not p.name.startswith("kompany.db")
            and p.name != ".kompany.lock"}


def _credential(folder: Path) -> str:
    conn = sqlite3.connect(str(folder / "kompany.db"))
    try:
        token = conn.execute("SELECT ciphertext FROM credential_vault WHERE name = 'openai_api_key'").fetchone()[0]
        assert kr.db_fingerprint(conn) == kr.current(kr.load_keyring(folder))["fingerprint"]
    finally:
        conn.close()
    return Fernet(kr.read_key_file(folder).encode()).decrypt(token.encode()).decode()


def _statuses(folder: Path) -> dict[str, str]:
    return {e["fingerprint"]: e["status"] for e in kr.load_keyring(folder)["keys"]}


def _next_start(folder: Path):
    from kompany.core.data_folder import data_folder
    from kompany.core.restore_cli import check_mark_at_start

    from kompany.core.restore_cli import RestoreUnverified

    try:
        try:
            text = check_mark_at_start(folder)
        except RestoreUnverified as exc:
            raise ist.ImportStopped(str(exc)) from exc
        return text if text is not None else ist.settle(folder)
    finally:
        data_folder(folder).release()   # the next subprocess is a separate program that takes the folder alone


def _leftovers(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith((ist.STAGE_PREFIX, ist.PROGRESS_FILENAME,
                                                                        ist.RESTORE_MARK, "kompany.db.importing"))
                  ) + sorted(p.name for p in (folder / "backups").glob("import-*"))


def test_into_a_new_folder_the_bundle_s_key_is_current(sides, tmp_path):
    bundle, src, _dst = sides
    new = tmp_path / "new" / "place"
    _run(IMPORT, bundle, new)
    assert _credential(new) == "value-of-source"
    assert _statuses(new) == {key_fingerprint(kr.read_key_file(src)): "current"}
    assert (new / "extensions" / "deep" / "one.txt").read_text() == "from the bundle"
    assert _leftovers(new) == []
    _run(MAKE, new, "")                                     # an engine starts on it
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".kompany-import")] == []


def test_into_a_folder_with_data_the_target_keeps_its_key(sides):
    bundle, src, dst = sides
    before = bundle.read_bytes()
    own, brought = kr.read_key_file(dst), kr.read_key_file(src)
    _run(IMPORT, bundle, dst)
    assert kr.read_key_file(dst) == own and _credential(dst) == "value-of-source"
    assert _statuses(dst) == {key_fingerprint(own): "current", key_fingerprint(brought): "previous"}
    assert (dst / "config.yaml").read_text() == "currency: SEK\n"
    assert _leftovers(dst) == [] and bundle.read_bytes() == before
    _run(MAKE, dst, "")


def test_a_new_machine_whose_engine_started_once_takes_the_bundle_s_key(sides, tmp_path):
    bundle, src, _dst = sides
    fresh = tmp_path / "fresh"
    _run(MAKE, fresh, "")
    own = kr.read_key_file(fresh)
    _run(IMPORT, bundle, fresh)
    assert _credential(fresh) == "value-of-source"
    assert _statuses(fresh) == {key_fingerprint(own): "previous", key_fingerprint(kr.read_key_file(src)): "current"}
    _run(MAKE, fresh, "")


@pytest.mark.parametrize("case", ["retiring", "retired", "rotation-unfinished", "restore-unfinished", "row-does-not-open"])
def test_a_refused_import_changes_nothing(sides, tmp_path, case):
    bundle, src, dst = sides
    brought = kr.read_key_file(src)
    if case in ("retiring", "retired"):
        ring = kr.load_keyring(dst)
        entry = kr.entry(brought, "test", case)
        if case == "retired":
            entry.pop("key")
        ring["keys"].append(entry)
        kr.save_keyring(dst, ring)
    if case == "rotation-unfinished":
        (dst / ist.PROGRESS_FILENAME).write_text(json.dumps({"flow": "compromised"}))
    if case == "restore-unfinished":
        (dst / ist.RESTORE_MARK).write_text("{}")
    if case == "row-does-not-open":
        import base64
        import io
        import tarfile

        head, token = bundle.read_bytes()[len(eb.MAGIC):].split(b"\n", 1)
        fernet = Fernet(eb.derive_key(PASS, base64.b64decode(json.loads(head)["salt"])))
        buf = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(fernet.decrypt(token)), mode="r:gz") as tar, \
                tarfile.open(fileobj=buf, mode="w:gz") as out:
            for m in tar.getmembers():
                data = tar.extractfile(m).read()
                if m.name == ".vault-master.key":
                    data = Fernet.generate_key()
                    m.size = len(data)
                out.addfile(m, io.BytesIO(data))
        bundle.write_bytes(eb.MAGIC + head + b"\n" + fernet.encrypt(buf.getvalue()))
    before = {str(p): p.read_bytes() for p in dst.rglob("*") if p.is_file()}
    out = _run(IMPORT, bundle, dst, ok=False)
    assert out.returncode != 0 and "changed" in out.stderr and brought not in out.stderr
    assert {str(p): p.read_bytes() for p in dst.rglob("*") if p.is_file()} == before


# -- cut off --------------------------------------------------------------------------------

CUT = '''
    import os, sys
    from pathlib import Path
    from kompany.core import restore_cli
    from kompany.state import export_bundle as eb, import_state as ist, vault_keyring as kr
    bundle, target, step = sys.argv[1:4]
    stop = lambda *a, **k: os._exit(9)
    real_write = kr.write_private_atomic
    def before(module, name):
        setattr(module, name, stop)
    def after(module, name):
        real = getattr(module, name)
        def run(*a, **k):
            real(*a, **k); os._exit(9)
        setattr(module, name, run)
    def at_file(name, done):
        def write(path, data):
            if Path(path).name == name and ist.STAGE_PREFIX not in str(path):
                if done: real_write(path, data)
                os._exit(9)
            return real_write(path, data)
        kr.write_private_atomic = write
    if step == "E3": before(ist, "begin")
    elif step == "E4": after(ist, "begin")
    elif step == "E4-list": after(ist, "_write_progress")
    elif step == "E4b": at_file("one.txt", False)
    elif step == "E4c": at_file("one.txt", True)
    elif step == "E5-1": before(restore_cli, "_swap")
    elif step == "E5-2": after(restore_cli, "_swap")
    elif step == "E5-3": after(restore_cli, "restore_from_command_line")
    elif step == "E6": before(eb, "_place_database")
    elif step == "E7": after(eb, "_place_database")
    elif step == "E7-keyfile": before(eb, "_place_key_file")
    elif step == "E4-register": after(eb, "_register_as_backup")
    eb.import_bundle(Path(bundle), "an invented passphrase", Path(target), force=True)
'''


@pytest.mark.parametrize("step", ["E3", "E4-list", "E4", "E4b", "E4c", "E5-1", "E5-2", "E5-3"])
def test_cut_off_into_a_folder_with_data(sides, step):
    bundle, _src, dst = sides
    before, value = _files(dst), _credential(dst)
    inode = (dst / "kompany.db").stat().st_ino
    assert _run(CUT, bundle, dst, step, ok=False).returncode == 9
    text = _next_start(dst)
    assert _next_start(dst) is None                          # a second start has nothing to do
    assert (dst / "kompany.db").stat().st_ino == inode
    if step in ("E5-2", "E5-3"):
        assert "finished now" in text and _credential(dst) == "value-of-source"
        assert (dst / "extensions" / "deep" / "one.txt").exists()
    else:
        assert (text is None) if step == "E3" else ("did not happen" in text)
        assert _files(dst) == before and _credential(dst) == value
        assert not (dst / "extensions" / "deep").exists()
    assert _leftovers(dst) == []
    _run(MAKE, dst, "")
    _run(IMPORT, bundle, dst)                                # and the import can be run again
    assert _credential(dst) == "value-of-source"


@pytest.mark.parametrize("how", ["new-file", "replaced-file"])
def test_cut_off_E4d_a_file_somebody_changed_stops_and_nothing_is_removed(sides, how):
    bundle, _src, dst = sides
    assert _run(CUT, bundle, dst, "E4", ok=False).returncode == 9
    name = "extensions/deep/one.txt" if how == "new-file" else "config.yaml"
    (dst / name).write_text("changed by a person")
    before = {str(p): p.read_bytes() for p in dst.rglob("*") if p.is_file()}
    with pytest.raises(ist.ImportStopped, match="changed since then"):
        _next_start(dst)
    assert {str(p): p.read_bytes() for p in dst.rglob("*") if p.is_file()
            and p.name != ".kompany.lock"} == {k: v for k, v in before.items() if not k.endswith(".kompany.lock")}


@pytest.mark.parametrize("stop", ["_write_private", "_clean_up"])
def test_cut_off_E5b_putting_back_can_itself_be_cut_off(sides, monkeypatch, stop):
    bundle, _src, dst = sides
    before = _files(dst)
    assert _run(CUT, bundle, dst, "E4", ok=False).returncode == 9
    with monkeypatch.context() as m:
        if stop == "_clean_up":
            m.setattr(ist, "_clean_up", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        else:
            real, count = kr.write_private_atomic, [0]

            def second(path, data):
                count[0] += 1
                if count[0] == 2:
                    raise KeyboardInterrupt
                real(path, data)

            m.setattr(kr, "write_private_atomic", second)
        with pytest.raises(KeyboardInterrupt):
            _next_start(dst)
    assert "did not happen" in _next_start(dst)
    assert _files(dst) == before and _leftovers(dst) == []


def test_cut_off_E6_into_an_empty_folder_does_not_start_and_can_be_imported_again(sides, tmp_path):
    bundle, _src, _dst = sides
    new = tmp_path / "new"
    assert _run(CUT, bundle, new, "E6", ok=False).returncode == 9
    assert kr.load_keyring(new) is not None and not (new / "kompany.db").exists()
    with pytest.raises(ist.ImportStopped, match="kompany import"):
        _next_start(new)
    _run(IMPORT, bundle, new)
    assert _credential(new) == "value-of-source" and _leftovers(new) == []


@pytest.mark.parametrize("step", ["E7", "E7-keyfile"])
def test_cut_off_E7_the_database_is_in_place_and_the_start_finishes(sides, tmp_path, step):
    bundle, _src, _dst = sides
    new = tmp_path / "new"
    assert _run(CUT, bundle, new, step, ok=False).returncode == 9
    assert (new / "kompany.db").exists() and not (new / ".vault-master.key").exists()
    assert "finished now" in _next_start(new)
    assert _leftovers(new) == []
    _run(MAKE, new, "")            # table A writes the missing key file on the next start
    assert _credential(new) == "value-of-source"


def test_rerun_after_cut_before_restore_on_a_new_machine_succeeds(sides, tmp_path):
    bundle, _src, _dst = sides
    fresh = tmp_path / "fresh"
    _run(MAKE, fresh, "")
    assert _run(CUT, bundle, fresh, "E4-register", ok=False).returncode == 9
    assert any((fresh / "backups").glob("import-*.db"))
    out = _run(IMPORT, bundle, fresh, ok=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert _credential(fresh) == "value-of-source" and _leftovers(fresh) == []
    _run(MAKE, fresh, "")


def test_no_key_in_the_progress_file(sides):
    bundle, src, dst = sides
    assert _run(CUT, bundle, dst, "E4", ok=False).returncode == 9
    text = (dst / ist.PROGRESS_FILENAME).read_text()
    assert kr.read_key_file(src) not in text and kr.read_key_file(dst) not in text
    assert (dst / ist.PROGRESS_FILENAME).stat().st_mode & 0o777 == 0o600


# -- step-5 review finding 1: complete import into paths with #, ?, %23 ---------------------------------------

@pytest.mark.parametrize("name", ["new#place", "new?place", "new%23place"])
@pytest.mark.parametrize("existing", [False, True])
def test_a_complete_import_into_a_path_with_hash_question_or_percent(sides, tmp_path, name, existing):
    bundle, src, _dst = sides
    target = tmp_path / name
    if existing:
        _run(MAKE, target, "target")
    before = {p.name for p in tmp_path.iterdir()} - {name}
    _run(IMPORT, bundle, target)
    assert {p.name for p in tmp_path.iterdir()} == before | {name}
    assert _credential(target) == "value-of-source"
    if existing:
        own, brought = kr.read_key_file(target), kr.read_key_file(src)
        assert own != brought
        assert _statuses(target) == {key_fingerprint(own): "current", key_fingerprint(brought): "previous"}
    else:
        assert _statuses(target) == {key_fingerprint(kr.read_key_file(src)): "current"}
    assert _leftovers(target) == []


# -- S5-2: checks repeated after the lock, and wording after settle -------------------------------------------

@pytest.mark.parametrize("case", ["rotate", "compromised", "restore", "retired"])
def test_s5_2_an_unfinished_rotation_or_restore_inserted_before_the_lock_refuses_unchanged(
        sides, tmp_path, monkeypatch, case):
    from kompany.core import data_folder as df_mod

    bundle, src, dst = sides
    brought = kr.read_key_file(src)
    written = {}
    real = df_mod.data_folder
    done = []

    def wrapped(path):
        if not done:
            done.append(1)
            if case == "retired":
                ring = kr.load_keyring(Path(path))
                entry = kr.entry(brought, "test", "retired")
                entry.pop("key")
                ring["keys"].append(entry)
                kr.save_keyring(Path(path), ring)
                written["bytes"] = kr.keyring_path(Path(path)).read_bytes()
            elif case == "restore":
                mark = Path(path) / ist.RESTORE_MARK
                mark.write_text("{}")
                written["bytes"] = mark.read_bytes()
            else:
                progress = Path(path) / ist.PROGRESS_FILENAME
                progress.write_text(json.dumps({"flow": case}))
                written["bytes"] = progress.read_bytes()
        return real(path)

    monkeypatch.setattr(df_mod, "data_folder", wrapped)
    with pytest.raises((eb.ImportRefused, eb.BundleKeyMismatch)) as refused:
        eb.import_bundle(bundle, PASS, dst, force=True)
    text = str(refused.value)
    if case == "retired":
        assert "retired" in text
        assert kr.keyring_path(dst).read_bytes() == written["bytes"]
    else:
        assert kr.keyring_path(dst).is_file()
        path = dst / (ist.RESTORE_MARK if case == "restore" else ist.PROGRESS_FILENAME)
        assert path.read_bytes() == written["bytes"]
        assert ("rotation has not finished" in text if case != "restore" else "a restore was cut off" in text)


def test_s5_2_a_refusal_after_settle_says_the_previous_import_was_put_back(sides, monkeypatch):
    bundle, _src, dst = sides
    assert _run(CUT, bundle, dst, "E4", ok=False).returncode == 9
    real = ist.settle

    def settle_then_rotate(data_dir, *, starting=True):
        text = real(data_dir, starting=starting)
        if "did not happen" in (text or ""):
            (Path(data_dir) / ist.PROGRESS_FILENAME).write_text(json.dumps({"flow": "rotate"}))
        return text

    monkeypatch.setattr(ist, "settle", settle_then_rotate)
    with pytest.raises(eb.ImportRefused) as refused:
        eb.import_bundle(bundle, PASS, dst, force=True)
    assert "previous broken import was put back; this run did not start" in str(refused.value)
    assert "Nothing was changed" not in str(refused.value)


def test_cut_off_E5_2_on_a_new_machine_start_finishes_and_corrects_the_key_file(sides, tmp_path):
    bundle, src, _dst = sides
    fresh = tmp_path / "fresh"
    _run(MAKE, fresh, "")
    own = kr.read_key_file(fresh)
    brought = kr.read_key_file(src)
    assert own != brought
    assert _run(CUT, bundle, fresh, "E5-2", ok=False).returncode == 9
    assert (fresh / ist.RESTORE_MARK).exists()
    assert kr.read_key_file(fresh) == own          # key file was still old at the cut
    assert "finished now" in _next_start(fresh)
    _run(MAKE, fresh, "")
    assert kr.read_key_file(fresh) == brought
    assert _credential(fresh) == "value-of-source" and _leftovers(fresh) == []


# -- S5-5: only top-level names export writes are accepted ---------------------------------------------------

def test_s5_5_import_skips_foreign_top_level_names_like_a_wal(tmp_path):
    from tests.test_export_bundle_target import raw_bundle

    src = tmp_path / "src"
    _run(MAKE, src, "source")
    (src / "config.yaml").write_text("currency: SEK\n")
    db = (src / "kompany.db").read_bytes()
    key = (src / ".vault-master.key").read_bytes()
    bundle = raw_bundle(tmp_path / "b.kmp", {
        "kompany.db": db, "config.yaml": b"currency: SEK\n", ".vault-master.key": key,
        "kompany.db-wal": b"foreign wal bytes", "notes.txt": b"skip me",
    }, PASS)
    target = tmp_path / "target"
    eb.import_bundle(bundle, PASS, target)
    assert (target / "kompany.db").exists() and (target / "config.yaml").exists()
    assert not (target / "kompany.db-wal").exists() and not (target / "notes.txt").exists()


# -- S5-6: a key ring inside a bundle does not replace the target's ring ---------------------------------------

def test_s5_6_a_key_ring_inside_a_bundle_does_not_overwrite_the_targets_ring(sides, tmp_path):
    from tests.test_export_bundle_target import raw_bundle

    bundle, src, dst = sides
    evil = Fernet.generate_key().decode()
    evil_ring = kr.new_ring(evil, "bundle")
    raw = raw_bundle(tmp_path / "with-ring.kmp", {
        "kompany.db": (src / "kompany.db").read_bytes(),
        "config.yaml": b"currency: SEK\n",
        ".vault-master.key": kr.read_key_file(src).encode(),
        ".vault-keyring.json": (json.dumps(evil_ring, indent=2) + "\n").encode(),
    }, PASS)
    own, brought = kr.read_key_file(dst), kr.read_key_file(src)
    eb.import_bundle(raw, PASS, dst, force=True)
    ring = kr.load_keyring(dst)
    assert kr.current(ring)["key"] == own
    assert {e["key"] for e in ring["keys"]} == {own, brought}
    assert evil not in kr.keyring_path(dst).read_text()
    assert _credential(dst) == "value-of-source"


def test_an_import_without_force_refuses_when_a_database_appears_before_the_lock(sides, tmp_path, monkeypatch):
    from kompany.core import data_folder as df_mod

    bundle, _src, _dst = sides
    target = tmp_path / "empty-target"
    target.mkdir()
    real = df_mod.data_folder
    done = []

    def wrapped(path):
        if not done:
            done.append(1)
            (Path(path) / "kompany.db").write_bytes(b"just appeared")
        return real(path)

    monkeypatch.setattr(df_mod, "data_folder", wrapped)
    with pytest.raises(FileExistsError, match="already exists"):
        eb.import_bundle(bundle, PASS, target)
    assert (target / "kompany.db").read_bytes() == b"just appeared"
