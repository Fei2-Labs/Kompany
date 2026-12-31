"""After a restore, until the restart: approve nothing, change no protected setting, send nothing.

Each outside path has one check (``core/restart_needed.refuse_outbound``); the
mark ends with the process and never locks anybody out when that process is gone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest
from cryptography.fernet import Fernet

from kompany.core.approval_identity import CLI, Actor
from kompany.core.engine import KompanyEngine
from kompany.core.restart_needed import MARK_FILENAME, RestartRequired


@pytest.fixture
def restored(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    backup = e.create_backup(label="example")
    e._restore_for_dashboard(backup["id"], actor=Actor(CLI))
    yield e
    e.db.close()


def test_approvals_and_protected_settings_are_refused_until_the_restart(restored):
    from tests.approval_cards import file_card

    aid = file_card(restored, "system_alert")
    with pytest.raises(RestartRequired):
        restored.approve_request(aid, actor=Actor("dashboard"))
    with pytest.raises(RestartRequired):
        restored.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    other = KompanyEngine()  # every engine object of this process
    with pytest.raises(RestartRequired):
        other.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    other.db.close()


def test_nothing_is_sent_outside_until_the_restart(restored, monkeypatch):
    import urllib.request

    def no_network(*_a, **_k):
        raise AssertionError("a request left the machine")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    from kompany.channels.telegram import build_urllib_transport
    from kompany.core.agent_tools.net_guard import check_url
    from kompany.core.webhooks import _send_webhook
    from kompany.integrations.email_smtp import _resend_send, _smtp_send
    from kompany.notifications import TelegramNotifier

    with pytest.raises(RestartRequired):
        check_url("https://example.com/")  # agents' web and browser tools, extensions, update feed
    with pytest.raises(RestartRequired):
        build_urllib_transport("123:example")("sendMessage", {"chat_id": 1, "text": "x"})
    with pytest.raises(RestartRequired):
        _smtp_send({"smtp_host": "smtp.example.com", "smtp_user": "u", "smtp_password": "p"}, "a@example.com",
                   "s", "b")
    with pytest.raises(RestartRequired):
        _resend_send("example-key", "from@example.com", "a@example.com", "s", "b")
    with pytest.raises(RestartRequired):
        _send_webhook("https://example.com/hook", {"x": 1}, "")
    delivery = TelegramNotifier("123:example", "1").send({"kind": "k", "summary": "s"})
    assert delivery.status == "failed" and "restart" in delivery.error


def test_status_and_doctor_say_it_also_in_another_process(restored):
    from kompany.core.doctor import check_restart_needed
    from kompany.core.status_ops import build_status

    assert build_status(restored)["restart_required"] is True
    assert check_restart_needed(restored)["status"] == "fail"
    script = textwrap.dedent('''
        import json, sys
        from kompany.core.restart_needed import status_on_disk
        print(json.dumps(status_on_disk(sys.argv[1])))
    ''')
    out = subprocess.run([sys.executable, "-c", script, str(restored.settings.data_dir)], capture_output=True,
                         text=True, timeout=60)
    record = json.loads(out.stdout.strip().splitlines()[-1])
    assert record and record["pid"] == os.getpid()


def test_a_mark_of_a_process_that_is_gone_locks_nobody_out(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    data = os.environ["KOMPANY_DATA_DIR"]
    os.makedirs(data, exist_ok=True)
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    with open(os.path.join(data, MARK_FILENAME), "w") as fh:
        json.dump({"pid": gone.pid, "process_start": "linux:0", "backup_id": "x"}, fh)
    from kompany.core.restart_needed import status_on_disk

    assert status_on_disk(data) is None
    e = KompanyEngine()  # the start removes it
    assert not os.path.exists(os.path.join(data, MARK_FILENAME))
    e.set_credential("telegram_chat_id", "1", actor=Actor(CLI))
    e.db.close()
