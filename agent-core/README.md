# fei2-agent-core

Shared agent-harness contracts for [Kompany](https://github.com/Fei2-Labs/Kompany) and
[Keel](https://github.com/Fei2-Labs/keel-core): who an actor is, who may claim and run
work, what they are allowed to do, what they remember, how they are measured and what
they cost. The point is that a native agent, a CLI harness and a third-party bot fill a
role under **the same rules**, and each rule is built, fixed and secured once.

- Tracking issue: [#167](https://github.com/Fei2-Labs/Kompany/issues/167)
- Decision record: [ADR-0012](https://github.com/Fei2-Labs/Kompany/blob/main/docs/adr/0012-shared-agent-core.md)
- License: Apache-2.0 (this directory only; Kompany itself is AGPL-3.0)

## Install

```bash
pip install fei2-agent-core
```

Python 3.11+, no runtime dependencies. Status: **alpha (0.1.x)** — the API may still
change between minor versions until 1.0; pin `fei2-agent-core>=0.1,<0.2`.

## What is in the package

Pure data models, `typing.Protocol` contracts, pure rule functions, in-memory reference
implementations and a contract test kit. **Standard library only** — no runtime
dependencies, no database, no UI, no import of either product (CI enforces it). Records
are frozen dataclasses with UTC-aware datetimes; anything that can be repeated carries an
idempotency key.

| Concept | Names | Rule it makes enforceable |
|---|---|---|
| `Principal` | `Principal`, `PrincipalKind` | a verified actor; only an OWNER principal can be an owner approver |
| `RoleSpec` / `Seat` | `RoleSpec`, `Seat`, `SeatKind` | a seat binds a role to a native, external or human actor |
| `WorkItem` + `Claim` + `Receipt` | `WorkItem`, `Claim`, `Receipt`, `ClaimResult`, `WorkStore`, `InMemoryWorkStore`, `run_claimed` | claim **before** execution; one winner; lease expiry; only the holder releases; a receipt is recorded once |
| `Grant` / `PolicyDecision` | `Grant`, `ApprovalKind`, `PolicyDecision`, `decide`, `scope_covers` | default deny; expired, out-of-scope or changed requests are not covered |
| `Origin` | `Origin`, `owner_approval_decision`, `owner_grant_from_origin`, `ApprovalRefused` | a relayed message never becomes an owner approval; an owner approves only inside their own workspace |
| `MemoryRecord` + `MemoryStore` | `MemoryRecord`, `MemoryScope`, `ScopeKind`, `Provenance`, `Visibility`, `MemoryStore`, `InMemoryMemoryStore` | recall never returns a record outside the caller's scopes |
| `EvidenceEvent` + `MetricPolicy` | `EvidenceEvent`, `EvidenceOutcome`, `MetricPolicy`, `MetricResult`, `MetricStatus` | zero samples is `unknown`, never a pass |
| `CostEvent` + `CostSink` | `CostEvent`, `CostSink`, `InMemoryCostSink` | a duplicate cost is recorded once |
| `ExecutorAdapter` | `ExecutorAdapter`, `InMemoryExecutor` | receipts are attributed to the claim and keyed by it |

The concept list is the one in ADR-0012, and nothing else.

## What stays in the products

**Kompany:** ticker, `ProjectRunner`, harness executor, `engine_parts`, ledger, revenue
projects, debates, soul content, SQLite schema.

**Keel:** PM tools, artifacts, project templates, memory-layer content and SOPs.

Out of scope for v1: merging UIs, CLIs, APIs or databases; moving the ticker, executor or
engine into the core; a standalone coordination service; migrating existing data.

## Running the contract kit against your implementation

`fei2_agent_core.testing` ships the contract checks. Each registry maps a check name to a
plain function that raises `AssertionError` when your implementation breaks a rule, so it
runs under pytest, unittest or a bare loop. Stateful contracts take a factory returning a
fresh instance:

```python
import pytest
from fei2_agent_core.testing import COST_SINK_CHECKS, MEMORY_STORE_CHECKS, WORK_STORE_CHECKS

@pytest.mark.parametrize("name", WORK_STORE_CHECKS)
def test_sqlite_work_store(name):
    WORK_STORE_CHECKS[name](lambda: SqliteWorkStore(":memory:"))

@pytest.mark.parametrize("name", MEMORY_STORE_CHECKS)
def test_file_memory_store(name, tmp_path):
    MEMORY_STORE_CHECKS[name](lambda: FileMemoryStore(tmp_path / "mem"))
```

| Registry | Factory returns | Covers |
|---|---|---|
| `WORK_STORE_CHECKS` | a fresh `WorkStore` | concurrent claim wins once (real threads), lease expiry, release, duplicate receipt once, claim-before-execution, a retry never re-runs the work, skewed or out-of-order caller clocks cannot double-win |
| `MEMORY_STORE_CHECKS` | a fresh `MemoryStore` | out-of-scope memory never returned, private visibility, idempotent put |
| `COST_SINK_CHECKS` | a fresh `CostSink` | duplicate cost recorded once (also under threads) |
| `EXECUTOR_CHECKS` | an `ExecutorAdapter` | receipt matches item, claim and holder; key stable per claim |
| `GRANT_CHECKS` | *(none)* — `decide_fn=` | expired grant refused, out-of-scope refused, changed request not covered, owner grant dies when ownership changes |
| `ORIGIN_CHECKS` | *(none)* — `owner_grant=` | relay never becomes owner approval; cross-workspace owner approval refused |
| `METRIC_CHECKS` | *(none)* — `evaluate=` | zero samples is unknown, hard failures, duplicates counted once |

Rule contracts run against the reference functions by default; call
`GRANT_CHECKS[name](decide_fn=my_decide)` to test your own implementation (a custom `decide` must accept the `workspace_owner_of=` keyword).

An implementation's concurrency guarantee has to hold in the implementation (a unique
constraint, a transaction, a file lock), not only in the kit: the work-store check races
16 threads on one item and fails unless exactly one wins.

## Admission rule

A new concept enters the core only when **both** Kompany and Keel need it. Anything
needed by one product stays in that product. If a change seems to need a concept that is
not in the table above, open an issue on #167 first rather than adding it.

## Development

```bash
pip install "./agent-core[test]"   # from the repository root
python -m pytest agent-core/tests -q
python scripts/check_agent_core_boundary.py
python -m pytest scripts/test_check_agent_core_boundary.py -q
```

## Releasing

Releases are a deliberate, human-initiated action, like Kompany's own
(`.github/workflows/release.yml`), but independent of it: the core is published to
[PyPI](https://pypi.org/project/fei2-agent-core/), while Kompany itself stays
GitHub-Release-only.

1. Bump `version` in `agent-core/pyproject.toml` and `__version__` in
   `src/fei2_agent_core/__init__.py` through an ordinary reviewed PR.
2. After it merges, run the **Publish fei2-agent-core** workflow
   (`.github/workflows/publish-agent-core.yml`, `workflow_dispatch`) from `main`.

The workflow runs the core's tests and the boundary check, refuses to run if the tag
already exists, builds the sdist and wheel from `agent-core/` only, checks that the wheel
contains `py.typed`, `LICENSE` and `NOTICE` and imports in a clean venv, attests build
provenance, then publishes to PyPI with trusted publishing (OIDC, GitHub environment
`pypi`; no API tokens). Only after a successful publish does it tag the commit and create
the GitHub release.

**Tag scheme:** `agent-core-v<version>` (for example `agent-core-v0.1.0`), kept apart from
Kompany's `v<version>` and `desktop-v<version>` tags. The GitHub release for it is never
marked "latest", so Kompany's latest release is unaffected. Verify an artifact with
`gh attestation verify <file> --repo Fei2-Labs/Kompany`.

Contributions are covered by the repository CLA ([CONTRIBUTING](https://github.com/Fei2-Labs/Kompany/blob/main/CONTRIBUTING.md)).
