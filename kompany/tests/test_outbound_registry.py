"""Every way out of the machine is listed here, and each one passes the restart check.

After a restore, until the restart, nothing may leave the machine
(``core/restart_needed.py``). This test finds every file that can open a
network connection or start a sending program, and fails when one appears
that is not listed below. A listed file is either guarded (it calls
``refuse_outbound``, or ``check_url`` which calls it) or stays open for the
reason written next to it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "kompany"
CORE = Path(__file__).resolve().parents[2] / "agent-core" / "src" / "fei2_agent_core"

WAY_OUT = re.compile(
    r'urlopen|httpx\.(get|post|put|request|stream|Client|AsyncClient)|smtplib\.SMTP|boto3\.client'
    r'|socket\.create_connection|\["gh"|"push"|_invoke_provider|getaddrinfo'
    r'|sse_client|stdio_client|imaplib|poplib|ftplib|http\.client|requests\.(get|post|put|request|Session)'
    r'|aiohttp|websockets?\.connect|asyncio\.open_connection|socket\.socket\('
    r'|subprocess\.(Popen|run|call|check_output|check_call)|create_subprocess_(exec|shell)'
    r'|os\.(system|popen|exec\w*|spawn\w*)\(|runner\.(start|resume)\(|\.page\(|(?<![\w.])_git\('
)

GUARDED = "guarded"
LOCAL = "local only: "

REGISTRY = {
    "channels/email_in.py": GUARDED,  # IMAP login
    "channels/telegram.py": GUARDED,
    "core/agent_tools/browser_tools.py": GUARDED,  # every page action: navigate, read, find, click, type, screenshot
    "core/agent_tools/mcp_client.py": GUARDED,  # every MCP session (sse and stdio), tool calls, the tool list
    "core/agent_tools/net_guard.py": GUARDED,  # check_url: web and browser tools, extensions, update feed
    "core/agent_tools/web_tools.py": GUARDED,
    "core/credential_broker.py": GUARDED,
    "core/engine_parts/agentic_chat.py": GUARDED,  # agent program for the chat
    "core/extensions/worker.py": GUARDED,  # no extension child starts; its fetches also pass net_guard
    "core/harness/native_tools.py": GUARDED,  # run_shell of the agents
    "core/harness_execution/executor.py": GUARDED,  # agent programs for tasks (start and resume)
    "core/self_update/pipeline.py": GUARDED,  # the whole self-update flow and its agent program
    "core/self_update/promotion.py": GUARDED,
    "core/self_update/testenv.py": GUARDED,  # pip install for the self-update tests
    "core/self_update/workspace.py": GUARDED,
    "core/updater/feed.py": GUARDED,
    "core/updater/install.py": GUARDED,
    "core/webhooks.py": GUARDED,
    "integrations/browser.py": GUARDED,
    "integrations/email_smtp.py": GUARDED,
    "interfaces/api_parts/integrations.py": GUARDED,
    "interfaces/api_parts/ops.py": GUARDED,
    "llm/client_parts/_provider_mixin.py": GUARDED,  # every model provider call, also the CLI providers
    "llm/client_parts/_watchdog_mixin.py": "calls _invoke_provider (guarded in _provider_mixin)",
    "llm/client.py": "calls _invoke_provider (guarded in _provider_mixin)",
    "llm/oauth/openai_pkce.py": GUARDED,
    "notifications.py": GUARDED,
    "state/remote_backup.py": GUARDED,
    "core/engine_parts/execution.py": "runner.resume is the project runner: its tasks go through "
                                      "harness_execution/executor.py or the model provider call (both guarded)",
    "core/harness_execution/monitor.py": "mentions runner.start in a comment only",
    # Programs on this machine that do not reach the network:
    "core/artifact_evolution/workspace.py": LOCAL + "git in the local artifact workspace (init, add, commit)",
    "core/build_info.py": LOCAL + "git rev-parse of the source checkout",
    "core/keychain_cleanup.py": LOCAL + "child Python process (`sys.executable -I -m "
                                 "kompany.core.keychain_cleanup`, or `keychain-delete` in the frozen app) reads and "
                                 "deletes the macOS keychain entry (`security delete-generic-password` through "
                                 "keyring); no network",
    "core/process_age.py": LOCAL + "`sysctl -n kern.boottime` and `ps -axww -o pid=,lstart=,command=` on macOS "
                            "(Linux reads /proc); process listing only, no network",
    "core/vault_compromised.py": LOCAL + "`ps -o ppid= -p <pid>` on macOS to walk its parent process chain "
                                 "(Linux reads /proc/<pid>/stat); process listing only, no network",
    "core/harness/offline.py": LOCAL + "re-executes the command given to it inside the network-less sandbox",
    "core/harness/workspace.py": LOCAL + "git in the task workspace (status, diff, init)",
    "core/model_source_ops.py": LOCAL + "version and login probes of the installed agent programs",
    "core/restart_needed.py": LOCAL + "ps for the start time of processes",
    "state/exclusive_check.py": LOCAL + "lsof",
    "state/keychain_probe.py": LOCAL + "child that reads the system keychain",
    "state/lock_probe.py": LOCAL + "child that tests the SQLite lock",
    "core/daemon_ops.py": LOCAL + "status probe of the engine on 127.0.0.1; systemctl and launchctl",
    "interfaces/api_parts/system.py": LOCAL + "probe of a browser debugging port on 127.0.0.1",
    "interfaces/mcp_http.py": LOCAL + "version probe of the engine on this machine",
    # Other programs: they never restored a backup, their own process has no mark.
    "interfaces/mcp_proxy.py": "another program (the MCP proxy): it never restored a backup, its own process has no mark",
    "installer/onboard_parts/model_source_step.py": "another program (kompany onboard), its process restored nothing",
    "installer/onboard_parts/provider_step.py": "another program (kompany onboard), its process restored nothing",
}

# Ways out that live in agent-core (a separately published package, not changed for 0.1.41),
# each with the Kompany check that stands before every use of it.
CORE_REGISTRY = {
    "harness/claude_code_runner.py": "started only through core/harness_execution/executor.py, "
                                     "core/self_update/pipeline.py or core/engine_parts/agentic_chat.py (guarded)",
    "harness/runner_utils.py": "Popen of every agent program (claude, codex, opencode runners); reached only "
                               "from the three guarded places",
    "harness/executor.py": "runner.start inside agent-core's own executor; Kompany does not call it "
                           "(it uses core/harness_execution/executor.py, guarded)",
    "harness/workspace.py": LOCAL + "git in the task workspace",
    "llm/claude_code.py": "called only from _provider_mixin._call_claude_code, behind _invoke_provider (guarded)",
    "llm/cli_providers.py": "called only from _provider_mixin._call_cli_provider, behind _invoke_provider (guarded)",
    "llm/kiro_acp.py": "the kiro provider; reached only through the model provider call (guarded)",
}


def _found(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*.py") if WAY_OUT.search(path.read_text())}


def _ways_out() -> set[str]:
    return _found(SRC)


def test_every_way_out_is_listed():
    unlisted = sorted(_ways_out() - set(REGISTRY))
    assert unlisted == [], f"new way out of the machine, list it and guard it: {unlisted}"


def _unguarded_functions(name: str) -> list[str]:
    """Functions whose own body has a way-out call but no check (a check elsewhere in the file is not enough)."""
    src = (SRC / name).read_text()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    missing = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = ast.get_source_segment(src, node) or ""
            if WAY_OUT.search(body) and not any(k in body for k in ("refuse_outbound", "check_url", "pending_text")):
                missing.append(node.name)
    return sorted(missing)


def test_every_guarded_way_out_has_the_check():
    missing = []
    for name, why in REGISTRY.items():
        if why != GUARDED:
            continue
        text = (SRC / name).read_text()
        if "refuse_outbound" not in text and "pending_text" not in text:
            missing.append(name)
        else:
            missing.extend(f"{name}:{fn}" for fn in _unguarded_functions(name))
    assert missing == []


def test_the_registry_has_no_stale_entries():
    assert sorted(set(REGISTRY) - _ways_out()) == []


def test_every_way_out_in_agent_core_is_listed_with_its_kompany_check():
    found = _found(CORE)
    assert sorted(found - set(CORE_REGISTRY)) == [], "a new way out in agent-core: list the Kompany check before it"
    assert sorted(set(CORE_REGISTRY) - found) == []


def test_agent_core_ways_out_are_reached_only_through_guarded_kompany_code():
    # The agent programs are started only where Kompany checks first.
    starters = sorted(str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
                      if re.search(r"runner\.(start|resume)\(", p.read_text()))
    assert starters == ["core/engine_parts/agentic_chat.py", "core/engine_parts/execution.py",
                        "core/harness_execution/executor.py", "core/harness_execution/monitor.py",
                        "core/self_update/pipeline.py"]
    for name in ("core/engine_parts/agentic_chat.py", "core/harness_execution/executor.py",
                 "core/self_update/pipeline.py"):
        assert "refuse_outbound" in (SRC / name).read_text(), name


def test_after_a_restore_a_remote_backup_upload_is_refused(monkeypatch):
    from kompany.core import restart_needed
    from kompany.core.restart_needed import RestartRequired
    from kompany.state import remote_backup

    calls = []

    class Client:
        def put_object(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(restart_needed, "_pending", {"pid": 1, "backup_id": "x"})
    cfg = remote_backup.RemoteBackupConfig.from_dict({
        "bucket": "b", "passphrase": "example-passphrase-1234", "endpoint_url": "https://s3.example.com",
        "access_key_id": "example-id", "secret_access_key": "example-secret"})
    import pytest

    with pytest.raises(RestartRequired):
        remote_backup.upload_bundle(cfg, Path("/nonexistent"), client=Client())
    assert calls == []


def test_after_a_restore_a_model_provider_call_is_refused(monkeypatch):
    import pytest

    from kompany.core import restart_needed
    from kompany.core.restart_needed import RestartRequired
    from kompany.llm.client import LLMClient

    monkeypatch.setattr(restart_needed, "_pending", {"pid": 1, "backup_id": "x"})
    client = LLMClient.__new__(LLMClient)
    with pytest.raises(RestartRequired):
        client._invoke_provider("anthropic", "model", "system", "prompt", 10, agent_name="x", directive_id=None)
