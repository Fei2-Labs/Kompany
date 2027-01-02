# Plugin Contract

Status: v1.6.0 (1.0.0 decided 2026-05-22; 1.1.0 additive bump 2026-09-04, see §"1.1.0 additions"; 1.2.0 additive bump 2026-09-07, see §"1.2.0 additions"; 1.3.0 additive bump 2026-09-25, see §"1.3.0 additions"; 1.4.0 additive bump 2026-12-23, see §"1.4.0 additions"; 1.5.0 additive bump 2026-12-26, see §"1.5.0 additions"; 1.6.0 additive bump 2027-01-02, see §"1.6.0 additions"). See [ADR-0002](../adr/0002-plugin-contract-design.md) for the trade-off record.

The plugin contract is the stable Core↔Pro integration surface, defined in `kompany.plugins.*`. Pro / community packages register contributions via Python entry points and pin a Core version range in their `pyproject.toml`.

## Discovery: Python entry points

Plugin packages declare contributions in their `pyproject.toml`:

```toml
[project]
dependencies = ["kompany>=0.2,<0.3"]   # pin compat Core range

[project.entry-points."kompany.workflows"]
14-day-saas-launch = "my_pro_pack.workflows:fourteen_day_launch"

[project.entry-points."kompany.souls"]
saas-compliance-officer = "my_pro_pack.souls:compliance_officer"

[project.entry-points."kompany.integrations"]
stripe = "my_pro_pack.integrations.stripe:integration"

[project.entry-points."kompany.templates"]
saas-pro-starter = "my_pro_pack.templates:saas_pro_starter"

[project.entry-points."kompany.tools"]
stripe.create_invoice = "my_pro_pack.tools.stripe:create_invoice"

[project.entry-points."kompany.judgment"]
myvendor-judgment = "my_pro_pack.judgment:provider"
```

Core discovers all installed plugins via `kompany.plugins.loader.discover()` on engine init. One-shot — restart Core to pick up newly installed plugins. No hot-reload (MVP; revisit for Cloud). Contract 1.6.0: each discovered `Integration` receives one `bind(services)` call at engine init with the same `ToolContext` a Tool gets.

Failures in a single plugin are caught and surfaced in `discover()["_errors"]` so one broken third-party wheel does not block the rest.

## Five plugin kinds

| ABC | Purpose | Shape |
|---|---|---|
| `Tool` | A callable action (e.g. `stripe.create_invoice`) | Thick: declares `side_effect` + `autonomy_tier` + `estimate_cost` so the engine wires cost ledger, AutonomyGate, audit automatically. `ToolContext.outward` (1.6.0) queues outward actions |
| `AgentSoul` | A new role (12th C-level / 6th subagent / etc.) | YAML default via `SoulAgent`; Python subclass escape hatch. Pro souls **add** new roles — never replace Core's 11 + 5 |
| `JudgmentProvider` (1.3.0) | A source of typed, calibrated verdicts | Inert by default: Core ships an abstaining provider, and off-machine providers stay behind `external_judgment_enabled`. See §"1.3.0 additions" |
| `Integration` | Connector to an external service (Stripe, Polar, Notion) | Tool source + credentials. Declares required creds; exposes Tools. Optional `bind(services)` boot hook (1.6.0) receives the engine services once |
| `Workflow` | Multi-step business recipe (e.g. `14-day-saas-launch`) | Hybrid: top-level YAML steps for engine introspection (cost preview, AutonomyGate); Python escape for complex steps |
| `Template` | Pre-bundled company starter (e.g. `saas-pro-starter`) | Extends Core's `manifest.json` schema; references workflows / souls / integrations by ID (not embedded) |

## Versioning

`kompany.plugins.__contract_version__` follows semver:

- **MAJOR** bump = breaking change (renamed/removed symbol, changed signature). Plugin authors must update their pin.
- **MINOR** bump = additive (new field with a default, new ABC, new SideEffect enum value). Plugins continue to work.
- **PATCH** bump = doc-only.

Plugin authors pin against the major in `pyproject.toml`: `kompany>=0.2,<0.3`. When Core's contract major bumps, `pip install -U kompany` is blocked until the Pro plugin publishes a compatible release. Loud, intentional, at install time — not silent runtime breakage.

## Thick Tool contract (cost + governance)

Every Tool declares:

| Field | Type | Purpose |
|---|---|---|
| `name` | str | Dotted id, e.g. `"stripe.create_invoice"` |
| `description` | str | LLM-facing, drives agent's tool-selection decision |
| `input_schema` | Pydantic model | Validated before `execute` |
| `output_schema` | Pydantic model | Validated after `execute` |
| `side_effect` | `SideEffect` enum (`read` / `write_local` / `external_action` / `spend`) | Determines ledger + audit behavior |
| `autonomy_tier` | `AutonomyTier` enum (`auto` / `approval` / `human_only`) | Engine routes through AutonomyGate accordingly |
| `estimate_cost(inputs)` | → `CostEstimate(llm_usd, external_usd, confidence)` | Pre-execution projection — enables cost PREVIEW before the Tool runs |
| `execute(inputs, ctx)` | → output | Engine has already applied AutonomyGate by the time this runs |

The engine wraps every Tool invocation with: cost preview emit → AutonomyGate check → execute → ledger row → audit event → cost STREAM emit. Tool authors do not write any of that plumbing.

## 1.1.0 additions (additive, 2026-09-04)

All new fields default to `None` / no-op, so every 1.0.0 plugin keeps working unchanged.

| Surface | Addition | Purpose |
|---|---|---|
| `ToolContext` | optional `company_id`, `project_id`, `documents`, `artifacts`, `approvals`, `journal`, `events` | Plugins reach Core's generic stores (versioned `ProjectDocumentStore`, `ArtifactStore` + dependencies), file gates in the existing `ApprovalRequests`, write the decision journal, publish live events — instead of inventing parallel persistence/approval systems. Plugins MUST tolerate `None` (standalone loop registries do not provide them). |
| `ExecutorContext.tool_context` | same bundle for workflow `python_callable` steps | A callable step gets `ctx.tool_context.documents` etc. `None` when a bare `WorkflowRunner` is driven without the engine. |
| `Workflow.bind(engine)` | boot hook, default no-op | Called once per discovered Workflow at engine init (failures are audited as `plugin.bind_failed`, never block boot). Use it to call `engine.register_approval_effect(action_type, on_approve, on_reject)` and `engine.register_revision_handler(...)` for the gates the workflow files. |
| Engine ops | `engine.run_workflow(workflow_id, inputs, project_id=…)`, `engine.workflows_list()` | Runs a Workflow plugin with the production step executor + full `ToolContext`; audits `workflow.started/completed/failed`; publishes `workflow.cost_preview`. Exposed on CLI (`kompany workflows list|run`), REST (`GET /workflows`, `POST /workflows/{id}/run`), MCP (`kompany_workflows_list`, `kompany_workflow_run`), SDK. |
| Approval effects | `engine.register_approval_effect` | Plugin-registered post-approve / post-reject effects are consulted before the built-in chain. Effects must be idempotent: stamp `effect_applied` in the payload and return `{"status": "already_applied"}` on replay. |

Reference consumer: the branding department plugin in kompany-pro (`kompany_pro/branding`), documented in [branding-department.md](branding-department.md).

## 1.2.0 additions (additive, 2026-09-07)

| Surface | Addition | Purpose |
|---|---|---|
| Workflow YAML step `skills:` | `true` / `false` / `{scopes: [builtin\|company\|agent], limit: N, query: "<template>"}` | Selective skill injection per step (08-29 R3): trigger-word-retrieved skills of the declared scopes are prepended to the rendered prompt. Absent = no injection, so every existing workflow is byte-identical. |
| `ExecutorContext.skills` | the company `SkillStore` (or `None`) | What the step executor reads for `skills:`. `None` when a bare runner is driven without the engine. |
| `SkillStore` scopes | `scope` column: `agent` (private to the role that learned it — the default and prior behaviour), `company` (every role may retrieve it), `builtin` | Widening is an explicit act: `kompany skills scope <role> <name> company`, REST `POST /skills/{role}/{name}/scope`, MCP `kompany_skill_set_scope`, SDK; the `save_skill` chat tool accepts `scope`. A shared skill keeps its origin role and is labelled `(shared by <role>)` when injected elsewhere. |

## 1.3.0 additions (additive, 2026-09-25)

| Surface | Addition | Purpose |
|---|---|---|
| `JudgmentProvider` ABC + entry-point group `kompany.judgment` | A replaceable source of typed, calibrated verdicts: `ChoiceQuestion` / `BooleanQuestion` / `ScoreQuestion` in, `Judgment` (value + distribution + `confidence` + `abstained`) out. Defined in `kompany.core.judgment`, re-exported from `kompany.plugins`. | Kompany's existing decision layers (hard gates → heuristic gates → economy LLM judges) stay exactly as they are; this is the seam a better judgment source plugs into. See [ADR-0010](../adr/0010-judgment-provider-seam.md). |
| `external_judgment_enabled` setting (default **OFF**) | Consent gate for off-machine judgment. | A judgment call carries directives, outward copy and financial context. A provider declaring `is_external = True` is **skipped** — not an error — until the founder opts in. `is_external` defaults to `True`, so an author who forgets to declare fails closed. A local provider is unaffected. |

Three rules a provider author must know:

- **Core is complete without you.** The shipped `AbstainingJudgmentProvider` answers every question with `abstained=True`, and every caller must then use the verdict it would have produced anyway. A stock install discovers `[]` and loses nothing.
- **Failure abstains, never raises.** `judge()` catches a provider that raises, returns a non-mapping, answers the wrong kind, or omits a key, and substitutes abstentions. Judgment is an *upgrade* to a decision that already has an answer — it can never block the engine by going offline.
- **A judgment observes; it never acts.** Implementations must be side-effect free with respect to company state, and should answer all questions in one round trip (questions in one call are independent and cannot see each other's answers).

The seam was landed ahead of any provider so the surface is public API before the OSS announcement, and initially had no consumer. As of 2026-09-25 it has exactly one: the founder-tunable auto-approve check (`core/engine_parts/surfaces.py::_auto_approve_eligible`, via `core/approval_judgment.py`) consults it to (only) turn an already-eligible auto-approve into a hold — see [ADR-0011](../adr/0011-approval-routing-first-judgment-consumer.md). A test (`test_only_the_signed_off_consumer_imports_the_seam`) allow-lists that one consumer by name; wiring a second is a separate, founder-signed decision the same way this one was.

## 1.4.0 additions (additive, 2026-12-23)

| Surface | Addition | Purpose |
|---|---|---|
| `kompany.plugins.core_context.as_core_context(ctx)` | returns the shared core's generic `fei2_agent_core.ToolContext` (a `BasicToolContext`) for a plugin `ToolContext`: `run_id`, `workspace_id` (= `company_id`), `project_id`, and `cost_sink` / `memory` = `None`, `grants` = `()` | A tool written against the core's context (ADR-0012, phase 3 step 4) can be given one from a Kompany `ToolContext`. Kompany books spend through its own ledger and does not yet expose core-typed cost, memory or grant seams, so those read as absent; tools must tolerate that, as with every optional `ToolContext` seam. |

**`ToolContext` itself was unchanged by 1.4.0.** Not a field, property or method was added then: its class namespace stayed 1.1.0's, so the import path, every field's name, type and default, the positional constructor order, `dataclasses.fields()`, `isinstance`, instance attribute assignment and plugin subclasses (including subclasses that declare a field named `grants`, `memory`, `cost_sink` or `workspace_id`, with or without a `default_factory`) all behaved as before. Nothing was removed or renamed, and no plugin needed to change. (Contract 1.6.0 appends one optional field, `outward`, after the 1.1.0 fields; the earlier names, order and defaults are unchanged.)

Why an adapter and not the class: a dataclass base would put its fields before `run_id` and change positional construction and `fields()` order; and read-only properties on the class (the first attempt) broke plugins — a subclass with a `default_factory` field of the same name hit the inherited property, and `ctx.memory = store` raised `AttributeError`. A free function leaves the plugin class's namespace alone.

## 1.5.0 additions (additive, 2026-12-26)

| Surface | Addition | Purpose |
|---|---|---|
| `kompany.plugins.NoData` | exception raised by a `python_callable` step, with a short reason | Ends the run at that step. No later step runs, so no model is called without input. The run returns `status: no_data`, `ok: false`, `no_data_at` and `reason`, and is audited as `workflow.no_data`, never as `workflow.completed`. |
| `ExecutorContext.read_episode` | `(project_id) -> dict \| None`, read-only; the field is `None` without an engine | A `python_callable` step can load a project's stored episode and hand it to a later step's prompt. |

A workflow's LLM steps are plain agent calls: `tools` declared on a step or a soul are not dispatched there. Read what the model needs in a `python_callable` step and pass it on through the prompt. Raise an ordinary exception when a read fails, so the run is reported as `failed` and not as `no_data`.

## 1.6.0 additions (additive, 2027-01-02)

| Surface | Addition | Purpose |
|---|---|---|
| `ToolContext.outward` | optional `OutwardHandle` (default `None`) exposing `enqueue(channel, text, *, payload=None, action_class, deliverable_class, side_effect, estimated_cost_usd, source, idempotency_key) -> dict` | A Tool can queue an outward action through `channels.outbox.enqueue_outward` without receiving the engine object. An explicit `idempotency_key` makes re-enqueue safe: while the key is live, the existing row is returned. `None` when the host has no outward lane; plugins MUST tolerate `None`. |
| `OutwardHandle` | `kompany.plugins.OutwardHandle` (also in `kompany.plugins.contract`) | The narrow facade behind `ToolContext.outward`. |
| `channel_outbox.payload` | optional JSON `payload` column + `enqueue_outward(..., payload=None)` | Carries structured action data (title, media references, per-platform fields) from enqueue to `OutwardExecutor.execute`. Rows without a payload stay `None` and behave as before. |
| `Integration.bind(services)` | boot hook, default no-op | Called exactly once per engine load after discovery with the same `ToolContext` a Tool receives (including `outward`). Lets an Integration keep its own store instead of a host module-level `configure(...)`. Failures are audited as `plugin.bind_failed` and never block boot; integrations that do not override it load unchanged. |
| `OutwardExecutor.execute(action, ctx=None)` | structured `payload` on the queue row + optional `ToolContext` second argument | The lane still resolves auto/gated and runs every pre-flight gate before calling the executor (none of the new fields bypass approval). When `execute` accepts a second argument (or keyword-only `ctx`), the lane passes a `ToolContext` so the executor can look up the approved content version/credentials and write results back without global state. One-argument `execute(self, action)` executors keep working unchanged. |

## Workspace artifacts — the evolution lane (2026-09-07)

A third source of souls and workflows next to builtin and Pro: `<data_dir>/artifacts/{souls,workflows,plugins}/`, a git repo the engine creates on demand (`core/artifact_evolution/workspace.py`). The plugin loader merges it **last** (`discover(data_dir)` → builtin → Pro → workspace) and refuses any role or `workflow_id` already taken, so an evolved artifact can extend the company but never shadow a Core or Pro one; the reserved-role guard applies unchanged. Workspace workflows resolve in `workflows_registry` and run through `engine.run_workflow` like any other; `plugins/` scaffolds are listed, never imported — executable code stays in the isolated extension layer. Every change to the workspace is a commit; `git revert` is the undo. Restart is the reload boundary.

**Evolving them (R2, 2026-09-07)** — `engine.evolution_propose(kind, target, instruction)` (CLI `kompany evolve propose`, REST `POST /evolution/propose`, MCP `kompany_evolution_propose`, SDK): one structured economy-tier LLM call returns the complete new YAML; `core/artifact_evolution/tiers.py` refuses reserved roles, shadowed ids, role/id changes, `python_callable` steps and malformed documents (status `rejected`, nothing written); the file is written as **one commit**, the doctor runs, and a failing node (other than `llm`) reverts the commit (status `reverted`). Privilege changes are flagged loudly in the audit log (`artifact_evolution.privilege_flag`: `allowed_tools_expansion`, `model_tier_apex`, `non_auto_step`, `cost_estimate_jump`, `new_step_tool`) and a notification is sent for every applied/reverted proposal. Full-auto by founder decision; `kompany evolve revert <id>` is the post-hoc undo. `artifact_evolution_daily_cap_usd` (default $2) halts new proposals; `artifact_evolution_enabled=false` turns the lane off. Every proposal is a row in `artifact_proposals` with commit, diff stat, doctor verdict, flags and cost.

**Incubating a plugin (R4, 2026-09-07)** — `evolution_propose("plugin", "<id>", instruction)`: the same one-call proposer returns an `IncubatedPlugin` (manifest fields + stdlib-only `main.py` defining `run(job, host)` + optional soul YAML). `core/artifact_evolution/incubation.py` refuses code that does not parse, has no `run`, imports `os/sys/subprocess/socket/shutil/pathlib/importlib/ctypes`, or calls `open/exec/eval/__import__`; refuses an invalid manifest, a reserved-role soul, and re-scaffolding without a version bump. The scaffold lands in `artifacts/plugins/<id>/` as one commit and is handed to the extension layer (`extension_install`): copied into `<data_dir>/extensions/`, Core range checked, **`extension_activate` card filed** — incubated code never runs before the founder approves, and then only in the isolated worker with the declared capabilities. New tools / network / credentials / budget are flagged (`capability_*`, `budget_increase`); doctor failure or an install refusal reverts the scaffold and removes the extension row.

The **doctor is the self-test gate** for this lane: `kompany doctor` now also checks that every soul and workflow (builtin, Pro, workspace) loads, that plugin discovery had no errors, that the ledger's running balance matches its entries, and that the artifact workspace has no uncommitted changes. Each run is persisted to `<data_dir>/doctor/last.json` (+ `history.jsonl`), runs automatically on daemon boot and after an extension install, and mirrors any failing node as one `doctor_failed` health event that resolves itself on the next clean run. Proposal → apply → doctor → auto-revert (R2) and plugin incubation (R4) build on exactly this: they will be the only writers of the workspace besides the founder.

## Customer extensions — the four-layer model (2026-09-05)

Vendor plugins (above) are layer 2. Layer 3 is code the **customer** installs into their own instance, which a vendor release must never overwrite and which never runs inside the Core process:

| Layer | Writer | Where | Vendor update touches it? |
|---|---|---|---|
| 1 Immutable Core | GitHub release only (Stage C) | `/opt/kompany/releases/<v>` (read-only to the daemon) | replaces it |
| 2 Vendor Pro | Pro release, entry points | Python environment | replaces it |
| 3 Customer evolution | the founder | `<data_dir>/extensions/<id>/{pkg/<version>,data}` + tables `extensions`, `extension_runs` | **never** |
| 4 Proposal workspaces | self-update pipeline | `<data_dir>/self_update/repo` | never imported by the daemon |

**Manifest** (`extension.json`, `core/extensions/manifest.py`): `id`, `name`, `version`, `owner` (`customer`/`vendor`), `origin`, `entrypoint` (a `.py` exposing `run(job, host)`), `core_api` (Core version range, same role as Pro's `kompany>=0.1,<0.2` pin), `capabilities` (`tools`, `paths`, `network`, `credentials`, `budget_usd` — all opt-in, empty = denied), `data_migration_version`, `rollback_to`, `sha256`.

**Lifecycle** (`engine.extension_install / extensions_list / extension_show / extension_run / extension_set_enabled / extension_remove`, same dict on CLI `kompany extensions …`, REST `/extensions…`, MCP `kompany_extension*`, SDK): install copies the package into the customer layer, verifies the hash, checks `core_api`, and files an `extension_activate` approval card — executable code never runs before the founder approves (memories / skills / declarative workflows keep evolving automatically). Remove is a status; packages and data stay on disk for rollback.

**Isolation** (`core/extensions/worker.py`): each run is a child `python -I -S` process (no site-packages, no ambient env, scrubbed environment, private cwd, CPU/time limits). The extension talks to the engine only through `host.tool / read / write / fetch / credential / log`; every call is checked against the manifest by the parent. Undeclared → `PermissionError` in the extension, a `denied` entry on the run, an `extension.capability_denied` audit row. Tools go through the normal engine gate (`execute_tool` for read-only, `propose_action` for anything else, capped by `budget_usd`); credentials are broker leases (metadata only, no plaintext). OS-level sandboxing of the child's own file/network syscalls is a follow-up; today the boundary is process + stdlib-only + host allowlists.

**Compatibility** (plan step 4): at boot and before every run, `core_api` is checked against the running Core version. Incompatible → status `blocked`, one `extension_incompatible` health event, doctor "Extensions" warns — nothing is deleted, and the block lifts by itself when a compatible Core runs. A source checkout (`0.0.0+unknown`) never blocks.

**Backup**: `kompany export` bundles the whole `extensions/` tree next to the database, so a restore brings the customer layer back without any vendor download; `kompany backup` covers the tables.

Deferred until a first real extension exists: overlap-resolution UX (keep local / switch to vendor / compare).

## AgentSoul YAML schema (sketch)

```yaml
role: saas_compliance_officer       # must be unique across all installed plugins
display_name: SaaS Compliance Officer
tier: c_level                       # or "subagent"
squad: governance                   # c_level only
model_tier: primary
personality:
  tone: cautious, precise
  decision_style: risk-averse, evidence-led
  priorities:
    - PCI scope minimization
    - SOC2 audit readiness
debate_behavior:
  participates: true
  challenges: [cto, cpo]            # which Core roles this soul may challenge
allowed_tools:
  - stripe.*                        # glob over Tool names
  - audit.*
  - "!*.spend"                      # negative glob: never call spend tools
```

The engine's `SoulAgent` runtime reads this YAML, builds the system prompt, restricts tool calls per `allowed_tools`, and participates in debate per `debate_behavior`. Override `AgentSoul.run` only if YAML cannot express the behavior.

## Workflow YAML schema (sketch)

```yaml
workflow_id: 14-day-saas-launch
display_name: 14-day SaaS Launch
steps:
  - id: day1_define_icp
    agent_role: cpo
    tool_calls: [notion.create_page]
    inputs_from: company_state
    cost_estimate_usd: 0.30          # LLM-side; engine sums these
    autonomy_tier: auto
  - id: day3_landing_page
    agent_role: cto
    python_callable: ship_landing    # escape hatch — points to function in plugin
    autonomy_tier: approval
  - id: day7_stripe_setup
    agent_role: cfo
    tool_calls: [stripe.create_product, stripe.create_price]
    autonomy_tier: approval          # any "spend"-class tool forces this
```

Engine computes `estimate_cost()` as sum-of-step + applies AutonomyGate per step before invoking. Steps with `python_callable` are opaque to cost preview — workflow author must populate `cost_estimate_usd` manually for those.

**Declared inputs (2026-09-06, additive — contract stays 1.1.x).** An optional top-level `inputs:` list names the `{placeholder}` values the prompt templates expect. Prompt placeholders must be a subset of declared inputs plus prior step ids (Core's built-in YAMLs are tested for this). A YAML without the block still loads; its explicit inputs pass through unvalidated.

```yaml
inputs:
  - name: idea                       # required; unique
    description: One-sentence description of the business idea
    required: true                   # default true
    example: "Weekly meal-prep kits for night-shift nurses"
  - name: budget_remaining_usd
    description: Cash left in the company ledger
    required: false
    source: company.budget_remaining_usd   # engine auto-fill (table below)
    default: 0                       # used when source is unavailable
```

Resolution per input, before `run_scope` / audit / any LLM call: explicit value > `source` auto-fill > `default`. A `required` input still unresolved raises `WorkflowInputsMissing` (CLI exit 1 with an example `--json-inputs`; REST 422; MCP `{"error": "workflow_inputs_missing", ...}`). `run_workflow(dry_run=True)` returns the resolved inputs plus every rendered prompt with zero spend.

| `source` | Resolves to |
|---|---|
| `company.budget_remaining_usd` | `Ledger.get_balance()` |
| `company.spend_last_7d_usd` | `Ledger.spent_in_window(days=7)` — expenses, positive magnitude |
| `company.revenue_last_7d_usd` | `Ledger.revenue_in_window(days=7)` — `income` rows excluding founder deposits; `0.0` when none |
| `company.new_customers_last_7d` | `0` (not tracked yet; prompts must say so, never fabricate) |
| `company.revenue_target_usd` | `engine.get_targets().revenue_target` (`agreed` else founder) |
| `company.customer_target` | `engine.get_targets().customer_target` (may be `None` → default) |
| `company.deadline` | `engine.get_targets().deadline` (may be `None` → default) |
| `company.name` / `company.goal` | company config |

Unknown `source` strings resolve to `None` (fall back to `default` / missing) so a plugin can declare a source that a newer Core will learn to fill.

**Approval-tier steps (2026-09-05).** A step with `autonomy_tier: approval` pauses the run: the engine files a `workflow_step` card in the existing inbox carrying the checkpoint (workflow id, step id, inputs, prior outputs, remaining steps, prompt preview, step cost). Approving resumes the run at that step — only that step is treated as `auto`, later approval steps pause again; rejecting stops the run (`workflow.cancelled` audit). The effect is idempotent (`effect_applied`). `run_workflow` returns `status: paused` + `approval_id` instead of a completed result.

## Template extension (over Core `manifest.json`)

Pro Template manifests use the existing Core schema plus three new fields:

```json
{
  "id": "saas-pro-starter",
  "name": "SaaS Pro Starter",
  ...                                  // all Core fields unchanged
  "bundled_workflow_ids": ["14-day-saas-launch", "weekly-trial-conversion-review"],
  "enabled_pro_soul_ids": ["saas_compliance_officer"],
  "required_integration_ids": ["stripe", "notion"]
}
```

The engine's `Templates` service learns to discover Pro templates via the entry-point loader (in addition to packaged Core templates) and apply them by:
1. Writing standard Core company_config fields
2. Activating the listed Pro souls + workflows
3. Prompting the operator to fill credentials for required integrations
4. Recording a `template.applied` audit event

## What's NOT in 1.0.0

Deferred (additive bumps when needed):
- Hot-reload — restart required
- Integration `context_provider` hook (passive state visible to agents per turn)
- Integration `scheduled_task` hook (cron-style background sync)
- Plugin marketplace / signature verification
- Multi-tenant Cloud sandbox semantics

## Cross-references

- ABCs: `kompany/src/kompany/plugins/contract.py`; judgment seam in `kompany/src/kompany/core/judgment.py`
- Loader: `kompany/src/kompany/plugins/loader.py`
- Tests: `kompany/tests/test_plugins_contract.py`, `kompany/tests/test_plugin_contract_outward.py`, `kompany/tests/test_outward_lane.py`, `kompany/tests/test_engine_workflows.py`, `kompany/tests/test_documents_store.py`, `kompany/tests/test_artifacts_store.py`, `kompany/tests/test_extensions.py`, `kompany/tests/test_judgment_seam.py`
- Decisions: [ADR-0002](../adr/0002-plugin-contract-design.md), [ADR-0010](../adr/0010-judgment-provider-seam.md)
- Boundary: the README "Open Core — Core / Pro / Cloud" section
