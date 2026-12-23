"""Compatibility shim: this module moved to ``fei2_agent_core.llm.providers`` (ADR-0012).

The old import path stays importable because plugins and kompany-pro import it. The
shim *is* the moved module (not a copy of its names), so ``Provider`` is the very same
enum the core's providers use and monkeypatching its attributes keeps working.
"""

import sys

from fei2_agent_core.llm import providers as _moved

sys.modules[__name__] = _moved
