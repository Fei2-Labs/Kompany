"""Compatibility shim: this module moved to ``fei2_agent_core.llm.cli_env`` (ADR-0012).

The old import path stays importable because plugins and kompany-pro import it. The
shim *is* the moved module. Kompany's extra drop-list entries (``KOMPANY_DATA_DIR`` …)
are registered with the core by :mod:`kompany.core.harness.env_scrub`, imported here so
they are in force whenever a CLI provider is used.
"""

import sys

import kompany.core.harness.env_scrub  # noqa: F401 — registers Kompany's scrub list with the core
from fei2_agent_core.llm import cli_env as _moved

sys.modules[__name__] = _moved
