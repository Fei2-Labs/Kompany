"""Compatibility shim: this module moved to ``fei2_agent_core.llm.cli_providers`` (ADR-0012).

The old import path stays importable because plugins and kompany-pro import it. The
shim *is* the moved module (not a copy of its names), so ``run_cli_completion``, the
underscore helpers and ``subprocess`` patching behave exactly as before. Kompany's
scrub-list registration (:mod:`kompany.core.harness.env_scrub`) is imported here so it
is in force whenever a CLI provider is used.
"""

import sys

import kompany.core.harness.env_scrub  # noqa: F401 — registers Kompany's scrub list with the core
from fei2_agent_core.llm import cli_providers as _moved

sys.modules[__name__] = _moved
