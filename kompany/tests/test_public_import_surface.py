"""Public import-surface snapshot.

Downstream code — plugin packages and the private ``kompany-pro`` repo —
imports from ``kompany.*`` by path. This test pins those paths, listed
explicitly in ``public_import_surface.txt``, so a rename or move fails CI
here instead of in an installed plugin. Fix a failure by keeping the old
path importable (a shim that re-exports from the new location), not by
editing the snapshot.

Only imports are checked, and everything listed imports with the base +
``api``/``mcp`` dependencies the CI installs; no optional extra is needed.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

import kompany.plugins.loader as loader
from kompany.plugins import ENTRY_POINT_GROUPS, discover

SNAPSHOT = Path(__file__).with_name("public_import_surface.txt")

_SHIM_HINT = (
    "Downstream code (plugin packages / kompany-pro) imports this path. "
    "A compatibility shim is needed: keep the old path importable (re-export "
    "from the new location) and ship the rename as a deprecation, or make a "
    "plugin-contract major bump with coordinated plugin releases (ADR-0002). "
    "Do not just edit tests/public_import_surface.txt."
)


def _load_snapshot() -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for raw in SNAPSHOT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], [])
        else:
            assert current is not None, f"{SNAPSHOT.name}: entry before any [section]: {line!r}"
            current.append(line)
    return sections


SNAPSHOT_DATA = _load_snapshot()
IMPORT_PATHS = SNAPSHOT_DATA["plugin-api"] + SNAPSHOT_DATA["kompany-pro"]


def test_snapshot_is_populated():
    assert {"plugin-api", "entry-point-groups", "discover-kinds", "kompany-pro"} <= set(SNAPSHOT_DATA)
    assert all(SNAPSHOT_DATA[name] for name in SNAPSHOT_DATA)
    assert len(IMPORT_PATHS) == len(set(IMPORT_PATHS)), "duplicate entries in the snapshot"


@pytest.mark.parametrize("path", IMPORT_PATHS)
def test_public_import_path_resolves(path: str):
    module_name, _, attr = path.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        pytest.fail(f"public import path broke: module {module_name!r} cannot be imported ({exc!r}). {_SHIM_HINT}")
    if not attr:
        return
    if hasattr(module, attr):
        return
    try:  # `from pkg import submodule`
        importlib.import_module(f"{module_name}.{attr}")
        is_submodule = True
    except ImportError:
        is_submodule = False
    assert is_submodule, (
        f"public import path broke: `from {module_name} import {attr}` no longer works "
        f"({module_name!r} has no {attr!r}). {_SHIM_HINT}"
    )


@pytest.mark.parametrize("group", SNAPSHOT_DATA["entry-point-groups"])
def test_entry_point_group_declared_and_scanned(group: str, monkeypatch):
    assert group in ENTRY_POINT_GROUPS, (
        f"plugin entry-point group {group!r} disappeared from kompany.plugins.ENTRY_POINT_GROUPS. "
        f"Installed plugins register under it. {_SHIM_HINT}"
    )
    scanned: list[str] = []

    def spy(*, group: str):
        scanned.append(group)
        return []

    monkeypatch.setattr(loader, "entry_points", spy)
    discover(include_workspace=False)
    assert group in scanned, (
        f"discover() no longer scans entry-point group {group!r}; plugins registered under it "
        f"would silently stop loading. {_SHIM_HINT}"
    )


@pytest.mark.parametrize("kind", SNAPSHOT_DATA["discover-kinds"])
def test_discover_returns_kind(kind: str):
    found = discover(include_workspace=False)
    assert kind in found, (
        f"discover() result lost the {kind!r} key that plugins and their tests index. {_SHIM_HINT}"
    )
