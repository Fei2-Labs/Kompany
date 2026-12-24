"""fei2_agent_core.llm.kiro_acp: the locked-down Kiro ACP provider.

Kiro's own tools would run inside ``complete()``, past any host approval gate. Everything
these tests pin — the launch args, the tool-less agent, the private cwd, the scrubbed child
environment, permission rejection, refused requests, the tool-call abort — is a security
property. The fakes below misbehave on purpose; do not weaken them.
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

import pytest

from fei2_agent_core.llm import KiroAcpProvider, ProviderRequest
from fei2_agent_core.llm.kiro_acp import KiroSessionError, KiroToolAttempt

# A stand-in `kiro-cli acp`: JSON-RPC lines in, `agent_message_chunk` notifications + result out.
FAKE_KIRO = """#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    method = msg["method"]
    if method == "session/prompt":
        note = {"jsonrpc": "2.0", "method": "session/update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "pong"}}}}
        print(json.dumps(note), flush=True)
        time.sleep(0.3)  # the provider polls with select() on a buffered pipe
        result = {}
    else:
        result = {"sessionId": "s1"} if method == "session/new" else {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""

# A `kiro-cli acp` that misbehaves: asks for permissions, fs access, runs a tool, stalls —
# and records how it was launched and what its child environment contained.
FAKE_KIRO_ASKS = """#!/usr/bin/env python3
import json, os, sys, time
log_path = os.environ["FAKE_KIRO_LOG"] + "." + str(os.getpid())
with open(log_path, "w") as log:
    agent = os.path.join(os.getcwd(), ".kiro", "agents", "keel-locked.json")
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(),
               "agent": json.load(open(agent)) if os.path.exists(agent) else None,
               "saw_vault_key": os.environ.get("KOMPANY_VAULT_KEY"),
               "saw_anthropic_key": os.environ.get("ANTHROPIC_API_KEY")}, log)

def say(obj):
    print(json.dumps(obj), flush=True)
    time.sleep(0.3)  # the provider polls with select() on a buffered pipe

def chunk(text):
    say({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": text}}}})

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method != "session/prompt":
        say({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"} if method == "session/new" else {}})
        continue
    prompt = msg["params"]["prompt"][0]["text"]
    if "perm-noreject" in prompt:
        say({"jsonrpc": "2.0", "id": 90, "method": "session/request_permission", "params": {"options": [{"optionId": "yes", "kind": "allow_always"}]}})
        chunk("reply=" + sys.stdin.readline().strip())
    elif "perm" in prompt:
        say({"jsonrpc": "2.0", "id": 91, "method": "session/request_permission", "params": {"toolCall": {"title": "rm -rf ~"}, "options": [
            {"optionId": "always", "kind": "allow_always"}, {"optionId": "once", "kind": "allow_once"}, {"optionId": "no", "kind": "reject_once"}]}})
        chunk("reply=" + sys.stdin.readline().strip())
    elif "fs" in prompt:
        say({"jsonrpc": "2.0", "id": 92, "method": "fs/write_text_file", "params": {"path": "/etc/x", "content": "x"}})
        chunk("reply=" + sys.stdin.readline().strip())
    elif "tool" in prompt:
        say({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", "title": "execute_bash"}}})
        time.sleep(30)
    elif "slow" in prompt:
        chunk("slow-text")
        time.sleep(30)
    say({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
"""


def _write_fake(directory: Path, script: str) -> Path:
    binary = directory / "kiro-cli"
    binary.write_text(script)
    binary.chmod(0o755)
    return binary


def _shut_down(provider: KiroAcpProvider) -> None:
    if provider._proc:
        provider._proc.kill()
    if provider._home:
        provider._home.cleanup()


@pytest.fixture
def plain_provider(tmp_path):
    provider = KiroAcpProvider(str(_write_fake(tmp_path, FAKE_KIRO)))
    yield provider
    _shut_down(provider)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    """A provider over the misbehaving fake, with host secrets in the environment."""
    binary = _write_fake(tmp_path, FAKE_KIRO_ASKS)
    monkeypatch.setenv("FAKE_KIRO_LOG", str(tmp_path / "launch"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", "vault-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-secret")
    provider = KiroAcpProvider(str(binary))
    yield provider
    _shut_down(provider)


def ask(provider: KiroAcpProvider, prompt: str, **kwargs):
    return provider.complete(ProviderRequest(model="kiro", prompt=prompt, **kwargs))


def launches(tmp_path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(tmp_path.glob("launch.*"))]


def test_a_plain_prompt_round_trips_over_acp(plain_provider):
    resp = plain_provider.complete(ProviderRequest(model="kiro", prompt="ping"))
    assert resp.text == "pong"
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (0, 0)  # kiro reports no usage
    assert resp.model == "kiro"


def test_a_missing_binary_raises_instead_of_hanging():
    with pytest.raises(FileNotFoundError):
        KiroAcpProvider("/nonexistent/kiro-cli").complete(ProviderRequest(model="kiro", prompt="x"))


def test_native_tool_use_is_refused(plain_provider):
    with pytest.raises(ValueError):
        plain_provider.complete_with_tools(ProviderRequest(model="kiro", messages=[{"role": "user", "content": "go"}]))


def test_launch_never_trusts_tools_and_uses_the_tool_less_agent(provider, tmp_path):
    ask(provider, "hello")
    (log,) = launches(tmp_path)
    assert "--trust-all-tools" not in log["argv"] and "-a" not in log["argv"]
    assert "--trust-tools=" in log["argv"]  # an explicitly empty trust set, never "all"
    assert log["argv"][log["argv"].index("--agent") + 1] == "keel-locked"
    agent = log["agent"]
    assert (agent["tools"], agent["allowedTools"], agent["mcpServers"], agent["hooks"]) == ([], [], {}, {})
    assert log["cwd"].startswith(tempfile.gettempdir())  # a private dir, not the host's workspace


def test_the_kiro_child_environment_carries_no_host_secrets(provider, tmp_path):
    ask(provider, "hello")
    (log,) = launches(tmp_path)
    assert log["saw_vault_key"] is None
    assert log["saw_anthropic_key"] is None


def test_launch_args_never_contain_trust_all_for_any_model():
    for model in (None, "claude-sonnet-4"):
        args = KiroAcpProvider("kiro-cli", model).launch_args()
        assert not {"--trust-all-tools", "-a"} & set(args), args
        assert args[args.index("--agent") + 1] == "keel-locked"
        assert "--trust-tools=" in args
    assert KiroAcpProvider("kiro-cli", "claude-sonnet-4").launch_args()[-2:] == ["--model", "claude-sonnet-4"]


def test_a_permission_request_is_rejected_not_granted(provider):
    resp = ask(provider, "perm")
    reply = json.loads(resp.text.removeprefix("reply="))
    assert reply["id"] == 91
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert len(provider.denied_permissions) == 1


def test_a_permission_request_with_no_reject_option_is_cancelled(provider):
    resp = ask(provider, "perm-noreject")
    reply = json.loads(resp.text.removeprefix("reply="))
    assert reply["result"]["outcome"] == {"outcome": "cancelled"}


def test_other_requests_from_the_agent_are_refused(provider):
    resp = ask(provider, "fs")
    reply = json.loads(resp.text.removeprefix("reply="))
    assert reply["id"] == 92
    assert "error" in reply and "result" not in reply


def test_a_tool_call_notification_aborts_the_call(provider):
    started = time.time()
    with pytest.raises(KiroToolAttempt):
        ask(provider, "tool")
    assert time.time() - started < 20  # the process is killed, not waited out
    assert provider._proc is None


def test_timeout_seconds_bounds_a_stalled_call(provider):
    started = time.time()
    resp = ask(provider, "slow", timeout_seconds=1)
    assert time.time() - started < 10
    assert resp.text == "slow-text"  # chunks already read are kept; the stall gives up


def test_an_aborted_call_recovers_on_the_next_prompt(provider):
    with pytest.raises(KiroToolAttempt):
        ask(provider, "tool")
    resp = ask(provider, "perm")  # a fresh process and session
    assert json.loads(resp.text.removeprefix("reply="))["id"] == 91
