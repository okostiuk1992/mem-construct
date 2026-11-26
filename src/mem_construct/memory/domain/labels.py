"""Hold the rules of a task label that need no store.

A task label is the labels JSON of a task. Its scope_source names the source of its
domains.
"""

from collections.abc import Mapping
from typing import Any

# The scope sources of a label that the first prompt of the task gave.
PROMPT_SCOPE_SOURCES = ("rules", "module_name", "explicit_tag")
# A label from an older store can have no scope source.
NO_SCOPE_SOURCE = "none"


def prompt_named_domain(labels: Mapping[str, Any]) -> bool:
    """Whether the first prompt of the task gave the domains of its label."""
    return (
        labels.get("scopes") != ["unknown"]
        and labels.get("scope_source") in PROMPT_SCOPE_SOURCES
    )
