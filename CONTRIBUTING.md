# Contributing to Kompany

Thanks for your interest in contributing. This project is open to improvements across the engine, agents, interfaces, and documentation.

## How to Contribute

### Reporting Issues

- Use [GitHub Issues](https://github.com/Fei2-Labs/Kompany/issues) for bugs, feature requests, and questions
- Include your company stage profile and the directive that triggered the issue
- Include the full error output if applicable

### Contributor License Agreement (CLA)

Kompany Core is AGPL-3.0 and dual-licensed: the same code also ships in
commercially licensed builds for [Kompany Pro](docs/why-agpl.md) subscribers.
For your contribution to be includable in both, we ask every contributor
to sign a lightweight CLA (one-time, via the CLA bot comment on your
first PR). You keep your copyright; you grant Kompany the right to
license your contribution under the project's licenses. PRs cannot be
merged before the CLA is signed. Rationale:
[Why AGPL?](docs/why-agpl.md).

### Pull Requests

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/your-feature`
3. Set up the dev environment (first time only):
   `cd kompany && python3 -m venv .venv && source .venv/bin/activate && pip install ../agent-core && pip install -e ".[api,mcp,dev]"`
   (`kompany` depends on the shared core in `agent-core/`, which is published on
   PyPI (0.4.0 and later is required), so install it from the checkout **first** to develop against it.)
4. Make your changes
5. Run tests: `cd kompany && source .venv/bin/activate && ./scripts/run-tests.sh -v`
   (Linux with `bubblewrap`; runs offline with a temporary HOME and clean
   environment. Online tests are separate: `./scripts/run-online-tests.sh -v`,
   default off, run only with approval. They use your current environment and
   network; the wheel compatibility tests need `uv` or the `build` module.)
6. Commit with a clear message
7. Push and open a PR against `main` (the CLA bot will prompt you on your first PR)

### What We're Looking For

- New agent personas or refinements to existing soul.yaml files
- Additional execution subagents
- Cost optimization strategies
- Memory system improvements
- New interface adapters (Slack, Discord, etc.)
- Documentation improvements

### Support the Project

If you find Kompany useful, consider [buying me a coffee](https://buymeacoffee.com/clarezoe).

## Repo hygiene — public vs private

This is the **public** repo. It holds only what a user needs to run/build
Kompany and what a contributor needs to understand/extend it: code, tests,
usage docs, engine architecture docs, technical ADRs.

Business strategy, pricing, fundraising, roadmap, customer data, and the
maintainer's private dev tooling live in a **separate private repo** and
must never be committed here. A `pre-commit` hook enforces this:

```bash
git config core.hooksPath .githooks   # enable once per clone
```

It blocks staged content matching a high-signal denylist (`scripts/check-sensitive.sh`)
and runs `gitleaks` on staged changes. Maintainers keep the private part of
the denylist in the private repo; `KOMPANY_SENSITIVE_PATTERNS` points at the file.
Without it, the hook checks the generic patterns only and says so. A genuine false positive can pass
with `ALLOW_SENSITIVE=1 git commit …`.
