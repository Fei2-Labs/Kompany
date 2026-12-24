"""fei2_agent_core.llm: providers behind one small interface, SDKs only as lazy extras."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest import mock

import pytest

from fei2_agent_core.llm import (
    AnthropicProvider,
    ClaudeCodeProvider,
    CodexCliProvider,
    EchoProvider,
    KiroAcpProvider,
    LLMProvider,
    MissingExtraError,
    OpencodeCliProvider,
    OpenAICompatibleProvider,
    ProviderRequest,
    ToolSpec,
    Usage,
    chatgpt_oauth_client,
    estimate_cost,
    is_quota_error,
    oauth_model_name,
)
from fei2_agent_core.llm.env_scrub import drop_env_vars, scrubbed_env

# --- the base install has no SDKs ------------------------------------------------

_BLOCK_SDKS = textwrap.dedent(
    """
    import sys

    class _Block:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in ("anthropic", "openai"):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    sys.meta_path.insert(0, _Block())
    """
)


def _run_without_sdks(body: str) -> subprocess.CompletedProcess:
    code = _BLOCK_SDKS + textwrap.dedent(body)
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)


def test_importing_the_core_and_llm_needs_no_sdk():
    proc = _run_without_sdks(
        """
        import fei2_agent_core, fei2_agent_core.llm
        from fei2_agent_core.llm import AnthropicProvider, OpenAICompatibleProvider
        assert "anthropic" not in sys.modules and "openai" not in sys.modules
        """
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("use", "extra"),
    [
        ("AnthropicProvider(api_key='k').complete(ProviderRequest(model='claude-x', prompt='hi'))", "anthropic"),
        ("OpenAICompatibleProvider(api_key='k').complete(ProviderRequest(model='gpt-x', prompt='hi'))", "openai"),
        ("chatgpt_oauth_client('token')", "openai"),
        ("list_openai_compatible_models('http://x', 'k')", "openai"),
    ],
)
def test_using_a_provider_without_its_extra_says_how_to_install_it(use, extra):
    proc = _run_without_sdks(
        f"""
        from fei2_agent_core.llm import *
        from fei2_agent_core.llm.providers import list_openai_compatible_models
        try:
            {use}
        except MissingExtraError as exc:
            assert isinstance(exc, ImportError)
            print(exc)
        else:
            raise SystemExit("no error")
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert f"pip install 'fei2-agent-core[{extra}]'" in proc.stdout


def test_a_cli_provider_needs_no_sdk():
    proc = _run_without_sdks(
        """
        from fei2_agent_core.llm import EchoProvider, ProviderRequest
        assert EchoProvider().complete(ProviderRequest(model='m', prompt='hi')).text == 'Echo: hi'
        """
    )
    assert proc.returncode == 0, proc.stderr


def test_sdk_smoke_when_the_extras_are_installed():
    anthropic = pytest.importorskip("anthropic")
    openai = pytest.importorskip("openai")
    assert isinstance(AnthropicProvider(api_key="k").client, anthropic.Anthropic)
    assert isinstance(OpenAICompatibleProvider(api_key="k", base_url="http://localhost:1").client, openai.OpenAI)
    assert isinstance(chatgpt_oauth_client("token"), openai.OpenAI)


# --- the interface ------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider",
    [
        EchoProvider(),
        AnthropicProvider(client=object()),
        OpenAICompatibleProvider(client=object()),
        ClaudeCodeProvider(),
        CodexCliProvider(),
        OpencodeCliProvider(),
        KiroAcpProvider(),
    ],
)
def test_every_provider_satisfies_the_protocol(provider):
    assert isinstance(provider, LLMProvider)


def test_echo_provider_records_calls_and_reports_usage():
    echo = EchoProvider()
    resp = echo.complete(ProviderRequest(model="m", system="be brief", prompt="two words"))
    assert resp.text == "Echo: two words"
    assert resp.usage == Usage(input_tokens=4, output_tokens=3)
    assert resp.model == "m" and resp.tool_calls == ()
    tool_resp = echo.complete_with_tools(
        ProviderRequest(model="m", messages=[{"role": "user", "content": "go"}], tools=[ToolSpec("t", "d")])
    )
    assert tool_resp.text == "Echo: go" and tool_resp.stop_reason == "end_turn"
    assert len(echo.calls) == 2


# --- API providers (fake SDK clients) -------------------------------------------------


def _anthropic_client(capture: dict, blocks, in_tok=11, out_tok=7):
    def create(**kwargs):
        capture.update(kwargs)
        return SimpleNamespace(
            content=blocks,
            usage=SimpleNamespace(input_tokens=in_tok, output_tokens=out_tok),
            stop_reason="tool_use",
        )

    return SimpleNamespace(messages=SimpleNamespace(create=create))


def test_anthropic_text_completion():
    capture: dict = {}
    provider = AnthropicProvider(client=_anthropic_client(capture, [SimpleNamespace(type="text", text="hi")]))
    resp = provider.complete(ProviderRequest(model="claude-x", system="sys", prompt="hello", max_tokens=50))
    assert capture == {
        "model": "claude-x", "max_tokens": 50, "system": "sys",
        "messages": [{"role": "user", "content": "hello"}],
    }
    assert (resp.text, resp.usage, resp.model) == ("hi", Usage(11, 7), "claude-x")


def test_anthropic_tool_use_normalizes_calls_and_replays_the_assistant_turn():
    capture: dict = {}
    blocks = [
        SimpleNamespace(type="text", text="let me fetch"),
        SimpleNamespace(type="tool_use", id="toolu_1", name="web_fetch", input={"url": "https://x.test"}),
    ]
    provider = AnthropicProvider(client=_anthropic_client(capture, blocks))
    tool = ToolSpec("web_fetch", "Fetch a URL.", {"type": "object", "properties": {"url": {"type": "string"}}})
    resp = provider.complete_with_tools(
        ProviderRequest(model="claude-x", system="sys", messages=[{"role": "user", "content": "go"}], tools=[tool])
    )
    assert capture["tools"] == [tool.to_anthropic()] and capture["tool_choice"] == {"type": "auto"}
    assert resp.stop_reason == "tool_use" and resp.text == "let me fetch"
    (call,) = resp.tool_calls
    assert (call.call_id, call.name, call.arguments) == ("toolu_1", "web_fetch", {"url": "https://x.test"})
    assert resp.raw_assistant_message["content"][1] == {
        "type": "tool_use", "id": "toolu_1", "name": "web_fetch", "input": {"url": "https://x.test"},
    }


@pytest.mark.parametrize(
    ("choice", "sent"),
    [("auto", {"type": "auto"}), ("required", {"type": "any"}), ("any", {"type": "any"}), ("none", None)],
)
def test_anthropic_tool_choice_mapping(choice, sent):
    capture: dict = {}
    AnthropicProvider(client=_anthropic_client(capture, [])).complete_with_tools(
        ProviderRequest(model="m", messages=[], tools=[], tool_choice=choice)
    )
    assert capture.get("tool_choice") == sent


def _openai_client(capture: dict, message, usage=SimpleNamespace(prompt_tokens=20, completion_tokens=9)):
    def create(**kwargs):
        capture.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=usage)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_openai_text_completion_and_missing_usage():
    capture: dict = {}
    provider = OpenAICompatibleProvider(client=_openai_client(capture, SimpleNamespace(content=None), usage=None))
    resp = provider.complete(ProviderRequest(model="gpt-x", system="sys", prompt="hello", max_tokens=9))
    assert capture["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]
    assert capture["max_tokens"] == 9
    assert (resp.text, resp.usage) == ("", Usage(0, 0))


def test_openai_tool_calls_parse_arguments_and_tolerate_bad_json():
    capture: dict = {}
    good = SimpleNamespace(id="c1", function=SimpleNamespace(name="web_search", arguments='{"q": "x"}'))
    bad = SimpleNamespace(id="c2", function=SimpleNamespace(name="web_search", arguments="{not json"))
    provider = OpenAICompatibleProvider(
        client=_openai_client(capture, SimpleNamespace(content=None, tool_calls=[good, bad]))
    )
    resp = provider.complete_with_tools(
        ProviderRequest(model="gpt-x", system="sys", messages=[{"role": "user", "content": "go"}], tools=[ToolSpec("t", "d")])
    )
    assert capture["messages"][0] == {"role": "system", "content": "sys"}  # prepended
    assert capture["tool_choice"] == "auto"
    assert [(c.call_id, c.arguments) for c in resp.tool_calls] == [("c1", {"q": "x"}), ("c2", {})]
    assert resp.raw_assistant_message["tool_calls"][0]["function"]["arguments"] == '{"q": "x"}'


def test_openai_does_not_double_prepend_the_system_message():
    capture: dict = {}
    provider = OpenAICompatibleProvider(client=_openai_client(capture, SimpleNamespace(content="ok", tool_calls=None)))
    msgs = [{"role": "system", "content": "mine"}, {"role": "user", "content": "go"}]
    provider.complete_with_tools(ProviderRequest(model="m", system="other", messages=msgs))
    assert capture["messages"] == msgs


def test_oauth_model_prefix_is_stripped_only_when_present():
    assert oauth_model_name("chatgpt-oauth:gpt-5") == "gpt-5"
    assert oauth_model_name("ChatGPT-OAuth:gpt-5") == "gpt-5"
    assert oauth_model_name("gpt-5") == "gpt-5"
    assert oauth_model_name("chatgpt-oauth:") == "chatgpt-oauth:"


# --- CLI providers --------------------------------------------------------------------


def _completed(stdout: str, returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess(args=["cli"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_claude_code_provider_parses_usage_and_uses_request_timeout():
    stdout = '{"result": "hi", "usage": {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 99}}'
    with mock.patch("subprocess.run", return_value=_completed(stdout)) as run:
        resp = ClaudeCodeProvider().complete(
            ProviderRequest(model="claude-code:haiku", system="s", prompt="p", timeout_seconds=7)
        )
    assert (resp.text, resp.usage) == ("hi", Usage(5, 2))  # cache tokens are not part of Usage
    assert run.call_args.kwargs["timeout"] == 7
    assert run.call_args.args[0][run.call_args.args[0].index("--model") + 1] == "haiku"


def test_claude_code_silent_timeout_hint_is_the_hosts():
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 3)

    with mock.patch("subprocess.run", boom):
        with pytest.raises(RuntimeError, match="no output at all — see my-host settings"):
            ClaudeCodeProvider(silent_timeout_hint="see my-host settings").complete(
                ProviderRequest(model="claude-code:sonnet", prompt="p", timeout_seconds=3)
            )


@pytest.mark.parametrize(
    ("provider", "model", "stdout", "usage"),
    [
        (
            CodexCliProvider(), "codex:gpt-5",
            '{"type": "item.completed", "item": {"type": "agent_message", "text": "pong"}}\n'
            '{"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3, "cached_input_tokens": 8}}',
            Usage(10, 3),
        ),
        (
            OpencodeCliProvider(), "opencode:openai/gpt-5",
            '{"type": "text", "part": {"text": "pong"}}\n'
            '{"type": "step_finish", "part": {"tokens": {"input": 40, "output": 7}}}',
            Usage(40, 7),
        ),
    ],
)
def test_codex_and_opencode_providers(provider, model, stdout, usage):
    with mock.patch("subprocess.run", return_value=_completed(stdout)):
        resp = provider.complete(ProviderRequest(model=model, system="s", prompt="p"))
    assert (resp.text, resp.usage, resp.model) == ("pong", usage, model)


@pytest.mark.parametrize("provider", [ClaudeCodeProvider(), CodexCliProvider(), OpencodeCliProvider()])
def test_cli_providers_refuse_native_tool_use(provider):
    assert provider.supports_native_tools is False
    with pytest.raises(ValueError, match=f"provider {provider.name!r} does not support native tool_use"):
        provider.complete_with_tools(ProviderRequest(model="m"))


def test_a_missing_cli_binary_is_an_actionable_runtime_error():
    with mock.patch("subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(RuntimeError, match="codex CLI not found on PATH"):
            CodexCliProvider().complete(ProviderRequest(model="codex:gpt-5", prompt="p"))


# --- env scrub, errors, pricing ------------------------------------------------------


def test_registered_env_vars_are_dropped_even_when_they_look_harmless():
    base = {"PATH": "/bin", "MY_HOST_DATA_DIR": "/d", "ANTHROPIC_API_KEY": "sk"}
    assert "MY_HOST_DATA_DIR" in scrubbed_env(base)
    drop_env_vars(["MY_HOST_DATA_DIR"])
    assert scrubbed_env(base) == {"PATH": "/bin"}
    assert scrubbed_env(base, keep=frozenset({"ANTHROPIC_API_KEY"}))["ANTHROPIC_API_KEY"] == "sk"


@pytest.mark.parametrize(
    "error",
    [type("E", (Exception,), {"status_code": 429})(), RuntimeError("Rate limit reached"),
     RuntimeError("insufficient_quota"), RuntimeError("Too Many Requests"), RuntimeError("Resource exhausted")],
)
def test_quota_errors_are_classified(error):
    assert is_quota_error(error)


def test_other_errors_are_not_quota_errors():
    assert not is_quota_error(RuntimeError("connection reset"))
    assert not is_quota_error(type("E", (Exception,), {"status_code": 500})())


def test_pricing_resolution_order():
    assert estimate_cost("claude-sonnet-4-20250514", 1_000_000, 0) == pytest.approx(3.0)  # exact
    assert estimate_cost("gpt-9-future", 1_000_000, 0) == pytest.approx(2.5)  # prefix
    assert estimate_cost("mystery", 0, 1_000_000) == pytest.approx(15.0)  # default
