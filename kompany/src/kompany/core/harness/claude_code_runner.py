"""Compatibility shim: this module moved to ``fei2_agent_core.harness.claude_code_runner`` (ADR-0012).

The old import path stays importable because plugins and kompany-pro import it. The
shim *is* the moved module (not a copy of its names), so ``from kompany.core.harness
import claude_code_runner`` and monkeypatching its attributes keep working as before.
"""

import sys

from fei2_agent_core.harness import claude_code_runner as _moved

sys.modules[__name__] = _moved
