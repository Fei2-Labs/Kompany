"""Environment scrubbing for subprocesses that run LLM-controlled code.

The mechanism moved to ``fei2_agent_core.llm.env_scrub`` (ADR-0012); this module keeps
the old import path and registers what is Kompany-specific: the variables below must
never reach an LLM-controlled child even though ``KOMPANY_DATA_DIR`` does not look
secret. The registry is process-wide, so the core's CLI providers honor it too.
"""

from __future__ import annotations

from fei2_agent_core.llm.env_scrub import drop_env_vars, scrubbed_env

drop_env_vars(("KOMPANY_VAULT_KEY", "KOMPANY_DATA_DIR"))

__all__ = ["scrubbed_env"]
