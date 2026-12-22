"""Hold the suggested place of a source file in the domain catalog."""

from typing import TypedDict

from mem_construct.classification.domain.catalog import (
    DOMAIN_FIELD_LIMITS,
    usable_domain_id,
)

REASON_MAX_CHARS = 500


class NewDomain(TypedDict):
    id: str
    name: str
    description: str


class ModuleSuggestion(TypedDict):
    """An existing domain, or a draft of a new one. Without both, many domains share the file."""

    domain: str | None
    new_domain: NewDomain | None
    reason: str


def checked_text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise ValueError(f"Supply the {field} with 1 to {limit} characters.")
    return value.strip()


def checked_new_domain(value: object) -> NewDomain:
    if not isinstance(value, dict) or value.keys() != DOMAIN_FIELD_LIMITS.keys():
        raise ValueError("Supply the id, name, and description of the new domain.")
    texts = {
        field: checked_text(value[field], f"domain {field}", limit)
        for field, limit in DOMAIN_FIELD_LIMITS.items()
    }
    if not usable_domain_id(texts["id"]):
        raise ValueError(f"The domain ID {texts['id']} is not valid.")
    return NewDomain(
        id=texts["id"], name=texts["name"], description=texts["description"]
    )


def checked_module_suggestion(value: object) -> ModuleSuggestion:
    """Validate a suggestion from an agent or the judge."""
    if not isinstance(value, dict) or value.keys() != {
        "domain",
        "new_domain",
        "reason",
    }:
        raise ValueError("Supply the domain, the new domain, and the reason.")
    domain, new = value["domain"], value["new_domain"]
    if domain is not None and new is not None:
        raise ValueError("Suggest an existing domain or a new domain, not both.")
    # An existing ID can exceed the limit for a new one. The store checks that it exists.
    if domain is not None and (not isinstance(domain, str) or not domain.strip()):
        raise ValueError("Supply the ID of an existing domain.")
    return ModuleSuggestion(
        domain=domain,
        new_domain=None if new is None else checked_new_domain(new),
        reason=checked_text(value["reason"], "reason", REASON_MAX_CHARS),
    )
