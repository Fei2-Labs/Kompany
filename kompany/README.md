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

`kompany-mcp-http` serves the same tools over Streamable HTTP at `/mcp` (for the MCP hub and ChatGPT). It needs the
`mcp` extra:

```bash
KOMPANY_MCP_TOKEN=<at least 32 characters> KOMPANY_MCP_HOST=<bind address> KOMPANY_MCP_PORT=18736 kompany-mcp-http
```

Every request needs `Authorization: Bearer <KOMPANY_MCP_TOKEN>` (401 otherwise; failed attempts are rate-limited) and
the server refuses to start without a token. It exposes every tool, including the ones that approve, spend, restore
backups or change credentials, so keep it on loopback or a private network and let the hub's tool allowlist decide
what a client may call. Run one process only. Optional `KOMPANY_MCP_ALLOWED_HOSTS` limits the Host header.

### Optional read-only founder secretary

The HTTP server can expose a separate Streamable HTTP endpoint at
`/mcp/secretary`. It is off by default. To enable it, set
`KOMPANY_MCP_SECRETARY_TOKEN` to a distinct, randomly generated secret of
at least 32 characters and `KOMPANY_MCP_SECRETARY_DB_PATH` to the absolute
path of the **same existing SQLite database used by the running company**.
On non-loopback binds, set `KOMPANY_MCP_SECRETARY_ALLOWED_HOSTS` to the
trusted Host values used by the secretary client or its proxy (the existing
MCP Host allowlist is used if set and no secretary list is provided).
Keep the endpoint on a private HTTPS connection and give the client only its
secretary credential. The admin endpoint and credential stay at `/mcp`.

The secretary can list projects, get a project's task statuses and blockers,
and list pending approval summaries. No raw task results, approval payloads,
or dispatch/approval/spending tools are exposed. A stored result flag is not
evidence that a task was delivered. The endpoint only opens the designated
database in SQLite read-only mode; it does not start or configure an engine.
For a WAL database, run on the same host with access to the live database and
its WAL/shared-memory files; do not point at a detached copy. Before relying
on it, compare an existing task ID with the CEO view and check that the client
sees exactly the three secretary tools. To disable it, remove both secretary
settings and restart the HTTP transport.
