"""Change one domain of a catalog: edit its words, merge it into another domain, or remove it."""

from dataclasses import dataclass
from typing import Any

from mem_construct.classification.domain.catalog import DOMAIN_FIELD_LIMITS, terms


@dataclass(frozen=True)
class DomainEdit:
    id: str
    name: str
    description: str
    aliases: tuple[str, ...]
    # The aliases that the user saw before the edit.
    shown: tuple[str, ...] = ()


@dataclass(frozen=True)
class DomainMerge:
    id: str
    into: str


@dataclass(frozen=True)
class DomainRemoval:
    id: str


DomainChange = DomainEdit | DomainMerge | DomainRemoval


def alias_key(alias: str) -> str:
    """The words that the rules compare, as an alias proposal stores them."""
    return " ".join(terms(alias))


def changed_kept_overlaps(
    kept: list[dict[str, str]], change: DomainMerge | DomainRemoval
) -> list[dict[str, str]]:
    """Return the kept overlaps of a catalog after a domain merges or goes.

    An overlap of a merged domain belongs to the domain that stays. An overlap between
    the two merged domains is no overlap, and a removed domain has none.
    """
    moved: list[dict[str, str]] = []
    for row in kept:
        overlap = dict(row)
        if isinstance(change, DomainMerge):
            for field in ("domain", "also_labels"):
                if overlap[field] == change.id:
                    overlap[field] = change.into
        gone = change.id in (overlap["domain"], overlap["also_labels"])
        if gone or overlap["domain"] == overlap["also_labels"] or overlap in moved:
            continue
        moved.append(overlap)
    return moved


def changed_catalog(
    nodes: dict[str, dict[str, Any]], change: DomainChange
) -> dict[str, dict[str, Any]]:
    """Return the domains after the change. The given domains stay as they are."""
    if change.id not in nodes:
        raise ValueError("Select an existing catalog domain.")
    changed = {key: dict(node) for key, node in nodes.items()}
    if isinstance(change, DomainEdit):
        _edit_domain(changed[change.id], change)
        return changed

    removed = changed.pop(change.id)
    family = None
    if isinstance(change, DomainMerge):
        if change.into not in changed:
            raise ValueError("Select another catalog domain to merge into.")
        target = changed[change.into]
        if target.get("parent") == change.id:
            del target["parent"]
        _add_aliases(target, [removed["name"], *removed.get("aliases", [])])
        # Only one level of parents is valid.
        family = target.get("parent") or change.into
    for node in changed.values():
        if node.get("parent") != change.id:
            continue
        if family:
            node["parent"] = family
        else:
            del node["parent"]
    return changed


def _edit_domain(node: dict[str, Any], change: DomainEdit) -> None:
    for field, value in (("name", change.name), ("description", change.description)):
        limit = DOMAIN_FIELD_LIMITS[field]
        # A catalog that the user wrote can hold a longer value. It stays valid.
        if len(value) > limit and value != node.get(field):
            raise ValueError(f"The {field} can have at most {limit} characters.")
    if not change.name.strip():
        raise ValueError("Enter a domain name.")
    fields: dict[str, Any] = {
        "name": change.name,
        "description": change.description,
        "aliases": list(change.aliases),
    }
    for field, value in fields.items():
        if value:
            node[field] = value
        else:
            node.pop(field, None)


def _add_aliases(node: dict[str, Any], names: list[str]) -> None:
    aliases = list(node.get("aliases", []))
    # The module names compare the exact text, so only an exact repeat has no purpose.
    known = {name.casefold() for name in (node["name"], *aliases)}
    for name in names:
        if name.casefold() not in known:
            known.add(name.casefold())
            aliases.append(name)
    if aliases:
        node["aliases"] = aliases
