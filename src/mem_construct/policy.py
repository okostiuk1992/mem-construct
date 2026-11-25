"""Keep the import path mem_construct.policy for memory-harness.

The module is mem_construct.memory.domain.policy.
This path names the same module object, so a patch on either path changes
the same function.
"""

import sys
from typing import TYPE_CHECKING

from mem_construct.memory.domain import policy as _module

if TYPE_CHECKING:
    # Type checkers do not follow the sys.modules alias. Show them the same names.
    from mem_construct.memory.domain.policy import *  # noqa: F403

sys.modules[__name__] = _module
