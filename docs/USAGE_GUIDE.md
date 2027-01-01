# Kompany — Usage Guide

This guide covers everything you need to operate Kompany, from initializing your company to talking to the team through the CEO channel, running debates, and executing revenue projects.

## Table of Contents

1. [Installation](#installation)
2. [Configuration](#configuration)
3. [Initializing Your Company](#initializing-your-company)
4. [The CEO Channel](#the-ceo-channel)
5. [Understanding Directive Types](#understanding-directive-types)
6. [Checking Status](#checking-status)
7. [Working with Projects](#working-with-projects)
8. [Running Strategic Debates](#running-strategic-debates)
9. [Running Workflows](#running-workflows)
10. [Viewing the Ledger](#viewing-the-ledger)
11. [Executing Projects](#executing-projects)
12. [Execution: Model Source & Harness Sessions](#execution-model-source--harness-sessions)
13. [Running 24/7: The Kompany Daemon](#running-247-the-kompany-daemon)
14. [Operate from Your Phone](#operate-from-your-phone)
15. [Multiple Brands: Workspaces](#multiple-brands-workspaces)
16. [Tools & Actions](#tools--actions)
17. [Founder Profile & Rules](#founder-profile--rules)
18. [Self-Update: Governed Code Changes](#self-update-governed-code-changes)
19. [Channels: Talk to Your Company Anywhere](#channels-talk-to-your-company-anywhere)
20. [Anima: The Company's Persona](#anima-the-companys-persona)
21. [Using the REST API](#using-the-rest-api)
22. [Using the MCP Server](#using-the-mcp-server)
23. [Using the Python SDK](#using-the-python-sdk)
24. [Using with Claude Code](#using-with-claude-code)
25. [Cost Management](#cost-management)
26. [Agent Memory](#agent-memory)
27. [Best Practices](#best-practices)
28. [Troubleshooting](#troubleshooting)

---

## Installation

### Prerequisites

- Python 3.11 or higher
- An API key for at least one [supported LLM provider](../README.md#multi-provider-llm-support)

### Setup

```bash
git clone https://github.com/Fei2-Labs/Kompany.git
cd Kompany/kompany

# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate   # macOS/Linux
# .venv\Scripts\activate    # Windows

# Install the package
pip install -e .

# For REST API support
pip install -e ".[api]"

# For MCP server support
pip install -e ".[mcp]"

# For development (tests)
pip install -e ".[dev]"
```

### Set Your API Key

```bash
export ANTHROPIC_API_KEY=your-key-here
```

Or create a `.env` file in the `kompany/` directory:

```
ANTHROPIC_API_KEY=your-key-here
```

To use other providers, set their API keys as well:

```bash
export OPENAI_API_KEY=sk-...       # For GPT-4o, o3, etc.
export GEMINI_API_KEY=...          # For Gemini models
export GLM_API_KEY=...             # For GLM (Zhipu AI)
export KIMI_API_KEY=...            # For Moonshot/Kimi
```

**Zero-key option:** if you have a logged-in agent CLI installed, you don't need any API key — single-shot calls can shell out to the CLI's saved subscription auth. Point your model tiers at a CLI-provider model id in the YAML config:

```yaml
models:
  apex: claude-code:opus        # Claude Code CLI (Claude subscription)
  primary: codex:gpt-5          # Codex CLI (ChatGPT subscription)
  economy: opencode:openai/gpt-5-mini   # opencode CLI (provider/model passthrough)
```

Mixing is fine; any tier may also stay on a regular API model. Onboarding sets this up automatically when you pick a detected subscription as your model source.

### Verify Installation

```bash
kompany --help
```

You should see the available commands, including the core set: `init`, `directive`, `channel`, `status`, `projects`, `project`, `debate`, `ledger`, `execute`.

---

## Configuration

### Environment Variables

| Variable | Description | Required |
|---|---|---|
| `ANTHROPIC_API_KEY` | Anthropic API key | Yes (if using Claude models) |
| `OPENAI_API_KEY` | OpenAI API key | No |
| `GEMINI_API_KEY` | Google Gemini API key | No |
| `GLM_API_KEY` | Zhipu AI (GLM) API key | No |
| `KIMI_API_KEY` | Moonshot (Kimi) API key | No |
| `CUSTOM_LLM_API_KEY` | Custom endpoint API key | No |
| `CUSTOM_LLM_BASE_URL` | Custom OpenAI-compatible base URL | No |
| `KOMPANY_DB_PATH` | SQLite database path | No (defaults to `./kompany.db`) |
| `KOMPANY_CONFIG_PATH` | YAML config file path | No |
| `KOMPANY_CREDENTIAL_BROKER_ENDPOINT` | Customer-operated credential broker URL (HTTPS, or loopback HTTP) | No |
| `KOMPANY_CREDENTIAL_BROKER_TOKEN` | Broker bearer token; never exposed to agents | No |
| `KOMPANY_CREDENTIAL_BROKER_TIMEOUT_SECONDS` | Broker request timeout (1–60 seconds) | No (defaults to `10`) |

### Company Config (YAML)

You can optionally provide a YAML config file:

```yaml
company:
  name: "Your Company"
  capital: 50
  goal: "One-line company goal"
  time_horizon: "6 months"
  exclusions: "gambling, weapons"

# Override model tiers (optional)
models:
  apex: "claude-opus-4-20250514"
  primary: "claude-sonnet-4-20250514"
  economy: "claude-haiku-4-20250414"

# Custom OpenAI-compatible endpoint (optional)
custom_llm:
  base_url: "https://my-endpoint.example.com/v1"
  api_key: "my-key"
```

If no config file exists, use `kompany init` to set up your company interactively.

---

## Initializing Your Company

Before sending any directives, initialize your company:

```bash
kompany init --name "Acme SaaS" --capital 50 --goal "AI invoice reconciliation" --time-horizon "6 months" --exclusions "gambling, weapons"
```

| Option | Description | Default |
|---|---|---|
| `--name` | Company name | *(prompted)* |
| `--capital` | Starting capital in euros | *(prompted)* |
| `--goal` | One-line company goal | *(prompted)* |
| `--time-horizon` | Planning time horizon | *(prompted)* |
| `--exclusions` | Sectors or activities to exclude | *(prompted)* |

This creates the SQLite database, sets your starting capital, and records your company profile. If you omit any option, you'll be prompted interactively.

**What happens under the hood:**
- SQLite database is created with schema (ledger, projects, tasks, decisions, agent memory)
- Starting capital is recorded as an `income` entry in the ledger
- Company config is stored in the `company_config` table

---

## The CEO Channel

Every founder message goes into the **CEO channel** — the founder's conversation surface with the team, conducted by the CEO. The `directive` command opens or continues a channel session; in the web UI it is the `CHANNEL // CEO` thread above the directive bar. Send any natural-language instruction:

```bash
# Acquisition — triggers budget check + revenue project if needed
kompany directive "Buy a Mac Studio M4 128GB, budget €50"

# Strategic — CEO analyzes or triggers full debate
kompany directive "Should we pivot from B2C to B2B?"

# Operational — CEO delegates to the appropriate agent via KompanyEngine
kompany directive "Set up a CI/CD pipeline for the main repo"

# Informational — no AI cost, mechanical response
kompany directive "What's our current balance?"
```

### How the CEO routes each message

The CEO **auto-routes** every message into one of three modes:

- **execute** — clear intent → the directive is dispatched down the pipeline.
- **clarify** — ambiguous → the CEO asks you a follow-up question instead of guessing. Your reply continues the **same session** (grill-style requirements discovery), capped at 5 clarify turns so it can never loop forever. The conversation converges to a dispatch (or an answer).
- **answer** — a pure question (e.g. "我们现在余额多少？" / "what's our balance?") → the CEO replies only; no project is created and nothing is dispatched.

The exchange renders as a persistent conversation thread with full cost visibility (estimated cost up front, live cost while executing, final cost on the reply).

### The spend gate (gated GO)

Before an expensive or irreversible action runs, the channel pauses on a **spend gate**:

- `auto` / `ceo` approval tier **and** estimated cost at or under the founder threshold (default **$1**) → runs immediately, cost streams live.
- `master` tier **or** estimated cost **over** the threshold → the CEO posts a **preview turn** (plan + estimated cost) and pauses. **Nothing executes until you reply GO.** You can also abandon the gated session.

```bash
# Interactive mode answers clarify questions and GO/abandon prompts inline:
kompany directive "launch the paid campaign, budget €40" -i

# One-shot mode prints the clarify question or preview + a session id you can
# continue with --session:
kompany directive "set up the thing"          # → prints clarify + session id
kompany directive "the email one" --session <session-id>   # continues it
```

Gated sessions are parked decisions: they persist server-side and survive an engine restart, so a GO still works after the desktop app relaunches.

### Inspecting channel history

```bash
kompany channel sessions            # list sessions, newest first
kompany channel sessions --state clarifying
kompany channel show <session-id>   # full thread (founder + CEO turns)
```

**What happens under the hood:**

1. The message opens or continues a CEO-channel session (a closed session rejects further sends — start a new message).
2. The CEO agent classifies the message (type, route, estimated cost, agents needed, approval tier).
3. Route detection picks execute / clarify / answer; the autonomy gate + spend gate check the approval tier and cost.
4. For ACQUISITION: CFO checks budget → shortfall triggers revenue project creation
5. For STRATEGIC: CEO analysis or full multi-agent debate
6. For OPERATIONAL: CEO breaks into steps and delegates via KompanyEngine. CoS coordinates cross-functional issues.
7. For INFORMATIONAL: CFO responds mechanically (no LLM cost)
8. All AI costs are recorded in the ledger; cross-links (`approval_id` → INBOX, `project_id` → EPISODES) appear in the channel thread.
9. The CEO's reply is recorded as a turn with its cost.

---

## Understanding Directive Types

The CEO classifies every directive into one of four types:

### ACQUISITION

Triggered by: "Buy X", "Get X", "Hire X", "Purchase X"

The system **must deliver** what was requested. If the budget is insufficient, the CEO creates a revenue project with concrete revenue paths instead of downgrading the mission.

```bash
kompany directive "Hire a freelance designer for the landing page, budget €500"
```

### STRATEGIC

Triggered by: "Should we X?", "What's our approach to Y?", questions requiring analysis

For simple questions, the CEO provides analysis directly. For complex strategic questions, use the `debate` command for a full multi-agent debate.

```bash
kompany directive "Should we raise a Series A or extend runway through revenue?"
```

### OPERATIONAL

Triggered by: "Set up X", "Configure Y", "Deploy Z", "Create X"

The CEO breaks the directive into action steps and delegates to the appropriate agent via KompanyEngine. CoS coordinates cross-functional issues.

```bash
kompany directive "Set up monitoring and alerting for our production API"
```

### INFORMATIONAL

Triggered by: "What's our balance?", "Status", "How many projects?"

Queries the state directly. The CFO responds mechanically — **no AI cost**.

```bash
kompany directive "What's our total AI spending so far?"
```

---

## Checking Status

View the current state of your company:

```bash
kompany status
```

Output includes:
- Company name and goal
- Current balance
- Total income, expenses, and AI costs
- Number of active projects
- Per-project revenue targets (`project_targets` array in `--json`; each row counts only its own project's in-period, source-scoped revenue; `no per-project target` when none is configured)
- When per-project targets exist, the legacy company revenue-target line is labelled `Sales Revenue (company-wide)` so it is not read as a project's progress; the JSON keys `sales_revenue`, `revenue_target` and `revenue_progress_pct` stay unchanged.

---

## Working with Projects

### List All Projects

```bash
kompany projects
```

Shows project ID, name, type (revenue/operational/strategic), per-project revenue target progress (or `no per-project target`), funding-envelope balance, and task counts.

### View Project Details

```bash
kompany project abc12345
```

Shows full project details including:
- Revenue paths and plan
- Assigned agents
- Task breakdown and status
- Per-project revenue target (or `no per-project target`) and the separate funding envelope

### Per-Project Revenue Targets

Each project can have its own revenue target, separate from the company target and from the project's funding envelope. A project target counts only that project's `category = income` ledger rows in its inclusive period `[starts_at, deadline]`, net of refunds (a refund counts on its booking date), excluding founder capital (`approved_by = 'master'`), with explicit source include/exclude rules. Amounts are summed as booked in the company currency — no implicit FX conversion.

```bash
kompany target-project set proj_demo \
  --name "Example product sales" --owner "cfo" \
  --amount 1200 --currency EUR \
  --starts-at 2027-01-01 --deadline 2027-03-31 \
  --revenue-model net_income \
  --include-sources woocommerce,amazon --exclude-sources b2b_invoice
kompany target-project list
kompany target-project show proj_demo
kompany target-project show proj_demo --json
kompany target-project delete proj_demo
```

Rules:
- `--all-sources` includes every ledger source; `--include-sources` limits to those values; `--exclude-sources` removes values from the included set. Pass one of `--all-sources` / `--include-sources` explicitly. Rules are trimmed and lowercased and matched case-insensitively against ledger sources.
- Keep project scopes separate: a new-product target should include only its explicit source (for example `--include-sources product_sales`), so channel sources (`woocommerce`, `amazon`, `b2b_invoice`) never count into it; a shop target includes `woocommerce,amazon` and excludes `b2b_invoice`.
- `--currency` is required and must match the company currency.
- Date-only bounds cover the whole day (start `00:00:00`, deadline `23:59:59` UTC); full ISO datetimes are also accepted.
- Storage is `company_config` row `project_targets.<project_id>`; an absent row means `no_project_target`, so existing databases need no migration.
- `kompany target show`, `CompanyTargets`, and existing status keys are unchanged.
- Writes are audit-logged (`project_target.set` / `project_target.deleted`).

---

## Running Strategic Debates

For complex strategic questions, run a full multi-agent debate:

```bash
kompany debate "Should we build SSO or focus on self-serve onboarding?"
```

### Debate Protocol

The debate follows a structured multi-round protocol:

**Round 1 — Independent Positions**
Each agent argues from their domain without seeing other positions. Output includes domain-specific analysis, a recommendation, and confidence level.

**Round 2 — Rebuttal & Challenge**
Each agent sees all Round 1 positions. They must acknowledge valid points, challenge disagreements, and update their position if warranted.

**Round 3 — Convergence** *(3-round mode only)*
Agents move toward consensus. They state concessions and any non-negotiable hard lines. Skipped in 2-round mode (solo/pre-seed stages).

**CoS Synthesis**
The Chief of Staff produces a structured CEO brief: consensus position, key tensions, recommended option, risk flags, and the decision required.

**CEO Decision**
The CEO reviews everything and makes the final call: decision, rationale, tradeoffs, overrides, next steps, confidence score, and reversibility assessment.

### Stage-Based Configuration

| Stage | Agents | Rounds | Max Cost |
|---|---|---|---|
| Solo | CEO, CTO, CPO, CFO, CoS | 2 | ~$0.50 |
| Pre-seed | CEO, CTO, CPO, CoS, CV (Brand visuals & visual direction) | 2 | ~$0.75 |
| Seed | CEO, CTO, CPO, CMO, CRO, CoS, CV (Brand visuals & visual direction) | 3 | ~$1.50 |
| Series A | All 11 agents | 3 | ~$2.00 |

---

## Running Workflows

A workflow is a YAML-declared sequence of agent steps (`kompany/src/kompany/workflows/*.yaml`): each step names the C-suite role that runs it, its prompt, an LLM cost estimate and an autonomy tier. The engine sums the estimates BEFORE running so you see the price first, executes the steps in order feeding each output into the next prompt, and books every LLM call in the ledger as it goes. Core ships three reference workflows; plugins can add more.

Ten-minute path, from a freshly initialized company:

```bash
# 1. What is available, and what does each cost?
kompany workflows list

# 2. Inputs, steps, tiers, estimate and a copy-pasteable run command
kompany workflows show idea-validation

# 3. Preview: resolved inputs + every rendered prompt, $0.00 spent
kompany workflows run idea-validation \
  --json-inputs '{"idea": "Weekly meal-prep kits for night-shift nurses in Stockholm"}' --dry-run

# 4. Run it for real (three LLM calls, about $1.20 estimated)
kompany workflows run idea-validation \
  --json-inputs '{"idea": "Weekly meal-prep kits for night-shift nurses in Stockholm"}'
```

Every workflow declares its inputs. `show` lists them with `required`, an auto-fill `source` and an `example`. A run whose required inputs are missing fails before any LLM call and prints the example `--json-inputs` payload — you never pay for a prompt containing a literal `{idea}`.

### The three reference workflows

**`idea-validation`** — CV probes demand, CPO drafts a one-pager, CEO calls GO / NO-GO / TEST. One required input: `idea`.

```bash
kompany workflows run idea-validation --json-inputs '{"idea": "Weekly meal-prep kits for night-shift nurses in Stockholm"}'
```

**`weekly-exec-review`** — CFO reads burn, CRO reads revenue, CoS surfaces the tension, CEO sets next week's priorities. All seven metrics auto-fill from company state, so it runs with no inputs at all:

```bash
kompany workflows run weekly-exec-review --dry-run   # see the numbers the agents will get
kompany workflows run weekly-exec-review
```

| Input | Auto-filled from |
|---|---|
| `budget_remaining_usd` | ledger balance |
| `spend_last_7d_usd` | ledger expenses in the last 7 days |
| `revenue_last_7d_usd` | ledger income in the last 7 days (founder deposits excluded) |
| `new_customers_last_7d` | not tracked yet — `0`, and the CRO prompt says so |
| `revenue_target_usd`, `customer_target`, `deadline` | company targets from onboarding (`agreed` if present, else founder) |

Pass any of them in `--json-inputs` to override the engine's value. A fresh company with no targets still runs: the CFO and CRO are told which values are `0` / `not set` and instructed to say so rather than invent numbers.

**`landing-page-launch`** — CPO defines the ICP, CMO writes copy, CTO plans the deploy, CFO sizes 90 days of cost, CEO authorizes ship. One required input: `product`.

```bash
kompany workflows run landing-page-launch --json-inputs '{"product": "Invoice reconciliation for Shopify stores, done by AI overnight"}'
```

The last step (`ship_authorization`) is `autonomy_tier: approval`. The run stops there with `status: paused` and files a `workflow_step` card in your inbox carrying the launch packet, the CEO's prompt preview and the step's cost estimate. Approve the card (`kompany inbox` to see it, then approve it in the web inbox; see [Who approves](#who-approves) for the command line and the API) and the run resumes at that step; reject it and the run stops with a `workflow.cancelled` audit row. The four steps before the gate are never re-run.

### Where the cost lands

Each step is a normal agent call, so its cost appears in `kompany ledger` as an `AI: ...` expense tagged `workflow.<workflow_id>.<step_id>`. The run result reports `estimated_cost_usd` (preview) next to `total_cost_usd` (what was actually booked). Dry runs book nothing and write no audit row.

The same operations exist on every surface: REST `GET /workflows` + `POST /workflows/{id}/run` (`dry_run: true`), MCP `kompany_workflows_list` + `kompany_workflow_run` (`dry_run`), SDK `k.workflows_list()` + `k.run_workflow(id, inputs, dry_run=True)`.

### Scheduled workflows

The daemon can run a workflow on a cron schedule, so a recurring workflow needs no external cron calling `kompany workflows run`. Declare the schedules at the top level of `config.yaml`:

```yaml
scheduled_workflows:
  - id: x-ops-daily              # optional, recommended: a stable name for this schedule
    workflow_id: x-ops-self-update
    cron: "0 6 * * *"            # minute hour day-of-month month day-of-week
    timezone: Europe/Stockholm   # required, IANA time zone name
    inputs:                      # optional, same as --json-inputs; the same on every run
      account_a_project: <project-a-id>
      account_b_project: <project-b-id>
    occurrence_inputs:           # optional, filled in for each due time
      today: date                # the due time's date, YYYY-MM-DD, in `timezone`
    # project_id: <id>           # optional, same as --project-id
    catch_up_minutes: 1440       # optional, default 1440 (one day)
    enabled: true                # optional, default true
```

Then restart the daemon (config is read at boot) and check what it will do:

```bash
kompany workflows schedules          # validity, next run, last runs; never starts a run
kompany workflows schedules --json
```

How it behaves:

- **Cron syntax.** Five fields with `*`, numbers, ranges (`1-5`), lists (`1,15`) and steps (`*/15`). Day-of-week 0 and 7 are Sunday. Names (`MON`) and macros (`@daily`) are not supported. When both day-of-month and day-of-week are set, either one matching is enough, as in classic cron; a field that starts with `*` (also `*/2`) counts as not set.
- **When it fires.** On each tick (every 5 minutes) the latest due time of each schedule starts, if it has not started yet. A tick never lands exactly on 06:00; the 06:03 tick starts the 06:00 run. A schedule starts at most once per tick, so a cron finer than the tick interval runs once per tick.
- **Never twice.** Each due time is claimed in the database before the run starts. A restarted daemon, a later tick or a second Kompany process on the same data directory sees the claim and does nothing. A run that crashes is not retried; the next due time is the next chance.
- **A new or edited schedule waits.** Adding an entry, or changing its `cron` or `timezone`, never fires at once; it waits for its next due time.
- **Downtime.** When the daemon was down, only the latest missed due time is considered, never one run per missed day. It runs on the first tick back if it is at most `catch_up_minutes` old; otherwise it is recorded as skipped. `catch_up_minutes: 0` means "skip what was missed while down" (normal tick lateness still runs).
- **Daylight saving.** Times are wall-clock times in `timezone`. In spring, a time inside the skipped hour (02:30 in Stockholm) runs once at 03:00. In autumn, a time inside the repeated hour runs once, on the first pass. Schedules whose hour field is `*` (every N minutes, hourly) follow elapsed time: they skip the missing hour and run in both passes of the repeated one.
- **Overlap.** If the previous run of the same schedule is still running, paused on an approval card you have not answered (including a revised card or a later gate), or resuming after you approved it, the next due time is recorded as skipped (`skipped_overlap`) instead of stacking up a second run.
- **Never blocks the daemon.** Runs execute in the background: a slow or failing workflow does not delay task execution or other schedules. At most two scheduled runs execute at once; a third due schedule starts on a later tick. A running scheduled run counts as a `workflow_run` active operation, so `kompany runtime drain` reports `ready_for_restart` only after it finishes or pauses.
- **Same rules as a manual run.** A scheduled run is exactly `kompany workflows run`: approval-tier steps pause the run and file an inbox card, every LLM call is booked in the ledger, and permission gates apply. `daemon_auto_execute: false` and `kompany suspend` stop scheduled runs too. Inputs must be plain data (strings, numbers, booleans, lists, maps); they are substituted into prompts as text and never run as commands or templates.
- **Bad entries are reported, not fatal.** An entry with an unknown key, a bad cron, an unknown time zone or workflow, inputs that are not plain data or that the workflow does not declare, or a duplicate `id` shows in `kompany workflows schedules` and as a `scheduled_workflow_invalid:<schedule>:<reason>` tick action, and is logged once. The other schedules and the tick keep running.
- **Values that change per run.** `inputs` are fixed text, the same on every run. A workflow that needs the date of the run, such as `x-ops-self-update` (`today`), gets it from `occurrence_inputs`, which maps an input name to a kind. The only kind is `date`: the local date of the due time in the schedule's `timezone`, as `YYYY-MM-DD`. It is the date of the due time, not of the moment the run starts, so a run that starts after midnight, or a catch-up after downtime, gets the date it was due. A run resumed from an approval card keeps the same value. There is no template language and nothing is guessed from an input's name. A name in both `inputs` and `occurrence_inputs`, an unknown kind, or (for workflows that declare their inputs) an undeclared name makes the entry invalid. `kompany workflows schedules` shows the occurrence inputs and their values for the next run.
- **Run records.** Every `workflow.*` audit row of a scheduled run, its result and its approval card carry `trigger: {type: schedule, schedule_id, occurrence, cron, timezone, occurrence_inputs}`, also after the card resumes the run. The `scheduled_workflow_runs` table keeps one row per due time with its status (`running`, `completed`, `no_data`, `failed`, `paused`, `skipped_missed`, `skipped_overlap`, `abandoned`) and the `run_id`. `no_data` means the workflow found nothing to work on and stopped before its next step; the row's detail holds the reason.

Without an `id`, a schedule's identity is derived from its workflow, project, cron, time zone, inputs and occurrence inputs, so editing any of them starts a new schedule history. Set `id` to keep one history across edits.

---

## Viewing the Ledger

See all financial transactions including AI costs:

```bash
kompany ledger
kompany ledger --limit 25
```

Each entry shows: timestamp, amount, balance after, description, and category.

Categories:
- `income` — Funds added to the company
- `expense` — Purchases, payments
- `ai_cost` — LLM API calls (automatically tracked)
- `allocation` — Funds reserved for projects
- `refund` — Returned funds
- `founder_advance` — Money the founder paid privately; the rows add up to what the company owes the founder (a negative row is a repayment made with `kompany repay-founder`). Not income

Amounts on the ledger are whole cents. A date more than one day ahead is refused (`--occurred-at`), also for `revenue` and `paid-expense`.

### Paid expenses

An expense that is already paid is booked with `kompany paid-expense <project> <amount> "<what>" --receipt <id>`, plus `--by-founder` when the founder paid privately. It needs a founder approval, may take the envelope and the balance below zero, and cannot be approved through MCP, the SDK or automatic approval.

One receipt is booked only once, on any project. `--receipt` drops a leading `paid:`, and a receipt booked under an old `paid:paid:` key still counts. A receipt can be booked again only after its booking was reversed to zero; the new row points at the reversed one (`rebooks_id`).

### Reversing a ledger row

A row booked by mistake, or an estimate that a real receipt replaces, is reversed with `kompany reverse` and a founder approval:

```bash
kompany reverse <ledger_id> [amount] --reason "<why>" [--replaced-by <receipt> ...]
```

The original row stays; a reversal row of the opposite sign, the same category and project, points at it. Without `amount`, everything still open is reversed. Several reversals of one row add up to at most the original amount, and cards still waiting for approval count. A reversal is never reversed itself.

Receipts named with `--replaced-by` must already be booked, on any project, with `paid-expense`, and must stand on their own; repeat the option for several. One receipt can be booked again only after its booking was reversed to zero, and the new row points at the reversed one.

An expense the founder paid is reversed together with the debt for it, by the same amount; the debt never falls below 0. A reversal counts in the month of the row it reverses. The founder report and the diary list it on its own booking date.

If an approval books nothing, the approval ends in an error with the reason, and the card goes back to the inbox.

### Paying the founder back

Cash paid back to the founder is booked with:

```bash
kompany repay-founder <amount> --reference <bank transfer reference> [--occurred-at <iso time>]
```

It files a founder approval; when approved, a negative `founder_advance` row without a project lowers both the company balance and the debt, and never touches a project envelope. It is never more than the open debt; repayments still waiting for approval count. One reference is booked only once; spaces around it, letter case and a leading `repay:` are ignored. The amount must be in whole cents, and `--occurred-at` more than one day ahead is refused.

---

## Executing Projects

Once a revenue project is created, execute its tasks autonomously:

```bash
kompany execute abc12345
```

The `ProjectRunner` handles execution:

1. Decomposes the project into tasks based on the plan
2. Assigns each task to the appropriate subagent:
   - **Analyst** — Financial modeling, ROI analysis
   - **Builder** — Code generation, prototyping
   - **Procurement** — Vendor research, price comparison
   - **Researcher** — Market research, data gathering
   - **Writer** — Content creation, copywriting
3. Runs tasks and tracks AI cost per task
4. Updates project status and reports results

---

## Execution: Model Source & Harness Sessions

Tasks don't have to be single LLM calls. When you configure a **model source**, every project task runs as a real multi-turn agentic session — tools, file edits, a persistent per-project workspace — executed via the Claude Code CLI, the Codex CLI, or opencode, depending on the source you pick. You choose where the work runs and how it's billed; the engine derives the rest.

### Choosing a Model Source

| Source kind | How tasks execute | Billing |
|---|---|---|
| `custom_api` | via the opencode CLI with your API key | `api` — real per-token expense |
| `claude_subscription` | via the Claude Code CLI on your Claude subscription | `subscription` — monthly fee |
| `openai_subscription` | via the Codex CLI on your OpenAI subscription | `subscription` — monthly fee |

Configure it on any surface:

- **Settings page** (web UI / desktop app) — the `MODEL SOURCE` section probes your installed CLIs, lets you pick a source (and a monthly fee for subscriptions), and shows a plain-language summary of how work will run.
- **Onboarding** — interactive onboarding auto-detects installed agent CLIs (`claude`, `codex`, `opencode`) and offers detected subscriptions as options. Both subscription picks are fully zero-key: the Claude subscription routes single-shot calls through the `claude` CLI (`claude-code:*` model ids), and the OpenAI subscription routes them through the `codex` CLI (model tiers set to `codex:gpt-5`) — task execution rides the same CLI. The default stays the API-key path; nothing changes unless you opt in.
- **CLI:**

  ```bash
  kompany model-source show                                       # active source (or "not configured")
  kompany model-source set --kind claude_subscription --monthly-fee 20
  kompany model-source set --kind custom_api
  kompany model-source set --clear                                # back to legacy per-token billing
  kompany model-source detect                                     # probe PATH for claude / codex / opencode
  ```

- **REST:** `GET /settings/model-source`, `PUT /settings/model-source` (body: `kind`, optional `billing_mode` / `monthly_fee_usd` / `price_overrides`; `kind: null` clears), `GET /settings/detect-clis`.
- **MCP:** `kompany_model_source_show`, `kompany_model_source_set` (pass `clear: true` to remove), `kompany_detect_clis`.
- **SDK:** `k.model_source()`, `k.set_model_source({...})` (`None` clears), `k.detect_clis()`.

The serialized source always includes a read-only `execution_summary` describing how work runs. There is deliberately no input for picking the execution loop — it follows from the source kind.

### Billing Modes

- **`api`** (default for `custom_api`) — every call books real per-token cost to the ledger, exactly like single-shot calls. Use `price_overrides` (per-model `[input_usd, output_usd]` per million tokens) to fill or override pricing for private deployments.
- **`subscription`** (default for the subscription kinds; `monthly_fee_usd` required) — the monthly fee is your real expense, booked to the ledger once per calendar month (idempotent — restarts and repeated heartbeats never double-book it). Per-call real cost is 0: individual sessions never touch the balance. Each session still records its tokens plus an API-equivalent **shadow value** (surfaced in `llm.spend` events with `shadow: true` and kept in the shadow-cost record) so you and the team keep quota awareness and can judge whether the subscription pays for itself.

You can override the default pairing — e.g. run a `claude_subscription` source with `billing_mode=api` during a pay-as-you-go trial month.

### Per-Task Budget Caps

At project decomposition the CEO assigns each task a budget cap and a turn cap:

- Default: **$2.00** per task. The CEO may assign up to the **$5.00** ceiling for genuinely complex work — never more (clamped when the task is written). Default turn cap: 30.
- **Research tasks floor at $5.00.** A task assigned to the `researcher` agent is written with at least that cap, whatever the CEO proposed — research fans out across many sources, and in practice these were the tasks that parked for approval over a few cents. The floor only ever raises a cap, and never lifts one past the $5.00 ceiling.
- A founder-approved budget increase (see below) can raise a task's cap **past the CEO ceiling** — your approval is authoritative and is never re-clamped at execution time.
- The project's budget envelope is the hard outer cap: a task never spends more than the envelope's remaining balance, and an exhausted envelope parks tasks instead of running them.

### The Approval Inbox During Sessions

Three kinds of cards land in the INBOX from harness execution:

- **`harness_permission` — a session asks to use a side-effecting tool.** The session pauses on the tool call and waits about 120 seconds for your decision. Approve within the window → the tool call proceeds mid-run. Reject → the tool is denied (with your reason) and the task classifies as blocked, listing the denied tools. No decision in time → the tool is denied for now, but **the request stays in your inbox**: approve it later and the task's next run redeems the approval instantly. Approvals are one-shot — each covers exactly one ask; a later identical ask files a fresh request.
- **`project_envelope_topup` — the project's budget envelope is exhausted.** Tasks are parked (never refused) and one top-up card per project shows the suggested amount. Approving actually moves money: the envelope is funded from unallocated treasury and parked tasks run on the project's next execution. If the treasury can't cover it yet, the approval stands — it retries once funds free up. Rejecting parks the project with explicit next steps.
- **`harness_budget_increase` — a session hit its per-task cap.** The run pauses (the session is saved) and the card shows the cap, the amount spent, and the proposed increase. Approving raises the task's cap for real — re-run the project and the session continues from where it stopped. The payload slots `approved_top_up_usd` / `approved_increase_usd` are honored ahead of the suggested amounts — the hook for founder-edited amounts in a future inbox UI.

### Who approves

Every approval records who really approved it. The card keeps the entrance in `resolved_by` and the pages show a readable label; nothing falls back to the founder.

| Entrance | Approve a card | GO for a waiting session | Loosen a tool policy | Recorded as |
|---|---|---|---|---|
| Dashboard or desktop app, logged in (login cookie) | yes | yes | yes | `dashboard` |
| Telegram, from a chat in `telegram_allowed_chat_ids` | no cards | yes | no | `telegram` |
| Command line with `--as <role> --owner-words-file <file>` | yes | yes | yes | the role, "for the founder (verbal, unsigned)" |
| Command line without them | no | no | no | refused |
| REST with `Authorization: Bearer` or `?token=` | no | no | no | refused |
| MCP (stdio, `/mcp/tool`, remote commands) and the Python SDK | no | no | no | refused |
| Local browser, no dashboard token set | only `system_alert`, `glossary_review`, `directive_execution`, `delivery_approval`, `override`, `project_create` with budget 0 | no | no | `dashboard-local`, "approved locally without login" |

Rejecting, tightening a policy and reading stay open to every entrance. On `POST /remote/command`, a `telegram` source is only what the caller claims (chat ids are not secrets); the audit row marks it with `source_verified: false`, while a `mobile` source is checked with the mobile token. The automatic approvers keep their own cards: the auto-approve policy approves only tool actions, the system resolves only system alerts. Refusals write an `approval.refused` audit row and leave the card as it was.

The command line form is a record, not proof: `--as cfo --owner-words-file words.txt` stores the role and the founder's words with the card, marked as a verbal authorization that is not signed. The same holds for policy loosening (`kompany set-tool-policy ... --as ...`), which also notifies the founder; `kompany tool-policy-loosened` lists such loosenings and `kompany tool-policy-undo <role> <tool>` puts one back. GO for a waiting session from `kompany directive` works the same way. The check that refuses the approval's own words for a start or release catches only an exact repeat of those words; it is a record, not a security boundary.

Without a dashboard token there is no login. A browser on the same machine (loopback address, no forwarding headers, Host `127.0.0.1`, `localhost` or `[::1]`, Origin equal to the engine's own address or the desktop app) may approve only the card types above; any other card says why it waits and how to set up a login: create a token of at least 32 characters, put `web_dashboard_token: <token>` in `config.yaml` in the engine's data folder (readable only by your user), or run `kompany credential-set web_dashboard_token` for that data folder (it asks for the value without showing it); restart the engine or the app; log in once with the token. Where the token is read from, strongest first: the `WEB_DASHBOARD_TOKEN` environment variable, then the vault, then `web_dashboard_token` in `config.yaml`. The engine, the start check, `kompany-mcp` and `kompany-mcp-http` all use this order. When `config.yaml` holds a different token than the one in use, the start says which source counts and that the file entry is ignored and should be removed; it also warns when `config.yaml` holds the token and other users can read it (`chmod 600`). Executing an approved packet, releasing a delivery, GO for a waiting session and loosening a policy need the login too. Once an engine has had a token, losing it does not turn local approval back on. Direct directives and project execution start work without an approval card, with or without a login. A workspace that is created or switched to on this machine (`kompany workspace create` or `switch`, the dashboard, `POST /workspaces`, `POST /workspaces/switch`, MCP `kompany_workspace_switch`, the SDK) gets a note in its data folder (`.local-approval-needs-login`), and in the folder its `config.yaml` redirects to with `data_dir`: in that workspace nothing can be approved without a login until a dashboard login is set up there, and the card says how. This also applies when you switch back to the first workspace. Beyond that, a login anywhere on this computer counts for every workspace: if any registered workspace has a login set or a note that one was seen, or the start settings contain `WEB_DASHBOARD_TOKEN`, every registered workspace needs a login for approvals (remembered in `.kompany-login-seen.json` next to the workspace list, without a token). A workspace whose folder is missing or whose database cannot be read counts as unknown and also turns approvals without a login off, until you mount it, set a login, or remove it from the list; so does a workspace list that cannot be read. The refusal names the reason and the command that sets a login in this workspace. A computer where no login was ever set keeps the local approval described here; `kompany doctor` shows which workspaces need a login and which could not be checked. A 0.1.40 program running in another workspace does not know these notes. Connecting Telegram again with the same bot and the same chat list needs no login; it writes no setting, only an audit row.

**Login, chat and vault settings** (`web_dashboard_token`, `mobile_remote_token`, `telegram_bot_token`, `telegram_chat_id`, `telegram_allowed_chat_ids` and the vault key) change only through the dashboard login, the command line (`kompany credential-set`, `credential-delete`, `credential-rotate-key`) or the Python SDK. The first dashboard login is set up in the terminal or in `config.yaml`, as described above: while no login is configured, `POST /credentials`, `DELETE /credentials/{name}`, `POST /credentials/rotate-key` and a changed chat list or a changed bot in `POST /integrations/telegram/connect` are refused, also for a browser on the same machine and also when a token was set before and is missing now. Token callers (`Authorization: Bearer` or `?token=`), MCP and Telegram are always refused for these settings; log in to the dashboard or use the terminal. Other credentials work as before. The check runs where the value is written; a change that fails inside its write transaction is rolled back, also in the running settings. Every refusal and every change writes an audit row with the setting's name and the entrance, never a value; when the database cannot be written at that moment (for example during a failed restore), the refusal still stands and only the log records it.

**Restoring a backup** is done with `kompany restore <backup id>` while Kompany is stopped, or from the logged-in dashboard (Linux), which first puts the engine into a maintenance state (new requests get 503 until the restart). It waits up to 30 seconds for running agent work and requests together; after that it is refused with the reason, the work goes on and is not started a second time, and the refused restore never runs later. From 0.1.41 the Python SDK can no longer restore a backup: `Kompany().restore_backup` raises at once, touches no file and names `kompany restore`, to be run after every Kompany program is stopped. MCP refuses as well. Only the command line works for a damaged live database and for the rescues `--after-failed-restore` and `--keep-current`; the logged-in dashboard restores a healthy database on Linux. The command copies `kompany.db`, `-wal` and `-shm` as they are into `backups/raw-<time>/` first (folder 0700, files 0600, a `manifest.json` with SHA-256 values; never removed automatically, shown by `kompany doctor` with the space they take, not listed among the backups and not exported). Only then does anything open the database: the restore holds it alone, makes the automatic backup and checks it, writes the mark `.kompany-restore-pending.json`, asks another process whether its lock still holds (the lock check stops the restore when the answer is unclear or takes longer than 10 seconds), writes the backup into the same database file in one transaction, checks it again from outside, runs a checkpoint, verifies the result and only then removes the mark and releases the lock. While the lock is held, the program refuses to open the database files in any other way, because that would drop the lock. If a restore is cut off, every start of Kompany checks the mark before it opens the database; if the check fails, Kompany does not start and names `kompany restore <automatic backup> --after-failed-restore`, which first keeps the database as it is now (a checked backup listed as "unverified state after a restore", or its files in `backups/corrupt-<time>/` when it fails its check) and then writes the automatic backup back. If the restore was written and only row counts changed since, `kompany restore --keep-current` keeps the database as it is instead. Both need a person at an interactive terminal. Do not go back to 0.1.40 while the mark exists. If the live database fails SQLite's check, the restore stops unless a person at a terminal types the confirmation sentence it shows; a wrong key whose stored credentials do not open is a plain refusal before anything is written, and a rescue over it keeps its raw files in `backups/corrupt-<time>/` instead. A broken file header is refused. When some stored credentials do not open and at least one does, start, rescue and `--keep-current` work: the names are in the answer, the audit log and `kompany doctor`, only the features that use them report an error, and `kompany credential-set <name>` sets them again. On macOS and Windows every restore is refused for now, the command line included, until it has been verified there ("not verified"). On macOS the 0.1.41 limits stay in 0.1.42: all restores (the panel, `kompany restore` and both rescue options), every vault key rotation (`kompany vault rotate-key`) and an import into a folder that already has a database are refused until they have been verified there; export and an import into a new folder are not blocked. The way out on a Mac is: export first, then import into a new folder. Before upgrading Kompany on the MacBook, stop Kompany and copy the whole data folder (only its owner can read it), because 0.1.42 has not been run on macOS and the limits stay. After a restore, the running Kompany approves nothing and changes no protected setting, and nothing leaves the machine until it is restarted: model providers, Telegram, e-mail (sending and fetching), webhooks, the agents' web, browser and shell tools, agent MCP servers, agent programs, extensions, remote backup, self-update and the update check. Settings that count at once after a restore are planned for a later version.

**Restoring a backup** replaces these settings too, so it follows the same rule: `kompany restore` and the logged-in dashboard restore; the Python SDK (`Kompany().restore_backup`) and MCP refuse with a text that names the command, and every other entrance is refused as before, whether the backup differs or not. After a restore, restart Kompany (the engine or the app): until then the running engine keeps every setting it had before, and takes nothing from the restored vault, not even into a setting that was empty. That covers the dashboard token, the Telegram bot and chat ids, the mobile token and the provider keys: after restoring into a fresh install, the provider key stays empty and LLM calls fail until the restart. The answer of the restore says so. A restore keeps the note that a dashboard token was set. Within one process and one data folder, changes of these settings and restores run one after the other, also through different engine objects (for example two SDK objects); an engine object opened before a restore refuses such changes and restores afterwards ("a backup was restored meanwhile"; open it again). In the thread that runs the restore, opening an engine for the folder, such a change and a second restore are refused at once until it has finished. One data folder means one directory, also under another spelling such as a link or a different case on a case-insensitive file system. A restore succeeds completely or leaves your data as it was. It first holds the data folder against other programs: every Kompany process (the engine, the desktop app, `kompany` commands, MCP servers and the remote MCP service `kompany-mcp-http`) holds a shared lock on `.kompany.lock` in the data folder from its start until it ends, and a restore is refused while another one holds it, naming the programs it can find ("another program uses this data folder ... stop it and retry. Nothing was changed"). So `kompany restore` needs the engine and the desktop app stopped, and a restore from the dashboard runs inside the engine and is refused while `kompany-mcp-http` or another Kompany program runs: stop it first. Programs that do not know this lock file (an older Kompany, the `sqlite3` shell) are found in two more ways: the restore takes SQLite's exclusive lock on the database (refused while any other program has it open) and keeps it until the restored content is in place, and it looks at the list of processes (`/proc`). Where some processes cannot be read, the restore goes on, because SQLite's lock alone keeps other writers out, and the answer and the log say that other programs could not be checked and should be stopped. A program that starts during a restore waits up to 60 seconds and then reads everything anew, or stops with a plain error; a program that tries to write meanwhile writes into the restored content or gets an error, never a write that then vanishes. In the same process, the restore waits up to 30 seconds for writes that are half way (without blocking them) and then holds every connection, so a write is never cut in two; it lands completely before or completely after the restore. Then the snapshot is copied into `.kompany-restore/` in the data folder (readable only by your user), checked (its recorded digest and SQLite's integrity check) and brought to the current schema; up to here nothing has changed. Then an automatic backup of the live database is made (with its audit row), the note that a dashboard token was set and the `backup.restored` audit row are written into the copy, and SQLite's online backup writes the copy into the live database in one transaction. A failure after the automatic backup says that your data is unchanged and that an additional backup was made. Once the transaction is committed the answer is "restored"; a step that fails after it is reported in the same answer ("restored; restart Kompany; this step failed: ..."). The live `backup.restored` event is sent only then. A leftover copy (`kompany.db.restore-*`) of a cut-off restore is removed at the next start. A snapshot with a non-empty `-wal` file next to it is refused. A busy database is a plain refusal (409 in the API). Where file locks do not work (Windows, some network drives, or a lock file that cannot be opened), the log, `kompany doctor` and the restore answer say so. `kompany import --force` is not covered by this; stop the engine before an import. A backup or bundle whose stored credentials would not open is refused before it is written, by `kompany restore`, the dashboard restore, `kompany import` and the remote restore. Every stored credential is decrypted with the key that will be used afterwards (for an import: `KOMPANY_VAULT_KEY`, else the key in the bundle, else the folder's own); a backup without stored credentials is compared by the key fingerprint recorded with it (an HMAC, never the key). The answer says which case it is: made under another key (none opens: put that key in place, start Kompany and restore again), damaged or mixed (some do not open; their names are given, never their values: use another backup), or an empty vault recorded under another key. A refused restore leaves your data unchanged and notes the refusal in the audit log; a refused import changes nothing. An import that brings another key than the folder's own is refused when the folder has stored credentials or backups, because they would become unreadable; into an empty folder (a new computer whose engine has started once) the bundle's key is taken. Backups made before 0.1.41 have no fingerprint; for them only the decrypt test is made.

**Rotating the vault key** is done only on the command line with every Kompany program stopped: `kompany vault rotate-key` (Kompany makes the new key and shows only its id; `--ask`, `--from-stdin` or `--from-file <0600 file>` give your own; `--save-new-key-to <file>` keeps a 0600 copy of a key Kompany makes). The database records the fingerprint of the key it uses, and every key that was ever live stays in the key ring `.vault-keyring.json` (0600) in the data folder; `.vault-master.key` is a copy of the current key that 0.1.40 can read. At every start the data decides which key is used. If a rotation is cut off, the next start finishes or settles it. `kompany vault status` shows the keys (ids only) and `kompany vault repair` connects a lost or broken key ring again; both work when the engine cannot start. The dashboard, the API, the SDK and MCP do not rotate and name the command; `kompany credential-rotate-key` only points to it. A key given on the command line or in the environment is never taken. On macOS every vault key rotation in 0.1.41 and 0.1.42 is refused until it has been verified there (export first, then import into a new folder).

Starting an approved packet and releasing a delivery are separate steps after the approval. Only the dashboard login (the "Start packet" and "Release delivery" buttons in Needs You) or the command line with `--as <role> --owner-words-file <file>` may do them; the words must name the card, and words given for the approval do not count. Token callers, the SDK, MCP, Telegram and a local browser without login are refused. `kompany approval show <id>` and the board say what happened to the run: started and no result yet, finished, failed, unknown, or started or executed before the upgrade. A run that has no result keeps its claim: look at the project before starting new work, and never start the same approval a second time.

The login cookie is signed with the token and a random secret kept on the server. "Log out everywhere" (Settings, with the dashboard login; or `kompany dashboard-logout-everywhere --as <role> --owner-words-file <file>`) replaces the secret and ends every session. After restoring an old backup, log out everywhere again: the backup brings back the old secret and with it the sessions that were ended.

An approved decision packet runs once: a second execution, also at the same moment, is refused, and a run that failed or stopped keeps its claim, so a new card is needed. A delivery is released once. `kompany approval executed` (stop the engine first) lists, read-only and from one snapshot, the packets already executed and the deliveries already released (from the card, the audit log and the project plan); run it before going back to an older version, which does not know this claim, and do not execute those again there.

### If the CLI Is Missing

If the CLI for your chosen source isn't on PATH (say you picked the Claude subscription but `claude` isn't installed), nothing crashes: the engine records a `harness_vehicle_missing` health event with an install hint, and tasks fall back to the legacy single-shot, text-only mode until you install the CLI or switch the source in Settings.

---

## Tools & Actions

Agents don't just write about actions — they can perform them through **native tools** provided by integrations (the first is `email.send`). Every tool call goes through one universal pipeline:

- **Read-only, zero-cost tools** run inline, no approval needed.
- **Anything side-effecting (or costing money)** becomes a **proposed action**: a `tool_action` card in your approval inbox. Nothing external happens until you approve. Approving executes it for real via the integration (credentials come from the encrypted vault) and the REAL result — sent id or error — lands in the audit log and on the card. Rejecting executes nothing.
- **PAID actions are hard-gated**: a tool that spends money can NEVER auto-execute, regardless of any autonomy or policy configuration. No auto-pay, ever.

If execution fails (e.g. missing credentials), the error appears on the card and the action stays re-approvable — connect the account and approve again to retry. A tool that reports real spend books a `tool_cost` expense in the ledger.

```bash
kompany tools list                  # registry: side effect, tier, paid flag, connection state
kompany tools propose email.send \
  --json-inputs '{"to": "lead@example.com", "subject": "Hi", "body": "Hello"}' \
  --summary "Outreach to lead" --reason "follow up on signup"
kompany inbox                       # the card appears here
# approve the card in the dashboard: that executes the send for real
# (from the command line: kompany approve <approval-id> --as <role> --owner-words-file <file>)
```

Same operations everywhere: REST `GET /tools` + `POST /tools/propose`, MCP `kompany_tools_list` / `kompany_tools_propose`, SDK `k.tools_list()` / `k.tools_propose(...)`.

### Integrations & Credentials (Settings)

The **Settings page** is the single config home — anything skippable at onboarding (model source, founder profile, founder rules, credentials) stays editable there. Two sections cover connections:

- **INTEGRATIONS** — every registered integration with its connection state, the credentials it needs, and the tools it provides. Connect fills the missing credentials inline (stored encrypted in the vault); disconnect clears them.
- **CREDENTIALS** — the raw vault entries (values never shown). Update a value, delete an entry, or rotate the vault key (re-encrypts everything with a new key).

Same inventory everywhere: CLI `kompany integrations`, REST `GET /integrations`, MCP `kompany_integrations`, SDK `k.integrations_list()`. Credentials: REST `GET/POST /credentials`, `DELETE /credentials/{name}`, `POST /credentials/rotate-key`. Login, chat and vault settings need the dashboard login or the terminal (see "Who approves").

---

## Founder Profile & Rules

Two founder-level configs shape how the team talks to you and what it may do. Both live in the company database, are editable in the Settings page (FOUNDER PROFILE / FOUNDER RULES sections), can be set in an optional onboarding step, and are exposed on every interface.

**Founder profile** (presentation) — how the team addresses + communicates with you. Fields: `address`, `pronouns`, `comms_style`, `language`, `working_hours`, `timezone`, `risk_tolerance` (all optional). The profile is injected into every agent's system prompt. Style shapes phrasing only — it never softens an honest assessment.

**Founder rules** (enforcement) — hybrid hard + soft:

- **Hard rules** are structured `{kind, match, action}` entries, enforced deterministically at two points: excluded capabilities are filtered out of every plan/proposal *before* the team spends tokens discussing them, and every tool call is gated at execution time.
  - `exclude_capability` — `match` is a keyword (e.g. `phone_call`); matching tasks/tools are dropped/refused.
  - `budget_cap` — `match` is a per-action USD cap (e.g. `10`); any single action estimated above it is refused.
  - `forbid_paid_category` — `match` is a category keyword (e.g. `ads`); PAID tools matching it are refused.
- **Soft preferences** are free text (`"prefer async over meetings"`), injected into agent prompts. Best-effort, not enforced.

```bash
kompany founder profile show
kompany founder profile set --json '{"address": "Clare", "comms_style": "terse, direct", "language": "zh"}'
kompany founder rules show
kompany founder rules set --json '{"hard": [{"kind": "exclude_capability", "match": "phone_call", "action": "skip"}], "soft": "prefer async over meetings"}'
kompany founder rules set --clear
```

Partial payloads merge over the stored config; `--clear` removes it. Same operations everywhere: REST `GET/PUT /founder/profile` + `GET/PUT /founder/rules`, MCP `kompany_founder_profile_show/set` + `kompany_founder_rules_show/set`, SDK `k.founder_profile()` / `k.set_founder_profile(...)` / `k.founder_rules()` / `k.set_founder_rules(...)`.

---

## Running 24/7: The Kompany Daemon

The CLI and desktop app only act while you have them open. The **daemon** keeps the same engine running around the clock, so the company advances work, books fees, and queues notifications with nobody watching.

```bash
kompany daemon run         # run the server in the foreground (Ctrl-C to stop)
kompany daemon install     # install as a launchd agent (macOS) or systemd service (Linux) — survives reboots
sudo kompany daemon install --role maintainer   # also write the root-owned installation role file (see Self-Update)
kompany daemon status      # live server + supervisor + ticker report
kompany daemon uninstall   # remove the launchd plist or systemd unit
```

These four commands are deliberately CLI-only — they manage a process on *this* machine. Tick visibility lives on the existing surfaces instead: `kompany status` (and `GET /status`, `kompany_status`, `k.status()`) carries a `ticker` block (`running`, `last_tick_at`, `tick_count`, `interval_seconds`), and `kompany observability` shows the most recent ticks.

A tick runs beside the server, so the dashboard and API keep answering while a long task runs. If the process is alive but does not answer in time, `kompany daemon status` says `busy, not answering` (JSON: `"busy": true`), not `not running`.

### `kompany merge` — unite two forks of the same company

```bash
kompany merge ~/server-export.kmp --passphrase ... --dry-run   # report only
kompany merge ~/server-export.kmp --passphrase ...             # apply (backup taken first)
kompany merge /path/to/other/kompany.db                         # a raw db works too
```

For the case `import` cannot handle: the company ran on two machines and both kept working. `merge` unions the other side into this one — projects, tasks, approvals, documents, artifacts and memories are added when missing; where both sides have a row and it carries `updated_at`, the newer wins; ledger and audit rows are appended by content and the balance chain is recomputed; nothing local is deleted. It refuses two different companies, skips the credential vault (different keys) and per-machine caches, and prints every collision.

### `kompany doctor` — what is broken and how to fix it

```bash
kompany doctor          # health tree; exit code 1 when anything is red
kompany doctor --json   # same tree for scripts
```

Offline and read-only: SQLite `quick_check`, runtime state, LLM provider configured, open watchdog events, blocked tasks and pending approvals, integration connections, backup freshness, API access mode, build info. Every red or yellow node carries a one-line fix. Same payload on `GET /doctor`, MCP `kompany_doctor`, `k.doctor()`, and the **Doctor** card on the Settings page.

**Stranded tasks heal themselves.** When a task's run dies (process restart, LLM unavailable after the retry, an `active` row nobody touched for `task_stale_threshold_seconds`), the watchdog puts it back in the queue — up to `task_max_stranded_retries` times (default 2) — and closes its own alarm. Only when that budget is spent does the task become `blocked` with a `retry_exhausted` reason and appear in NEEDS YOU as a decision. Retry any blocked or failed task yourself with `kompany task-retry <task-id>` (also `POST /tasks/{id}/retry`, MCP `kompany_task_retry`, `k.task_retry()`); the daemon runs it on its next tick.

It is also the engine's **self-test gate**: every soul and workflow (builtin, Pro, your workspace) must load, plugin discovery must be clean, the ledger's running balance must equal its entries, and the artifact workspace must have no uncommitted changes. Each run is written to `<data_dir>/doctor/last.json` (and appended to `history.jsonl`), the daemon runs it on every boot and after each extension install, and a failing node becomes one `doctor_failed` health event in NEEDS YOU that clears itself on the next clean run. The LLM-key check is reported but never raises the event on its own.

### Skills and their scope

Agents crystallize **skills** (reusable SOPs) from successful sessions and retrieve them by trigger words on later tasks. A skill is private to the role that learned it by default (`agent`). Share one company-wide when it deserves it:

```bash
kompany skills list                          # every skill, with role / scope / usage
kompany skills list --role cfo --scope company
kompany skills scope cmo launch-post company # cmo's skill → every role may reuse it
```

Workflows opt into skills per step: add `skills: true` (or `skills: {scopes: [company], limit: 2}`) to a step and the matching skills are prepended to that step's prompt, labelled `(shared by <role>)` when they came from another role. Steps without the key are unchanged. Same on REST `GET /skills`, `POST /skills/{role}/{name}/scope`, MCP `kompany_skills_list` / `kompany_skill_set_scope`, SDK.

### Self-evolution: `kompany evolve`

The team can evolve its own souls and workflows — never the engine — inside the artifact workspace, fully automatically, with the doctor as the safety net:

```bash
kompany evolve propose soul growth-hacker "A scrappy growth role that drafts outreach and tracks replies"
kompany evolve propose workflow cold-outreach "One cmo step drafting outreach for {segment}"
kompany evolve propose plugin acme.counter "Count items in a job and keep the last one"   # scaffolds an extension
kompany evolve list                # applied / reverted / rejected / failed, with flags and cost
kompany evolve show <id>           # commit, diff, doctor verdict, privilege flags
kompany evolve revert <id>         # your post-hoc undo (git revert)
kompany evolve status              # budget today, workspace, recent commits
```

What happens on `propose`: one economy-tier LLM call returns the complete new YAML; the engine refuses anything that would shadow a Core/Pro role or workflow, change a role/id, or add code; the file lands as **one git commit**; `kompany doctor` runs; a red node reverts the commit on the spot. A `plugin` proposal is different: it scaffolds an **extension package** (manifest + stdlib-only `main.py`, optional soul), commits it, installs it into the extension layer and files an `extension_activate` card — incubated code waits for your approval and then runs only in the isolated worker with its declared capabilities. For souls and workflows you are not asked beforehand — you audit afterwards: every outcome is in the audit log and a notification, and any widening of what a role may do (`allowed_tools`, apex model, non-auto steps, cost jumps, new tools) is flagged loudly. Spend is capped per day (`artifact_evolution_daily_cap_usd`, default $2); set `artifact_evolution_enabled: false` to switch the lane off. Same on REST `/evolution/*`, MCP `kompany_evolution_*`, SDK `k.evolution_*`.

### Artifact workspace: souls and workflows you (or the team) evolve

`<data_dir>/artifacts/` is a small git repo with `souls/`, `workflows/` and `plugins/`. Drop a soul YAML or a workflow YAML there, commit, restart, and it is discovered after the builtin and Pro ones — never replacing them: a reserved role (`ceo`, `cfo`, …) or an existing `workflow_id` is refused and shows up in `kompany doctor`. Every change is a commit; undo is `git revert`. This is the surface the self-evolution loop writes to (proposal → apply → doctor → auto-revert), so what agents evolve is always reviewable and reversible.

### CLI providers (`claude-code:*`, `opencode:*`): spawn hygiene

Child CLIs get a minimal environment — their own auth variables only, no engine keys or vault key, and none of the nested-harness markers (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, …) that made a child `claude` behave as a nested session. The spawn timeout is 120 s by default; when it trips, the error carries the child's last output. Raise it with `KOMPANY_CLI_TIMEOUT_SECONDS` only if your calls are legitimately slow. `kompany-mcp` now exits on its own when the Claude Code session that launched it is gone, so bridge processes no longer pile up across sessions.

### Studio — watch the team work

The desktop app opens on **Studio** (`/`): the team on the left (who is working, on what), the selected agent's live session in the middle — every turn, tool call and dollar as it happens, with `↓ follow live` when you scroll up — and what needs you on the right. Click **company** to see everyone's stream interleaved. Opening Studio late is fine: the session pane backfills the last 200 lines from `GET /activity/{role}` (also `kompany activity <role>`, MCP `kompany_activity_recent`, SDK `activity_recent`) and then follows the live feed. Settings → **Appearance** switches the skin (Indigo Night default, Cyberpunk, Signal, Paper Blurple, Blueprint — colours measured from real products); the terminal keeps its own theme. The kanban board moved to `/#/board`.

### Which page opens at launch

Settings → **Start page** (in the board and in the terminal's Settings page) picks what the desktop app shows once the engine is healthy: Board (default), Terminal (`/ui/`), Talk to the CEO, Needs You, Live, Activity or Projects. It is a UI preference stored in the company database (`start_page` on `GET/PATCH /preferences`); the shell asks `GET /start` at launch and only falls back to probing `/` when the engine cannot answer. Takes effect on the next launch. On an engine without the built board bundle every board page degrades to the terminal.

### One engine, shared by app and daemon

Exactly one Kompany server runs per data directory — the discovery file `<data_dir>/server.json` is the lock:

- `kompany daemon run` refuses to start when a healthy server already owns it (and tells you its pid and port).
- The desktop app **attaches**: if it finds a healthy running server (typically the daemon), it points its window at that server instead of launching a second one — and leaves it running when you close the app. With no server running, the app spawns its own exactly as before.

So the app's live activity panel always shows daemon-driven work, and the daemon keeps working after the app quits.

### What a tick does

Every `tick_interval_seconds` (default 300 — every 5 minutes) the engine wakes for one **tick**, its autonomous heartbeat:

1. **Heartbeat** — checks pending approvals and active projects, books the monthly subscription fee (at most once per calendar month), and prepares notifications.
2. **Advance work** — runs at most **one** pending task of one active project, under every existing safety rail: per-task budget caps, the project's budget envelope, and the approval inbox. A project waiting on a pending budget top-up or budget-increase approval is skipped (the team never grinds against a closed gate), and failed tasks are never auto-retried — re-running those stays your decision. Set `daemon_auto_execute: false` (top-level YAML key) to keep ticking without autonomous task execution.
3. **Scheduled workflows** — starts the `scheduled_workflows` entries that are due, in the background (see [Scheduled workflows](#scheduled-workflows)). Same `daemon_auto_execute` switch.
4. **Housekeeping** — prunes tick history (the last 500 ticks are kept) and trims old episodes.
5. **Autopilot** — the steps that used to need a human to start them (see [Autopilot: reports and self-learning](#autopilot-reports-and-self-learning)): automatic distillation, automatic evolution proposals, and the daily / weekly founder report. The heartbeat also pushes a note to your Telegram when the set of pending approvals or the runtime state changes — once per change, never per tick.

Spend stays bounded with nobody watching: one task slice per tick × per-task caps × envelope hard caps, and anything gated waits in your INBOX.

### The brake: suspend

`kompany suspend` is the daemon brake. While suspended, every tick records itself as idle and does nothing else — no heartbeat, no task execution. `kompany resume` wakes everything up.

One billing consequence to know: because the heartbeat doesn't run while suspended, **the monthly subscription fee is not booked during suspension** — it books (idempotently, at most once per calendar month) on the first tick after you resume.

### Install details (macOS)

`kompany daemon install` writes `~/Library/LaunchAgents/com.kompany.daemon.plist` with `KeepAlive` and `RunAtLoad`, pins `KOMPANY_DATA_DIR` to the data directory chosen at install time, and logs to `<data_dir>/logs/daemon.out.log` / `daemon.err.log`. The launch command prefers the server binary bundled inside `/Applications/Kompany.app` (no Python install needed); without the desktop app it falls back to your current Python interpreter.

### Install details (Linux / systemd)

On Linux the same `kompany daemon install` writes `/etc/systemd/system/kompany-daemon.service` with `Restart=always` and `WantedBy=multi-user.target`, then runs `systemctl daemon-reload` + `enable --now` (best-effort — failures are reported but never fatal). The unit pins `KOMPANY_DATA_DIR` and prepends `~/.local/bin` to `PATH` so CLI-harness modes (claude, codex, opencode) resolve under the daemon. Logs go to journald: `journalctl -u kompany-daemon -f`. Requires root (or sudo) to write to `/etc/systemd/system`.

The unit is hardened by default: `ProtectSystem=strict` makes the whole filesystem read-only except `ReadWritePaths=` (the data dir and the daemon user's home, where CLI harnesses keep their own state), plus `NoNewPrivileges`, `PrivateTmp`, empty capability sets, kernel/cgroup/clock protection and `UMask=0077`. Install the release wheel root-owned under `/opt/kompany/releases/<version>/venv` and the daemon cannot modify its own code — the failure mode of a production box quietly turning into a dev checkout is closed at the OS level. Check the score with `systemd-analyze security kompany-daemon`. Namespaces stay enabled because agent tools may spawn sandboxed browsers.

### Updating: one button

Once a server runs from the release layout, updating is a click. Settings → **Update** (board or terminal Settings page) shows installed vs latest GitHub release; **Update to vX** downloads the Core (and Pro) wheels, verifies each against the release manifest's sha256 and GitHub's build-provenance attestation (when `gh` is installed), installs them into a fresh `<data_dir>/releases/<version>/venv`, takes a database backup, flips `releases/current` and exits so systemd restarts the new version. The first boot runs `kompany doctor`; a red node rolls back to the previous release automatically. Same on the CLI and the other surfaces:

```bash
kompany update                 # check GitHub for a newer release
kompany update apply           # download → verify → install → backup → switch → restart
kompany update status          # phase, steps, provenance, layout
kompany update rollback        # back to the previous release
kompany update mode automatic_when_idle   # or: manual (default — report only)
```

REST `GET /update`, `POST /update/check|apply|rollback|mode`; MCP `kompany_update_*`; SDK `k.update_*()`. In `automatic_when_idle` mode the daemon checks every `update_check_interval_hours` (6) and installs when no agent is working. The private Pro wheel needs a GitHub token in the vault: `kompany credentials set github_release_token`. Core needs no credential.

That token is an **entitlement token**, not a general GitHub credential. Create it as a *fine-grained* personal access token, resource owner `Fei2-Labs`, repository access limited to `Fei2-Labs/kompany-pro`, permission **Contents: Read-only**, with an expiry (90 days or less). It can then do exactly one thing — download a Pro release asset. `kompany update check` inspects what GitHub reports back about the token and reports it if it carries classic write scopes, never expires, or is valid for more than 90 days; the update still runs, but the message is a standing reminder to replace it. When the token expires, Core keeps updating and the installed Pro is carried over into the new release venv unchanged.

**First time only** — a server that still runs from a git checkout or a hand-made venv has no `releases/current`; migrate it once with the bootstrap script (it backs up, installs the release, writes the hardened systemd unit pointing at `releases/current`, restarts and runs the doctor):

```bash
curl -fsSL https://raw.githubusercontent.com/Fei2-Labs/Kompany/main/kompany/ops/bootstrap_release.sh -o bootstrap_release.sh
bash bootstrap_release.sh --core-version 0.1.6 --pro-wheel /tmp/kompany_pro-0.1.5-py3-none-any.whl --role maintainer
```

The desktop app's bundled sidecar is not updated this way: reinstall Kompany.app (Settings → Update says so).

### Releases, deployment identity and drift

Production runs **only** wheels built by GitHub Actions from `main`; nobody pushes code to a server and nobody edits it there. The pieces that make this a property instead of a habit:

- **Release flow.** Bump `[project] version` in `kompany/pyproject.toml` through a normal PR, then run the `Release` workflow (manual dispatch). It refuses a tag that already exists, never pushes to `main`, tags the released commit, and publishes the wheel, sdist, ops tarball and `release-manifest.json` (sha256 per artifact + one `release_digest`). GitHub signs build provenance for every file: `gh attestation verify kompany-<v>-py3-none-any.whl --repo Fei2-Labs/Kompany`. `main` is branch-protected (PR-only, required `test (3.11)`, `test (3.12)`, `secret-scan`, no force pushes, admins included).
- **Identity in the wheel.** The workflow writes `kompany/release.json` (version, commit, tag, workflow run URL) into the package before building. `GET /version`, `kompany status` and `kompany doctor` expose it as `release.source` = `github-release`; a checkout reports `source-checkout`, a hand-built wheel or desktop bundle `local-build`.
- **Drift alert.** The first time a GitHub release runs against a data dir it records itself in `<data_dir>/deploy_identity.json`. If that data dir is later served by anything else, the engine files one `deployment_drift` health event at boot (deduped; it resolves itself when a release runs again), `kompany doctor` shows the Build node as **fail** with the fix, and `/version.drift` carries the expected vs actual identity. Dev machines that never ran a release never drift. If a machine deliberately becomes a dev box, delete the identity file.

```bash
kompany doctor                       # Build: source=github-release … or "deployment drift"
curl -s localhost:8000/version | jq '.release, .drift'
```

---

## Move the Company to Another Machine

The live company state is more than the database: it's the SQLite file **plus** the vault master key, any `*.key` files (e.g. a git-crypt key), and `config.yaml`. `kompany backup` only snapshots the database; `kompany export` bundles all of it into one passphrase-encrypted file you can carry to a new machine (a laptop swap, or a VPS for true 24/7 operation).

```bash
# On the old machine — export everything into one encrypted bundle.
# --handoff additionally tombstones THIS machine: its engine/daemon
# stops ticking, so two machines never run the same company.
kompany export --out company.kmp --handoff

# On the new machine (after `pip install`-ing kompany):
kompany import company.kmp     # prompts for the same passphrase
kompany status                 # verify the company came across
kompany daemon install         # resume 24/7 operation here
```

Details worth knowing:

- The bundle payload is encrypted (PBKDF2-SHA256 → Fernet) with the passphrase you enter at export; secrets never travel in plaintext. Only a small metadata header (file list, timestamp) is readable without it.
- The database is snapshotted live via SQLite's `Connection.backup()` — no need to stop the daemon first.
- `kompany export` **without** `--handoff` leaves the source machine live — use that for off-machine backups rather than migration.
- After `--handoff`, the old machine's daemon refuses to start and every tick records `idle_exported`. Importing a bundle onto that machine clears the tombstone and makes it live again.
- `kompany import` refuses to overwrite an existing company database unless you pass `--force`.
- Not included (by design): per-project git workspaces (clone them from their repos), browser login sessions, and the launchd/systemd job itself — reinstall the daemon on the new machine.

---

## Operate from Your Phone

The web UI is responsive: on a phone the dashboard stacks single-column with the **INBOX (approvals) on top**, the staff/status panel second, and episodes last; approve/reject/GO are full-size touch buttons. Your phone jobs are exactly the founder's three manual jobs — approve money, decide escalations, connect accounts — plus a status glance. Heavy authoring stays on the desktop.

The one thing your phone needs is a network path to the machine running the server. Honest options, in order of preference:

### Same Wi-Fi (LAN)

By default the server binds to `127.0.0.1` — reachable only from the machine itself. To reach it from a phone on the same network, bind to the LAN:

```bash
kompany daemon run --host 0.0.0.0 --port 8000   # daemon (default --port 0 = OS picks)
# or for a foreground session:
kompany serve --host 0.0.0.0 --port 8000
```

Then open `http://<your-machine's-LAN-IP>:8000/ui/` on the phone (find the IP with `ipconfig getifaddr en0` on macOS).

**Authentication is required off-loopback.** Set `WEB_DASHBOARD_TOKEN` (env) or `web_dashboard_token` in `config.yaml` first — the server **refuses to bind** a non-loopback address without it (override only on purpose with `KOMPANY_ALLOW_OPEN_BIND=1`, e.g. behind an authenticating reverse proxy). With a token configured, **every** route (approvals, directives, credentials, tools, SSE) requires it: open `http://<ip>:8000/dashboard/login` once on the phone to get a session cookie (30 days by default, `DASHBOARD_SESSION_TTL_SECONDS`), or send `Authorization: Bearer <token>` from scripts. The desktop app in remote mode stores the token (Settings → Desktop Connection) and signs in by itself through `GET /dashboard/session?token=…&next=…`, which sets the cookie and redirects without the token. Cross-site browser requests are refused regardless (origin check). Host allowlist against DNS rebinding: when you bind a concrete address (`--host 192.168.1.20`) only that Host is accepted automatically; for a wildcard bind (`0.0.0.0`) or a reverse proxy set `KOMPANY_ALLOWED_HOSTS=<host,...>` to the names clients use (exact names, any case, port ignored; wildcards, leading dots or empty entries stop the server from starting). **Behind any proxy, set a dashboard token**: the engine cannot tell what a proxy forwards. Without a token the server refuses to start when `KOMPANY_ALLOWED_HOSTS` names another host, unless `KOMPANY_ALLOW_OPEN_BIND=1` says that the proxy itself checks who calls; without a token, pages answer only on `127.0.0.1`, `localhost`, `[::1]` and the listed names. Still prefer a trusted network or the overlay-network path below; never port-forward the API to the internet without TLS in front.

### Remote (away from home): use a private overlay network

For access from anywhere, do **not** expose the port publicly. Install [Tailscale](https://tailscale.com) (or ZeroTier) on both the server machine and your phone — you get a private, encrypted, authenticated network between your own devices. Then either bind to the Tailscale interface IP or just use `--host 0.0.0.0` (the Tailscale address is still only reachable by your devices):

```bash
kompany daemon run --host 0.0.0.0 --port 8000
# phone (on Tailscale): http://<tailscale-ip-of-server>:8000/ui/
```

This is the recommended remote path: zero public exposure, no reverse-proxy or TLS setup, works on cellular.

### Note on the daemon supervisor

`kompany daemon install` pins the daemon to `127.0.0.1` on both macOS (launchd) and Linux (systemd). For phone access run the daemon in the foreground with `--host` as above, or put `kompany daemon run --host 0.0.0.0` under your own supervisor.

There is no separate mobile app or mobile-specific view — the responsive `/ui/` is the mobile surface. (The engine also has an `INTAKE_TOKEN`/`mobile_remote_token`-gated `POST /intake` endpoint for sending directives remotely — see Using the REST API — but approvals live in the web UI.)

---

## Multiple Brands: Workspaces

Running more than one brand? Each brand gets its own **workspace** — a fully isolated data directory with its own database, credential vault, ledger, and integrations. Brand A's mailbox, money, and customer data never touch Brand B's; there is no shared state to leak across.

```bash
kompany workspace list                       # all brands; ▸ marks the active one
kompany workspace create acme --label "Acme" # new dir under ~/.kompany-workspaces/acme
kompany workspace switch acme                # make it active (then onboard the new brand)
kompany workspace remove old-brand           # registry entry only — data stays on disk
```

The registry lives at `~/.kompany-workspaces.json`, outside every workspace. Your existing `~/.kompany` is registered automatically as the `default` workspace the first time the registry is consulted — nothing moves.

How the engine picks its data dir, in order:

1. `KOMPANY_DATA_DIR` env — explicit override; the registry is **bypassed entirely**.
2. The active workspace from the registry.
3. `~/.kompany` default.

A `data_dir` key inside the chosen workspace's `config.yaml` still applies after step 2/3.

Same operations everywhere: REST `GET /workspaces`, `POST /workspaces/switch`, `POST /workspaces`; MCP `kompany_workspaces` / `kompany_workspace_switch`; SDK `k.workspaces_list()` / `k.workspace_switch(name)` / `k.workspace_create(name)`; and a switcher in the web UI's Settings page (two-stage confirm; the page reloads after the switch).

Switching while a server is running: the sidecar's `POST /workspaces/switch` drops its cached engine, so the **next** request rebinds to the new brand's data dir (the desktop WebView just reloads). One server serves one active workspace at a time. The daemon's launchd plist / systemd unit pins `KOMPANY_DATA_DIR`, so an installed daemon **stays on its brand** regardless of registry switches — the switch response says `restart_required: true` in that case. Running multiple brand daemons side by side (one unit per brand) is future work.

---

## Using the REST API

Start the API server (requires `pip install -e ".[api]"`):

```bash
uvicorn kompany.interfaces.api:app --reload
```

The API runs at `http://localhost:8000`. Interactive docs at `http://localhost:8000/docs`.

### Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/init` | Initialize a new company |
| `POST` | `/channel/send` | Send a message into the CEO channel (`text`, optional `session_id`) — canonical |
| `POST` | `/directive` | Backward-compat alias for `/channel/send` (same handler, same `session_id` passthrough) |
| `GET` | `/channel/sessions` | List channel sessions, newest first (optional `state`, `limit`) |
| `GET` | `/channel/sessions/{session_id}` | One session + its ordered turns (the full thread) |
| `POST` | `/channel/sessions/{session_id}/go` | Founder GO on a spend-gated session |
| `POST` | `/channel/sessions/{session_id}/abandon` | Abandon a session without executing |
| `GET` | `/channel/runs/{run_id}/cost` | Authoritative per-run AI cost (reload-restore reconcile) |
| `GET` | `/status` | Get company status (includes additive `project_targets` array and `project_targets_state`) |
| `GET` | `/projects` | List active projects (each includes `revenue_target` and `revenue_target_state`) |
| `GET` | `/projects/{project_id}` | Get a specific project (separate `revenue` envelope and `revenue_target` views) |
| `GET` | `/project-targets` | Per-project revenue targets with progress + explicit state |
| `GET` | `/project-targets/{project_id}` | One project's revenue target and progress (404 with `no_project_target` when none) |
| `PUT` | `/project-targets/{project_id}` | Create or replace one project's revenue target (explicit `currency`, period, `revenue_scope`) |
| `DELETE` | `/project-targets/{project_id}` | Delete one project's revenue target (idempotent) |
| `GET` | `/ledger?limit=10` | Get recent ledger entries |
| `POST` | `/projects/{project_id}/execute` | Execute a project's tasks |
| `GET` | `/workflows` | Workflow catalog: inputs, steps, tiers, cost estimate |
| `POST` | `/workflows/{workflow_id}/run` | Run a workflow (`inputs`, `project_id`, `dry_run`); 422 with the missing inputs before any spend |
| `GET` | `/reports?period=daily&limit=30` | Founder reports, newest first (`daily` / `weekly` / `manual`) |
| `GET` | `/reports/latest?period=daily` | Newest report of one period (404 before the first one) |
| `POST` | `/reports/generate` | Fresh report now (`period`, `deliver`) — one economy LLM call |

A `/channel/send` (or `/directive`) response carries a `status` that may be `completed`, `clarify` (the CEO asks back — re-POST with the returned `session_id`), `gated` (spend gate — call `/go` or `/abandon`), `answered`, `abandoned`, `suspended`, or `failed`, plus `session_id` and `run_id`.

### Examples

```bash
# Initialize
curl -X POST http://localhost:8000/init \
  -H "Content-Type: application/json" \
  -d '{"name": "Acme", "capital": 50, "goal": "AI tools", "time_horizon": "6 months", "exclusions": "gambling"}'

# Send a message into the CEO channel
curl -X POST http://localhost:8000/channel/send \
  -H "Content-Type: application/json" \
  -d '{"text": "Buy a Mac Studio M4 128GB, budget €50"}'

# Continue a clarify session (re-use the returned session_id)
curl -X POST http://localhost:8000/channel/send \
  -H "Content-Type: application/json" \
  -d '{"text": "the M4 Max, 128GB", "session_id": "abc12345"}'

# GO on a spend-gated session
curl -X POST http://localhost:8000/channel/sessions/abc12345/go

# Check status
curl http://localhost:8000/status

# View ledger
curl "http://localhost:8000/ledger?limit=20"
```

---

## Using the MCP Server

Run as an MCP server for Claude Code, Cursor, or any MCP-compatible client (requires `pip install -e ".[mcp]"`):

```bash
kompany-mcp
# or
python -m kompany.interfaces.mcp_server
```

### Available Tools

| Tool | Parameters | Description |
|---|---|---|
| `kompany_init` | `name`\*, `capital`, `goal`\*, `time_horizon`, `exclusions` | Initialize a new company |
| `kompany_directive` | `text`\*, `session_id` | Send a message into the CEO channel (pass `session_id` to continue a clarify session) |
| `kompany_channel_sessions` | `state`, `limit` | List channel sessions, newest first |
| `kompany_channel_session` | `session_id`\* | One session + its ordered turns (full thread) |
| `kompany_channel_go` | `session_id`\* | Founder GO on a spend-gated session |
| `kompany_channel_abandon` | `session_id`\* | Abandon a session without executing |
| `kompany_status` | *(none)* | Get company status |
| `kompany_projects` | *(none)* | List active projects |
| `kompany_project` | `project_id`\* | Get project details |
| `kompany_ledger` | `limit` | Get recent ledger entries |
| `kompany_debate` | `question`\* | Run a multi-agent debate |
| `kompany_execute` | `project_id`\* | Execute a project's tasks |
| `kompany_workflows_list` | *(none)* | Workflow catalog with declared inputs, steps and cost estimate |
| `kompany_workflow_run` | `workflow_id`\*, `inputs`, `project_id`, `dry_run` | Run a workflow; `dry_run` previews prompts with zero spend; missing inputs return an error before any spend |
| `kompany_reports` | `period`, `limit`, `generate` | Founder reports, newest first; `generate=true` writes a fresh 24h report now |

### Claude Code Configuration

Add to your Claude Code MCP settings:

```json
{
  "mcpServers": {
    "kompany": {
      "command": "kompany-mcp",
      "env": {
        "ANTHROPIC_API_KEY": "your-key-here"
      }
    }
  }
}
```

---

## Using the Python SDK

```python
from kompany import Kompany

# Initialize
k = Kompany()
k.init(name="Acme", capital=50, goal="AI tools", time_horizon="6 months", exclusions="gambling")

# Send a message into the CEO channel
result = k.directive("Buy a Mac Studio M4 128GB, budget €50")
print(result["message"])
print(f"AI cost: ${result['total_ai_cost']:.2f}")

# The channel namespace mirrors the REST /channel/* surface:
result = k.channel.send("set up the thing")
if result["status"] == "clarify":
    # The CEO asked a question — continue the same session.
    result = k.channel.send("the email one", session_id=result["session_id"])
if result["status"] == "gated":
    # Spend gate — review the plan + estimate, then GO (or abandon).
    result = k.channel.go(result["session_id"])
for s in k.channel.sessions():          # list sessions, newest first
    print(s["session_id"], s["state"])
thread = k.channel.session(result["session_id"])   # full thread

# Check balance
print(f"Balance: €{k.balance():.2f}")

# View status
status = k.status()
print(f"Active projects: {status['active_projects']}")

# List projects
for project in k.projects():
    print(f"  {project['id']}: {project['name']} ({project['status']})")

# Get project details
project = k.project("abc12345")

# View ledger
for entry in k.ledger(limit=5):
    print(f"  {entry['description']}: {entry['amount']}")

# Execute a revenue project
result = k.execute_project("abc12345")

# Workflows: preview first (no spend), then run
for wf in k.workflows_list():
    print(wf["workflow_id"], [i["name"] for i in wf["inputs"]], wf["estimated_cost_usd"])
preview = k.run_workflow("idea-validation", {"idea": "Meal-prep kits for night-shift nurses"}, dry_run=True)
print(preview["steps"][0]["prompt"])
result = k.run_workflow("idea-validation", {"idea": "Meal-prep kits for night-shift nurses"})
print(result["status"], result["total_cost_usd"])
```

### SDK Methods

| Method | Returns | Description |
|---|---|---|
| `Kompany(config_path=None)` | — | Constructor |
| `init(name, capital=0.0, goal="", time_horizon="", exclusions="")` | `None` | Initialize a new company |
| `directive(text, session_id=None)` | `dict` | Send a message into the CEO channel, get the result |
| `channel.send(text, session_id=None)` | `dict` | Send a message (opens/continues a session) |
| `channel.go(session_id)` | `dict` | Founder GO on a spend-gated session |
| `channel.abandon(session_id)` | `dict` | Abandon a session without executing |
| `channel.sessions(state=None, limit=50)` | `list[dict]` | List channel sessions, newest first |
| `channel.session(session_id)` | `dict \| None` | One session + its turns (full thread) |
| `status()` | `dict` | Company status |
| `projects()` | `list[dict]` | All active projects |
| `project(project_id)` | `dict \| None` | A specific project |
| `balance()` | `float` | Current balance |
| `ledger(limit=10)` | `list[dict]` | Recent ledger entries |
| `execute_project(project_id)` | `dict` | Execute a project autonomously |
| `workflows_list()` | `list[dict]` | Workflow catalog with declared inputs, steps and cost estimate |
| `run_workflow(workflow_id, inputs=None, project_id=None, dry_run=False)` | `dict` | Run a workflow; `dry_run=True` previews rendered prompts with zero spend; raises `WorkflowInputsMissing` before any spend |
| `create_backup(label="manual")` | `dict` | Make a labeled SQLite snapshot |
| `list_backups()` | `list[dict]` | List snapshots, newest first |
| `restore_backup(backup_id)` | — | Not available from 0.1.41: raises `RestoreRefused` at once and changes nothing; stop every Kompany program and run `kompany restore <backup id>` |

---

## Using with Claude Code

Claude Code is an MCP client like any other — the canonical capability surface is the `kompany-mcp` server (70+ typed `kompany_*` tools). There are two ways to connect it, plus one optional flavor layer:

**1. Plugin (one-click).** The repo ships a Claude Code plugin manifest at `.claude-plugin/plugin.json`. Installing the plugin registers the `kompany-mcp` server automatically and adds a `/kompany` command:

```
/kompany "Buy a Mac Studio M4 128GB, budget €50"
/kompany "What's our balance?"
```

Requires the `kompany-mcp` entry point on your PATH (`pip install -e ".[mcp]"`).

**2. Manual MCP config.** No plugin needed — add the server to your Claude Code MCP settings exactly as shown in [Claude Code Configuration](#claude-code-configuration) above. Same tools, same engine.

**3. Skill (optional flavor).** `.claude/skills/kompany/SKILL.md` is a thin layer that conveys the founder mental model (mission integrity, AI costs are real costs, virtual time, approval inbox) and points the agent at the MCP tools. It adds no capabilities of its own — everything goes through MCP.

---

## Self-Update: Governed Code Changes

Kompany can change its own code — but never the copy that is running, and never without you. The flow implements the constitution's "Source code self-modification" clause:

```bash
kompany self-update propose "Fix the dashboard date format and add a regression test"
kompany self-update list
kompany self-update show <id>
```

What happens on `propose`:

1. A dedicated **clone** of the Kompany repo is created under `<data_dir>/self_update/repo` (the running checkout is constitutionally off-limits to sessions).
2. A harness session implements the change on a fresh `self-update/<id>` branch, under its own budget cap (`self_update_budget_cap_usd`, default $2) and a mandatory-regression-test contract.
3. The REAL diff is tier-checked. Protected paths (the constitution, the ledger and cost-tracking code, the approval/autonomy code, the self-update pipeline itself, CI workflows) abort the proposal outright — the branch is discarded and a health event is recorded. The brakes can't modify the brakes.
4. The test suite runs inside the clone. Red tests don't hide the proposal — the card says `tests: FAILED` and you decide.
5. A `self_update_proposal` card lands in your inbox with the diff stat, files, test summary, and session cost.

What happens on **approve** depends on the **installation role** — a static, operator-set value the agent cannot change or infer:

| Role | Approve does | Who |
|---|---|---|
| `customer` (default) | exports `<data_dir>/self_update/patches/<id>.patch`; nothing leaves the machine | every install without a role file |
| `contributor` | same as customer — review the patch, submit it upstream yourself | people hacking on their own instance |
| `maintainer` | pushes the `self-update/<id>` branch to an allowlisted Core/Pro origin and opens (never merges) a PR | the maintainer's own instance |

The role lives in `/etc/kompany/installation_role` (or `KOMPANY_INSTALLATION_ROLE_FILE`). It counts only when the file is root-owned (or owned by someone other than the daemon user) and not group/world-writable; anything else resolves to `customer` with the reason shown. Set it as an operator action: `sudo kompany daemon install --role maintainer`. No tool, REST route or setting writes it. Read it anywhere: `kompany self-update role`, REST `GET /self-update/role`, MCP `kompany_self_update_role`, SDK `k.self_update_role()`, and the `kompany doctor` "Installation role" node.

For a maintainer, two more gates run before anything is pushed: the clone's `origin` must be one of `self_update_allowed_repos` (default: Core and Pro) and the branch must be `self-update/*` — no role can push `main`. The push credential is a short-lived **GitHub App installation token** read from `/etc/kompany/promotion_token` (or `KOMPANY_PROMOTION_TOKEN_FILE`), refreshed by an operator-side job so the App private key never touches the daemon; personal access tokens are refused by prefix. Without a token file the daemon user's ambient git/gh credentials are used only while `self_update_ambient_credentials` is true (the default for a single-developer setup; set it to `false` on a server). Every decision — role, repo, branch, credential kind (never the token), outcome — is in the audit log (`approval_effect.self_update_*`). **Merging stays on GitHub, in your hands.** After you merge, rebuild and reinstall with the existing scripts. Reject keeps the branch local for autopsy.

The same operation is available everywhere: REST `POST /self-update/propose`, MCP `kompany_self_update_propose`, SDK `k.self_update_propose(...)`.

---

## Extensions: Your Own Code, Isolated

An extension is a small package you write for your own instance. A vendor update never overwrites it, and it never runs inside the engine process.

```text
hello/
  extension.json   # manifest
  main.py          # def run(job, host): ...
```

```json
{
  "id": "acme.hello", "name": "Hello", "version": "1.0.0",
  "core_api": ">=0.1,<0.2",
  "capabilities": {"tools": ["web.search"], "paths": ["notes/"], "network": ["api.example.com"], "budget_usd": 1.0}
}
```

```bash
kompany extensions install ./hello      # copies into <data_dir>/extensions/, files an approval card
kompany extensions list                 # installed / active / disabled / blocked
kompany extensions run acme.hello --job '{"x": 1}'
```

- **Approve first.** Executable code lands as an `extension_activate` card in your inbox. Nothing runs until you approve; reject leaves it disabled.
- **Only what the manifest declares.** The extension reaches the engine through `host.tool(...)`, `host.read/write(...)` (inside its own `data/` dir), `host.fetch(...)` (declared hosts only), `host.credential(...)` (broker lease, no plaintext). Anything undeclared is denied, recorded on the run and in the audit log. Paid tool actions still go through your inbox and are capped by `budget_usd`.
- **Isolated.** Each run is a separate `python -I -S` process: no site-packages, no ambient environment, private working directory, time and CPU limits.
- **Blocked, never deleted.** If a Core update leaves the manifest's `core_api` range, the extension is blocked with a health event and a `kompany doctor` warning. Update the extension (or roll Core back) and it unblocks itself.
- **Travels with the company.** `kompany export` bundles `extensions/` alongside the database.

Same operations on REST (`/extensions`), MCP (`kompany_extension*`) and the SDK (`k.extension_install(...)`).

---

## Anima: The Company's Persona

Anima (provisional name, tracked in the glossary) is the persona layer above the C-suite: an explicit emotional state plus a private first-person diary, driven by the daemon tick loop.

- **Emotion is voice-only.** Income, completed/failed tasks, and alarm health events nudge a 2-axis state (valence, energy) in pure code — no LLM. Per the constitution's honest-assessment clause, this state shapes Anima's *voice* (diary tone) only; it is never injected into C-suite, classification, or debate prompts.
- **Diary: once per day.** After the day's first tick, one economy-tier LLM call distills the last 24h (tasks, ledger, health events, decided approvals) into a <=200-word entry whose tone reflects the current emotion. Cost books through the normal path (`action_type="anima_diary"`). A suspended company writes no diary. Publishing the diary externally (X/Weibo/Telegram) comes in a later release behind its own approval gate.

```bash
kompany anima state    # valence, energy, derived tone
kompany anima diary    # recent entries, newest first
```

The same operations exist on every interface: REST `GET /anima/state` + `GET /anima/diary`, MCP `kompany_anima_state` / `kompany_anima_diary`, SDK `k.anima_state()` / `k.anima_diary()`. Config flags: `anima_enabled` (whole layer) and `anima_diary_enabled` (just the daily LLM call), in YAML or `KOMPANY_ANIMA_ENABLED` / `KOMPANY_ANIMA_DIARY_ENABLED`.

---

## Autopilot: Reports and Self-Learning

With the daemon running, nothing in the learning loop waits for you to start it. Three ticker steps run on their own (all date-gated, all skippable by config):

- **Founder report.** A short **daily** report after the day's first tick and a deeper **weekly** report after Monday's first tick. Numbers (tasks, projects, ledger, AI spend, health events, approvals waiting, evolution proposals, debates, distillations) come straight from the database; one economy-tier call turns them into plain language, and if that call fails the report still ships as a plain fact list. Reports are stored in `founder_reports` and pushed through Telegram when `telegram_bot_token` + `telegram_chat_id` are set (otherwise stored only). `founder_report_cadence`: `daily_plus_weekly` (default) / `daily` / `weekly` / `none`; `founder_report_delivery`: `auto` (default) / `none`.
- **Distillation.** Checked once a day; runs when at least `distill_min_new_episodes` (default 10) episodes changed since the last run, or any changed and `distill_max_gap_days` (default 7) have passed. `distill_auto_enabled: false` turns it off.
- **Evolution proposals.** Checked once a day. One agent role failing >= `auto_evolution_failure_threshold` (default 2) tasks in 7 days proposes a soul evolution for that role; one health-event kind opening >= `auto_evolution_health_threshold` (default 3) times in 7 days proposes a Chief of Staff soul evolution. Each cause yields at most one proposal per 7 days, and every proposal still goes through the artifact lane's own gates (daily cap, doctor-gated auto-revert). Code self-update proposals are **not** created here — those stay approval-gated and human-initiated. `auto_evolution_enabled: false` turns it off.
- **Probation for evolved souls.** The doctor only proves an evolved soul *loads*. Every applied soul proposal therefore goes on probation: the role's next `evolution_probation_trials` (default 5) finished tasks are compared with its failure rate over the `evolution_probation_window_days` (default 14) before the change. Worse than baseline with at least two trial failures → automatic git revert of that proposal, audited and pushed like a doctor revert. Not worse → `passed`. Fewer than the trial count after `evolution_probation_max_days` (default 30) → `inconclusive`, soul stays. `kompany evolve status` lists probations; the daily report counts them. `evolution_probation_enabled: false` turns it off.

Ask for a report any time:

```bash
kompany report              # latest daily report
kompany report -p weekly    # latest weekly report
kompany report --now        # fresh report of the last 24h (one economy LLM call)
kompany report list         # recent reports, newest first
```

On Telegram, send `/report` (or `报告`) to the bot for a fresh 24h report without spending a CEO turn; any other message still goes to the CEO. The same rows are on REST (`GET /reports`, `GET /reports/latest?period=daily`, `POST /reports/generate`), MCP (`kompany_reports`), the remote command `report`, and the board's **Reports** pane (which also lists open health events and recent evolution proposals).

---

## Channels: Talk to Your Company Anywhere

Channels connect outside transports to the same CEO conversation engine the app and CLI use — adapters translate; the engine reasons.

**Telegram (chat with the CEO).** Give the bot token (from BotFather) and the allowed chat ids (comma-separated; anything else is ignored) either in the start environment of the engine (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_IDS`, set by whoever starts the engine, as for every environment value) or in the vault, where they are protected settings: the dashboard login (Settings → Telegram), `kompany credential-set` or the SDK; other entrances cannot change them. Any server boot (app, daemon) starts the long-poll worker automatically. Each chat keeps its own conversation session: clarify questions come back as replies, spend gates ask for `GO`, duplicate updates are replay-protected.

**Outbox (drafts-only publishing).** When `anima_outbox_enabled` is on, the daily diary also files an outbox draft. Every draft becomes a `channel_post` approval card — approving marks it ready and you copy/post manually. Nothing auto-posts in this release; auto-posting to X/Weibo lands later behind its own integration and the same approval gate.

**Email triage (inbound).** Set `email_imap_host` / `email_imap_user` (password in the credential vault as `email_imap_password`). The daemon polls every N ticks (`email_poll_every_ticks`, default 12) and files one read-only triage card per new mail — you decide what becomes a directive.

Status anywhere: `kompany channels status`, `kompany channels outbox`, REST `/channels/*`, MCP `kompany_channels_*`, SDK.

---

## Cost Management

### How Costs Work

Every LLM API call is tracked as a real business expense. The `CostTracker` records each call to the ledger with:

- Model used (Opus, Sonnet, Haiku)
- Input and output token counts
- Calculated cost based on model pricing
- Description of what the call was for

If you configured a subscription model source, per-call spend is recorded as shadow value instead and the monthly fee is the real expense — see [Execution: Model Source & Harness Sessions](#execution-model-source--harness-sessions).

### Model Pricing

| Model | Input (per 1M tokens) | Output (per 1M tokens) | Used By |
|---|---|---|---|
| claude-opus-4 | $15.00 | $75.00 | CEO (apex tier) |
| claude-sonnet-4 | $3.00 | $15.00 | All other agents (primary tier) |
| claude-haiku-4 | $1.00 | $5.00 | Fallback (economy tier) |

### Monitoring Costs

After each directive, the AI cost is displayed:

```
AI cost for this directive: $0.18
  CEO classify:      $0.03
  CEO revenue plan:  $0.15
Balance before: €50.00 → Balance after: €49.82
```

Use `kompany ledger` to see all AI cost entries in the transaction history.

### Cost-Saving Tips

- Use INFORMATIONAL directives for status checks — they cost nothing (mechanical CFO)
- The `solo` stage uses fewer agents in debates (~$0.50 vs. ~$2.00 for Series A)
- Simple directives cost ~$0.03–$0.20; full debates cost ~$0.50–$2.00

---

## Agent Memory

Each agent has persistent memory stored in SQLite. After processing directives, agents can store learnings:

- Key insights from research or analysis
- Positions taken and outcomes observed
- Company-specific knowledge accumulated over time

Memory is scoped per-agent and persists across directives, allowing agents to build context over time.

---

## Best Practices

### Writing Good Directives

**Specific and actionable:**
- "Buy a Mac Studio M4 Ultra 128GB, budget €50"
- "Should we build SSO first or focus on self-serve onboarding for Q2?"
- "Hire a freelance React developer for 2 weeks, budget €3,000"

**Vague (less effective):**
- "Grow the company" — too broad
- "Make money" — no constraints
- "What should we do?" — no context

### Tips

1. **Include budget constraints** — Forces the CEO to make realistic plans
2. **Be specific about acquisitions** — "Buy X" with a price gives the CEO clear parameters
3. **Use debates for real tradeoffs** — "A vs B" questions produce the best debates
4. **Check the ledger regularly** — `kompany ledger` shows where AI costs are going
5. **Start with `solo` stage** — Minimizes debate costs while you're learning the system

---

## Troubleshooting

### "API key not found"

Set `ANTHROPIC_API_KEY` in your environment or in a `.env` file in the `kompany/` directory.

```bash
export ANTHROPIC_API_KEY=your-key-here
```

### "Company not initialized"

Run `kompany init` before sending directives:

```bash
kompany init --name "My Company" --capital 50 --goal "My product" --time-horizon "6 months" --exclusions "none"
```

### "Model not available"

Your API plan may not include Opus. The CEO agent will need Opus for optimal performance. Check your Anthropic dashboard for model access.

### Database issues

The SQLite database is created at the path specified by `KOMPANY_DB_PATH` (defaults to `./kompany.db` in the current directory). If you run `kompany` from different directories, it may create separate databases. Use an absolute path in `KOMPANY_DB_PATH` to avoid this.

### Tests failing

```bash
cd kompany
source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest tests/ -v
```

All tests should pass. If not, ensure you're running Python 3.11+ and have the latest dependencies installed.
