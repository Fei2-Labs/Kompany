#!/usr/bin/env python3
"""Enforce the import boundary between the shared core and Kompany (ADR-0012).

Fails if
  * fei2_agent_core (source or tests) imports anything from `kompany`;
  * fei2_agent_core source imports anything outside the standard library
    (it has zero runtime dependencies) — except the model SDKs in OPTIONAL_EXTRAS,
    which may be imported only lazily (inside a function) and only while the
    pyproject declares the matching optional extra;
  * the core's pyproject declares runtime dependencies.

The dependency points one way only: `kompany` may import `fei2_agent_core`
(adopted in phase 3), never the reverse.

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

# Third-party SDKs the core may import lazily, mapped to the optional extra that
# provides them (`pip install fei2-agent-core[<extra>]`). Adding a name here is a
# deliberate, reviewed act: it is the whole list of things the base install can
# need at runtime when a provider is used.
OPTIONAL_EXTRAS = {"anthropic": "anthropic", "openai": "openai"}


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
    return [(line, top) for line, top, _lazy in _imports(path)]


def _imports(path: Path) -> list[tuple[int, str, bool]]:
    """(line, top-level module, imported inside a function) for every absolute import."""
    found: list[tuple[int, str, bool]] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        if isinstance(node, ast.Call) and (dynamic := _dynamic_import_name(node)):
            found.append((node.lineno, dynamic.split(".")[0], in_function))
        elif isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name.split(".")[0], in_function) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module.split(".")[0], in_function))
        inner = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), False)
    return found


def python_files(base: Path) -> list[Path]:
    return sorted(p for p in base.rglob("*.py") if ".venv" not in p.parts and "node_modules" not in p.parts)


def check(root: Path = ROOT) -> list[str]:
    core = root / "agent-core"
    errors: list[str] = []
    rel = lambda p: p.relative_to(root)  # noqa: E731

    project = tomllib.loads((core / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared_extras = set(project.get("optional-dependencies", {}))

    for path in python_files(core):
        in_src = "src" in path.relative_to(core).parts[:1]
        for line, top, lazy in _imports(path):
            if top == "kompany":
                errors.append(f"{rel(path)}:{line}: the core must not import kompany")
            elif in_src and top in OPTIONAL_EXTRAS:
                if not lazy:
                    errors.append(
                        f"{rel(path)}:{line}: '{top}' must be imported lazily (inside the provider "
                        "that uses it), never at module level — the base install has no SDKs"
                    )
                if OPTIONAL_EXTRAS[top] not in declared_extras:
                    errors.append(
                        f"{rel(path)}:{line}: '{top}' needs the optional extra "
                        f"'{OPTIONAL_EXTRAS[top]}' declared in agent-core/pyproject.toml"
                    )
            elif in_src and top != CORE_PKG and top not in sys.stdlib_module_names:
                errors.append(f"{rel(path)}:{line}: non-stdlib import '{top}' in the core (zero runtime dependencies)")

    if project.get("dependencies"):
        errors.append(f"agent-core/pyproject.toml: runtime dependencies must be empty, got {project['dependencies']}")
    return errors


def main() -> int:
    errors = check()
    for error in errors:
        print(f"BOUNDARY VIOLATION: {error}", file=sys.stderr)
    if errors:
        return 1
    print(f"ok: {CORE_PKG} is stdlib-only (model SDKs only as lazy optional extras) and independent of kompany")
    return 0


if __name__ == "__main__":
    sys.exit(main())
