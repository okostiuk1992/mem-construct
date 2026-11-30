"""Keep the old module path of agents/interface/codex.py.

memory-harness imports mem_construct.codex and patches its functions. This module
puts the new module in its place, so a patch applies to the code that runs. The
explicit names let mypy check the imports of memory-harness.
"""

import sys

from mem_construct.agents.interface import codex
from mem_construct.agents.interface.codex import (
    MODEL as MODEL,
    binary as binary,
    isolated_home as isolated_home,
    run as run,
    task as task,
    uncached_tokens as uncached_tokens,
)

sys.modules[__name__] = codex
