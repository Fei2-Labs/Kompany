"""Tests for scripts/check_agent_core_boundary.py (run from CI's agent-core job)."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("check_agent_core_boundary.py")
spec = importlib.util.spec_from_file_location("check_agent_core_boundary", SCRIPT)
boundary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boundary)

CLEAN_PYPROJECT = '[project]\nname = "fei2-agent-core"\ndependencies = []\n'


def make_tree(tmp_path: Path, *, core_src="", core_tests="", kompany_src="", pyproject=CLEAN_PYPROJECT) -> Path:
    files = {
        "agent-core/pyproject.toml": pyproject,
        "agent-core/src/fei2_agent_core/mod.py": core_src,
        "agent-core/tests/test_x.py": core_tests,
        "kompany/src/kompany/mod.py": kompany_src,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def test_the_real_repository_is_clean():
    assert boundary.check() == []


def test_a_clean_tree_passes(tmp_path):
    root = make_tree(tmp_path, core_src="import json\nfrom . import sibling\n", kompany_src="import json\n")
    assert boundary.check(root) == []


@pytest.mark.parametrize(
    "line",
    [
        "import kompany",
        "from kompany.core import engine",
        "import importlib\nimportlib.import_module('kompany.core.engine')",
        "from importlib import import_module\nimport_module('kompany')",
        "__import__('kompany')",
        "__import__(name='kompany.x')",
    ],
)
@pytest.mark.parametrize("where", ["core_src", "core_tests"])
def test_core_importing_kompany_is_caught(tmp_path, line, where):
    errors = boundary.check(make_tree(tmp_path, **{where: line + "\n"}))
    assert len(errors) == 1 and "must not import kompany" in errors[0]


def test_kompany_may_import_the_core(tmp_path):
    kompany_src = "from fei2_agent_core import RoleSpec\nimport importlib\nimportlib.import_module('fei2_agent_core.work')\n"
    assert boundary.check(make_tree(tmp_path, kompany_src=kompany_src)) == []


@pytest.mark.parametrize("line", ["import requests", "importlib.import_module('requests')", "__import__('yaml')"])
def test_non_stdlib_imports_in_the_core_source_are_caught(tmp_path, line):
    errors = boundary.check(make_tree(tmp_path, core_src=f"import importlib\n{line}\n"))
    assert len(errors) == 1 and "non-stdlib" in errors[0]


def test_tests_may_import_third_party_packages(tmp_path):
    assert boundary.check(make_tree(tmp_path, core_tests="import pytest\n")) == []


def test_non_literal_and_relative_dynamic_imports_are_not_flagged(tmp_path):
    src = "import importlib\nname = 'x'\nimportlib.import_module(name)\nimportlib.import_module('.sibling', 'pkg')\n"
    assert boundary.check(make_tree(tmp_path, core_src=src)) == []


def test_runtime_dependencies_are_caught(tmp_path):
    root = make_tree(tmp_path, pyproject='[project]\nname = "x"\ndependencies = ["requests"]\n')
    assert any("runtime dependencies" in e for e in boundary.check(root))


EXTRAS_PYPROJECT = (
    '[project]\nname = "x"\ndependencies = []\n'
    '[project.optional-dependencies]\nanthropic = ["anthropic>=0.40.0"]\nopenai = ["openai>=1.40.0"]\n'
)


@pytest.mark.parametrize(
    "src",
    [
        "def f():\n    import anthropic\n",
        "def f():\n    from openai import OpenAI\n",
        "import importlib\ndef f():\n    importlib.import_module('openai')\n",
        "class P:\n    def go(self):\n        import anthropic\n",
    ],
)
def test_lazy_optional_sdk_imports_are_allowed_when_the_extra_is_declared(tmp_path, src):
    assert boundary.check(make_tree(tmp_path, core_src=src, pyproject=EXTRAS_PYPROJECT)) == []


@pytest.mark.parametrize("src", ["import anthropic\n", "from openai import OpenAI\n", "class P:\n    import openai\n"])
def test_module_level_sdk_imports_are_caught(tmp_path, src):
    errors = boundary.check(make_tree(tmp_path, core_src=src, pyproject=EXTRAS_PYPROJECT))
    assert len(errors) == 1 and "imported lazily" in errors[0]


def test_lazy_sdk_import_without_a_declared_extra_is_caught(tmp_path):
    errors = boundary.check(make_tree(tmp_path, core_src="def f():\n    import openai\n"))
    assert len(errors) == 1 and "optional extra 'openai'" in errors[0]


def test_other_third_party_imports_stay_banned_even_lazily(tmp_path):
    errors = boundary.check(make_tree(tmp_path, core_src="def f():\n    import requests\n", pyproject=EXTRAS_PYPROJECT))
    assert len(errors) == 1 and "non-stdlib" in errors[0]
