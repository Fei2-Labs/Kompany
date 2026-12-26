# Kompany

Autonomous business operating system for solo founders.

## Multi-Provider LLM Support

Kompany supports multiple LLM providers out of the box. Any model tier (apex/primary/economy) can use any provider:

| Provider | Models | SDK |
|----------|--------|-----|
| **Anthropic** | Claude Opus, Sonnet, Haiku | Native `anthropic` SDK |
| **OpenAI** | GPT-4o, GPT-4.1, o3, o4-mini | `openai` SDK |
| **Google Gemini** | Gemini 2.5 Pro, 2.5/2.0 Flash | `openai` SDK (compatible) |
| **GLM (Zhipu AI)** | GLM-4 Plus, Air, Flash | `openai` SDK (compatible) |
| **Kimi (Moonshot)** | Moonshot v1, Kimi | `openai` SDK (compatible) |
| **Custom** | Any OpenAI-compatible endpoint | `openai` SDK |

### Configuration

Set provider API keys via environment variables:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."   # Default provider
export OPENAI_API_KEY="sk-..."
export GEMINI_API_KEY="..."
export GLM_API_KEY="..."
export KIMI_API_KEY="..."
```

Override model tiers in `kompany.yaml`:

```yaml
models:
  apex: "gpt-4o"
  primary: "gemini-2.5-flash"
  economy: "glm-4-flash"
```

Or use a custom OpenAI-compatible endpoint:

```bash
export CUSTOM_LLM_BASE_URL="https://my-endpoint.example.com/v1"
export CUSTOM_LLM_API_KEY="..."
```

Provider detection is automatic based on model name prefix (e.g. `gpt-` → OpenAI, `gemini-` → Gemini). Unknown models route to the custom endpoint if configured, otherwise Anthropic.

## MCP servers

`kompany-mcp` serves the tools over stdio (Claude Code and similar), unchanged.

`kompany-mcp-http` serves the read-only tools over Streamable HTTP at `/mcp` (for remote clients). It needs the
`mcp` extra:

```bash
KOMPANY_MCP_TOKEN=<at least 32 characters> KOMPANY_MCP_HOST=<bind address> KOMPANY_MCP_PORT=18736 kompany-mcp-http
```

Every request needs `Authorization: Bearer <KOMPANY_MCP_TOKEN>` (401 otherwise; failed attempts are rate-limited) and
the server refuses to start without a token. It offers only the read tools named in `READ_ONLY_TOOLS`
(`interfaces/mcp_http.py`); every other tool, including one added to the engine later, is refused until someone adds
it to that list on purpose. Calls are forwarded to the running engine: when the engine cannot be reached, the call
fails, and the service never opens the database itself. At start it compares its version with the engine's
(`GET /version`) and refuses to start, filing a system alert, when they differ or the engine cannot be reached, so
upgrade it together with the engine and restart only this service. Keep it on loopback or a private network. Run one
process only. Optional `KOMPANY_MCP_ALLOWED_HOSTS` limits the Host header.
