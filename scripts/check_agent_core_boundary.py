#!/usr/bin/env python3
"""Enforce the import boundary between the shared core and Kompany (ADR-0012).

Fails if
  * fei2_agent_core (source or tests) imports anything from `kompany`;
  * fei2_agent_core source imports anything outside the standard library
    (it has zero runtime dependencies);
  * `kompany` (source or tests) imports `fei2_agent_core` — Kompany adopts the
    core in phase 3, not before; or
  * the core's pyproject declares runtime dependencies.

Imports are found by parsing, so strings and comments never trigger it. Dynamic
imports with a literal module name — importlib.import_module("x"), import_module("x"),
__import__("x") — count as imports. A non-literal name cannot be resolved statically
and is not detected.
Run from anywhere: python scripts/check_agent_core_boundary.py
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE_PKG = "fei2_agent_core"


DYNAMIC_IMPORTERS = {"import_module", "__import__"}


def _dynamic_import_name(call: ast.Call) -> str | None:
    """The literal module name of importlib.import_module(...) / __import__(...), else None."""
    func = call.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    if name not in DYNAMIC_IMPORTERS:
        return None
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value and not arg.value.startswith("."):
        return arg.value
    return None


def imported_modules(path: Path) -> list[tuple[int, str]]:
    """(line, top-level module) for every absolute import in a file."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Call) and (dynamic := _dynamic_import_name(node)):
            found.append((node.lineno, dynamic.split(".")[0]))
        elif isinstance(node, ast.Import):
            found += [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module.split(".")[0]))
    return found


def python_files(base: Path) -> list[Path]:
    return sorted(p for p in base.rglob("*.py") if ".venv" not in p.parts and "node_modules" not in p.parts)


def check(root: Path = ROOT) -> list[str]:
    core = root / "agent-core"
    errors: list[str] = []
    rel = lambda p: p.relative_to(root)  # noqa: E731

    for path in python_files(core):
        in_src = "src" in path.relative_to(core).parts[:1]
        for line, top in imported_modules(path):
            if top == "kompany":
                errors.append(f"{rel(path)}:{line}: the core must not import kompany")
            elif in_src and top != CORE_PKG and top not in sys.stdlib_module_names:
                errors.append(f"{rel(path)}:{line}: non-stdlib import '{top}' in the core (zero runtime dependencies)")

    for path in python_files(root / "kompany"):
        for line, top in imported_modules(path):
            if top == CORE_PKG:
                errors.append(f"{rel(path)}:{line}: kompany must not import {CORE_PKG} yet (adoption is phase 3)")

    project = tomllib.loads((core / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project.get("dependencies"):
        errors.append(f"agent-core/pyproject.toml: runtime dependencies must be empty, got {project['dependencies']}")
    return errors


def main() -> int:
    errors = check()
    for error in errors:
        print(f"BOUNDARY VIOLATION: {error}", file=sys.stderr)
    if errors:
        return 1
    print(f"ok: {CORE_PKG} is stdlib-only and independent of kompany, and kompany does not import it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
