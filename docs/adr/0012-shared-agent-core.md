# ADR-0012: Shared agent core (`fei2-agent-core`) — contracts first, no big-bang move

**Status:** Accepted (2026-12-22)
**Deciders:** Founder (solo), recorded from the tracking issue ([#167](https://github.com/Fei2-Labs/Kompany/issues/167))
**Contract:** no change — this ADR adds no code, no package and no license file. It
records scope and decisions for phases 0–1; the plugin contract
([ADR-0002](0002-plugin-contract-design.md)) is untouched and is protected by the
import-surface snapshot test that lands with this ADR.
**Implementation:** none yet. Phase 1 safety net: `kompany/tests/test_public_import_surface.py`,
`kompany/tests/public_import_surface.txt`.

## Context

Kompany (company operations) and [Keel](https://github.com/Fei2-Labs/keel-core)
(project management) each maintain their own agent harness: roles, assignment,
permissions, memory, KPIs, cost tracking and executor adapters. The two are
drifting, and every capability has to be built, fixed and secured twice.

Several open Kompany issues describe work that belongs to the shared harness
rather than to Kompany alone, and would otherwise be implemented once per product:

| Issue | Topic | Shared concept |
|---|---|---|
| #160 | Verified workspace Owner authorization for sensitive decisions | `Principal` |
| #161 | Preserve verified message origin and delegation across integrations | `Origin` |
| #162 | Least privilege for agents and approval policies | `Grant` / `PolicyDecision` |
| #163 | Accountable audit evidence for directives and approvals | `EvidenceEvent` |
| #166 | Evidence-based agent performance / KPI evaluation | `MetricPolicy` |

Related: #155 / #156 (webhook on task assignment) fire `task.assigned` only after the
task is already ACTIVE, which is too late for an external agent to claim it; the
shared `WorkItem` + `Claim` model fixes the ordering (phase 6).

The goal is a single harness in which a third-party agent or bot can fill any role
under the same rules as a native agent, while each product stays independently
installable and keeps its own domain logic, storage and UI.

## Decision

### 1. A shared core, named `fei2-agent-core` (working name)

The name is a working name and may change before first publication; nothing
downstream should hard-code it until phase 2 ships.

### 2. Separately published sub-package inside this repo

The core lives in this repository as its own distributable package, not as a
module of `kompany` and not in a third repo. Keel depends on the published
package, not on Kompany.

### 3. Apache-2.0 for the core; Kompany stays AGPL-3.0

The core is the part Keel and third-party agent authors must be able to depend on
without AGPL obligations. Kompany itself, and its dual-licensing/CLA model, are
unchanged. The package carries its own license file when it is created in phase 2;
**no license file is changed by this ADR.** Contributions to the core are covered by
the same CLA.

### 4. Contracts first, extract only what is cleanly separable

Define the contracts and a contract test kit first; move code only where it
separates cleanly; replace entangled code behind interfaces over time. No
big-bang move. Each phase needs owner approval to start, with an explicit exit gate
and rollback.

### 5. The core's concept list — and nothing else

- `Principal` — a verified actor
- `RoleSpec`
- `Seat` — role ↔ executor binding: native / external / human
- `WorkItem` + `Claim` + `Receipt` — claim **before** execution, with lease and
  idempotency key
- `Grant` / `PolicyDecision`
- `Origin` — the relay chain of a message
- `MemoryRecord` + `MemoryStore`
- `EvidenceEvent` + `MetricPolicy`
- `CostEvent` + `CostSink`
- `ExecutorAdapter` — native LLM, CLI harnesses, external bots

The core contains pure data models, protocols, rules, in-memory reference
implementations and a contract test kit. It has no dependency on either product,
on any database, or on any UI. A new concept is admitted only when **both**
products need it.

### 6. Boundaries

**Stays in Kompany:** ticker, `ProjectRunner`, harness executor, `engine_parts`,
ledger, revenue projects, debates, soul content, SQLite schema.

**Stays in Keel:** PM tools, artifacts, project templates, memory-layer content and
SOPs.

**Out of scope for v1:**

- merging UIs, CLIs, APIs or databases;
- moving ticker / executor / engine into the core;
- a standalone coordination service;
- changing soul content or Keel memory layers;
- migrating existing data.

### 7. Phasing

0 Decisions & guardrails (this ADR) · 1 Safety net (import-surface snapshot test in
Kompany; `evals/smoke` CI in Keel) · 2 Core skeleton & contract tests · 3 Kompany
adopts the clean parts (LLM providers + CLI runners, soul loader → `RoleSpec`,
AutonomyGate pure policy → `PolicyDecision`, split `ToolContext`) · 4 Keel adopts ·
5 Governance built once (#160–#163, #166) · 6 Bring your own agent. The tracking
issue is authoritative for phase scope and exit gates.

## Consequences

- **Import shims are mandatory.** Whenever code moves into the core (phase 3), the
  old `kompany.*` import path stays importable as a shim, because installed plugin
  packages and the private `kompany-pro` repo import those paths. The
  `kompany.plugins.*` contract and entry-point group names are unchanged.
  `kompany/tests/test_public_import_surface.py` is the guard: it fails with the broken
  path and a note that a shim is needed. Its snapshot
  (`public_import_surface.txt`) is an explicit, reviewable list that is extended —
  never trimmed to make a change pass.
- **Plugin compatibility needs coordination.** Plugin packages pin
  `kompany>=X.Y,<X.(Y+1)`; any plugin-visible change (for example splitting
  `ToolContext` into generic and Kompany-service parts) ships additively with the
  old shape kept, and any removal is a contract major bump with coordinated plugin
  releases.
- **Desktop bundling must include the new package.** The PyInstaller sidecar
  (`kompany/build_sidecar.sh`, `build_desktop.sh`) and the Tauri build must bundle
  `fei2-agent-core`; the desktop build starting is a phase 3 exit gate.
- **No permanent dual-write.** Each capability has one authoritative source. While a
  capability migrates, a temporary bridge is allowed, but the old path is deleted
  after verification (for cost, the ledger stays authoritative and the core's
  `CostSink` hook writes back to it, so ledger totals do not change).
- **Issues #160–#163 and #166 are implemented once, in the core** (phase 5), then
  wired into both products, instead of being built Kompany-only first.
- **Risk of the core becoming a third product** is bounded by the concept list above
  and the "both products need it" admission rule.
- **Rollback:** until phase 3 adopts code, nothing in Kompany depends on the core, so
  phases 0–2 can be dropped with no product effect.

## Amendments

### 2026-12-22 — name final; published to PyPI

Decision §1 called `fei2-agent-core` a working name. That is superseded: the
distribution name **`fei2-agent-core`** is final. The core is published publicly on PyPI
(first release 0.1.0, tag `agent-core-v0.1.0`) through
`.github/workflows/publish-agent-core.yml`, a manual workflow using PyPI trusted
publishing. Kompany itself stays GitHub-Release-only (`release.yml` is unchanged). The
original text above is left as written.

### 2026-12-23 — LLM providers moved in; model SDKs are optional extras

Phase 3 step 3 moves Kompany's model API provider layer into the core
(`fei2_agent_core.llm`, 0.3.0): the Anthropic, OpenAI / OpenAI-compatible and CLI-backed
provider transports, the model catalog and pricing table, and the CLI child-environment
scrub. They are the transport under the "native LLM" `ExecutorAdapter`; no new concept is
added. `LLMClient`, structured output, the watchdog, cost tracking and OAuth credential
storage stay in Kompany.

Owner decision: **the core's base install keeps zero runtime dependencies.** The model SDKs
are optional extras (`fei2-agent-core[anthropic]`, `[openai]`, same version ranges as
Kompany), imported lazily inside the provider that uses them; using a provider without its
extra fails with a `pip install 'fei2-agent-core[...]'` message. The boundary check allows
exactly those two SDKs, only inside functions, only while the extra is declared. Decision §5
("no dependency on … any database, or on any UI") is unchanged; the wording "stdlib only"
now means *at import time and in the base install*. The original text above is left as written.

### 2026-12-23 — approval policy and a generic tool context moved in

Phase 3 step 4 (core 0.4.0) adds two things the products share, both inside existing concepts:

- **Approval tiers as policy** (`Grant` / `PolicyDecision`). `decide_approval(tier, estimated_cost, thresholds, paid)` takes a risk tier (`auto` / `notify-after` / `approve-before`) and returns a `PolicyDecision`. `PolicyDecision` gains an optional `outcome` (`allow`, `allow_then_notify`, `needs_approval`, `deny`) so "held for a human" is distinguishable from "refused"; read it through `effective_outcome`. The field stores only what goes beyond the default for `allowed`, so existing decisions — and `dataclasses.replace` flipping `allowed` — are unchanged. Kompany's `AutonomyGate` delegates to it and keeps every public method and boolean result; founder rules (`check_rules`) and Kompany's tier names (`auto` / `ceo` / `master`) stay in Kompany, mapped onto the core tiers. Keel uses the same function for `code_run`, file writes and external actions in phase 4.
- **A generic tool context.** The core defines `ToolContext` as a `typing.Protocol` (run id, workspace id, project id, optional `CostSink`, `MemoryStore`, grants) and a frozen `BasicToolContext`. Kompany's plugin `ToolContext` is **not changed at all**: a dataclass base would reorder its fields and break positional construction, and adding properties to it would claim attribute names that plugin subclasses and instances may already use. Instead `kompany.plugins.core_context.as_core_context(ctx)` builds the core view next to it. This is an additive plugin-contract minor (1.4.0), with the old shape kept as the Consequences above require; see `docs/context/plugin-contract.md` "1.4.0 additions".

The original text above is left as written.
