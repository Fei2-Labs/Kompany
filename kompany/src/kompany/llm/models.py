"""Compatibility shim: this module moved to ``fei2_agent_core.llm.models`` (ADR-0012).

The old import path stays importable because plugins and kompany-pro import it. The
shim *is* the moved module (not a copy of its names), so ``PRICING`` and the pricing
functions are the very same objects the core uses.
"""

import sys

from fei2_agent_core.llm import models as _moved

sys.modules[__name__] = _moved
