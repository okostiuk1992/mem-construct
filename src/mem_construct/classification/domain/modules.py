"""Hold the suggested place of a source file in the domain catalog."""

from typing import Any, Literal, NotRequired, TypedDict

from mem_construct.classification.domain.catalog import (
    DOMAIN_FIELD_LIMITS,
    usable_domain_id,
)

REASON_MAX_CHARS = 500


class NewDomain(TypedDict):
    id: str
    name: str
    description: str


class ConsideredDomain(TypedDict):
    """The closest other domain of the catalog, and why it fits less well."""

    domain: str
    reason: str


class ModuleSuggestion(TypedDict):
    """An existing domain, or a draft of a new one. Without both, many domains share the file."""

    domain: str | None
    new_domain: NewDomain | None
    reason: str
    # Older suggestions do not have it, and a file can have no close domain.
    also_considered: NotRequired[ConsideredDomain]


class SavedSuggestion(ModuleSuggestion):
    """A suggestion of an agent in the store.

    placed: MemConstruct wrote the module name to the catalog. undone: the user removed
    the name, so an agent cannot add it again.
    """

    state: Literal["suggested", "placed", "undone"]


class PlacedModule(TypedDict):
    path: str
    name: str
    domain: str
    reason: str
    also_considered: NotRequired[ConsideredDomain]


class ModuleAnswer(TypedDict):
    """The result of an agent suggestion.

    A pending one waits for the user. covered: the file needs no suggestion.
    """

    module: str
    status: Literal["pending", "placed", "covered"]
    next: str


def has_other_changes(
    current: dict[str, Any], committed: dict[str, Any], placed: set[tuple[str, str]]
) -> bool:
    """Whether a catalog differs from the committed one by more than the placed names.

    placed holds pairs of a domain ID and an alias.
    """
    known = {
        (domain["id"], alias)
        for domain in committed["domains"]
        for alias in domain.get("aliases", [])
    }
    return _without_aliases(current, placed - known) != _without_aliases(
        committed, set()
    )


def _without_aliases(
    data: dict[str, Any], ignored: set[tuple[str, str]]
) -> dict[str, Any]:
    """Return the catalog without the ignored aliases. Each domain gets an alias list."""
    domains = [
        {
            **domain,
            "aliases": [
                alias
                for alias in domain.get("aliases", [])
                if (domain["id"], alias) not in ignored
            ],
        }
        for domain in data["domains"]
    ]
    return {**data, "domains": domains}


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


def checked_considered_domain(value: object) -> ConsideredDomain:
    if not isinstance(value, dict) or value.keys() != {"domain", "reason"}:
        raise ValueError("Supply the domain and the reason of also_considered.")
    domain = value["domain"]
    # The store checks that the domain exists.
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError("Supply the ID of an existing domain in also_considered.")
    return ConsideredDomain(
        domain=domain,
        reason=checked_text(
            value["reason"], "reason of also_considered", REASON_MAX_CHARS
        ),
    )


def checked_module_suggestion(value: object) -> ModuleSuggestion:
    """Validate a suggestion from an agent or the judge."""
    if not isinstance(value, dict) or value.keys() - {"also_considered"} != {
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
    suggestion = ModuleSuggestion(
        domain=domain,
        new_domain=None if new is None else checked_new_domain(new),
        reason=checked_text(value["reason"], "reason", REASON_MAX_CHARS),
    )
    if (considered := value.get("also_considered")) is not None:
        suggestion["also_considered"] = checked_considered_domain(considered)
        if suggestion["also_considered"]["domain"] == domain:
            raise ValueError("Name another domain in also_considered.")
    return suggestion
