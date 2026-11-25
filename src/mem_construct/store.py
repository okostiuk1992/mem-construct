"""Keep the import path mem_construct.store for memory-harness.

The module is mem_construct.memory.application.store.
This path names the same module object, so a patch on either path changes
the same function.
"""

import sys
from typing import TYPE_CHECKING

from mem_construct.memory.application import store as _module

if TYPE_CHECKING:
    # Type checkers do not follow the sys.modules alias. Show them the same names.
    from mem_construct.memory.application.store import *  # noqa: F403

sys.modules[__name__] = _module
