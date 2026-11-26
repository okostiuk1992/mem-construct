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
# The scope sources of an agent recall, with words or with a domain tag.
RECALL_SOURCE = "recall"
RECALL_TAG_SOURCE = "recall_tag"
# The scope sources of a label that a later step can replace. The changed files of
# the task can replace them.
PROVISIONAL_SCOPE_SOURCES = (RECALL_SOURCE, RECALL_TAG_SOURCE)
CHANGED_FILES_SOURCE = "changed_files"


def prompt_named_domain(labels: Mapping[str, Any]) -> bool:
    """Whether the first prompt of the task gave the domains of its label."""
    return (
        labels.get("scopes") != ["unknown"]
        and labels.get("scope_source") in PROMPT_SCOPE_SOURCES
    )


def changed_files_label(labels: Mapping[str, Any], scopes: list[str]) -> dict[str, Any]:
    """Return the label of a task after its changed files named these domains.

    The changed files label a task without a domain, and replace a provisional label.
    The replaced label stays in provisional_scopes and provisional_source. Any other
    label keeps its domains, and changed_scopes holds the domains of the files.
    """
    source = labels.get("scope_source")
    if labels["scopes"] == ["unknown"] or source == CHANGED_FILES_SOURCE:
        return {**labels, "scopes": scopes, "scope_source": CHANGED_FILES_SOURCE}
    if source in PROVISIONAL_SCOPE_SOURCES:
        return {
            **labels,
            "scopes": scopes,
            "scope_source": CHANGED_FILES_SOURCE,
            "provisional_scopes": labels["scopes"],
            "provisional_source": source,
        }
    return {**labels, "changed_scopes": scopes}
