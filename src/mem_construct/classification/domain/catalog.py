"""Classify work against stable IDs in the project's domain catalog."""

import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any, TypedDict

# The frozen classifier: keywords first, then module names as weak evidence when the
# keywords find no domain. Each label records this name in classifier_override.
MODULE_CLASSIFIER = "rules-modules"
# The judge reads these fields to choose the domains of a record. Aliases only label prompts.
JUDGED_LABELS = ("id", "name", "parent", "background")
JUDGED_FIELDS = (*JUDGED_LABELS, "description")
DOMAIN_FIELD_LIMITS = {"id": 100, "name": 140, "description": 600}
# The fields of an overlap: a term, its domain, and the other domain that the term labels.
OVERLAP_FIELDS = ("domain", "alias", "also_labels")
# The aliases whose words stay in memory. A catalog holds some hundreds of them.
ALIAS_WORDS_CACHED = 8192
# An alias that an agent proposes is a short phrase that a task uses for a domain.
ALIAS_MAX_WORDS, ALIAS_MAX_CHARS = 3, 40
# An issue key of Jira and similar trackers, for example APS-504. Each project has its own
# project key, so the pattern accepts each key.
ISSUE_KEY = re.compile(r"\b([A-Z][A-Z0-9]+)-\d+\b")
# Names of standards and algorithms that have the form of a project key, as in UTF-8.
NOT_PROJECT_KEYS = frozenset(
    "AES CVE CWE HTTP IEC IEEE ISO PEP RFC RSA SHA SSL TLS UCS UTF X86".split()
)
# A changed-files label keeps the domains that at least this share of the labeled
# paths name, and at most PATH_SCOPE_LIMIT of them.
PATH_SCOPE_SHARE = 0.5
PATH_SCOPE_LIMIT = 3
# A foreground domain that labels at least this share of the labeled texts is broad.
BROAD_DOMAIN_SHARE = 0.5
# A broad-domain share needs at least this many labeled texts.
BROAD_DOMAIN_MIN_TEXTS = 5
# A path divides into words at these characters, and before each capital letter.
PATH_SEPARATORS = re.compile(
    r"[/\-_.]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)
KINDS = {
    "fix": "fix repair regression bug incorrect",
    "feature": "add implement introduce support create",
    "refactor": "refactor simplify reorganize",
    "test": "test coverage assert verify",
    "documentation": "document guide explain readme",
    "other": "other work",
}


def terms(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


@lru_cache(maxsize=ALIAS_WORDS_CACHED)
def alias_words(alias: str) -> frozenset[str]:
    """Return the words of a label, such as a name, an alias or a module.

    The rules read the same labels again for each text."""
    return frozenset(terms(alias))


def valid_overlap(row: object) -> bool:
    return isinstance(row, dict) and all(
        isinstance(row.get(field), str) and row[field].strip()
        for field in OVERLAP_FIELDS
    )


def valid_domain_node(node: object) -> bool:
    """Check the field types that the classifier reads, before it reads them."""
    if not isinstance(node, dict):
        return False
    aliases = node.get("aliases", [])
    return (
        isinstance(node.get("id"), str)
        and isinstance(node.get("name"), str)
        and isinstance(node.get("parent", ""), str | None)
        and isinstance(node.get("description", ""), str)
        and isinstance(aliases, list)
        and all(isinstance(a, str) for a in aliases)
        and isinstance(node.get("background", False), bool)
    )


def checked_catalog(data: object) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("A catalog is a JSON object.")
    version = data.get("version")
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported domain catalog version.")
    shared = data.get("shared_modules", [])
    if not isinstance(shared, list) or not all(isinstance(m, str) for m in shared):
        raise ValueError("shared_modules must be a list of module names.")
    kept = data.get("kept_overlaps", [])
    if not isinstance(kept, list) or not all(valid_overlap(row) for row in kept):
        raise ValueError(
            "kept_overlaps must be a list of overlaps with a domain, an alias and also_labels."
        )

    domains = data.get("domains")
    if not isinstance(domains, list) or not all(valid_domain_node(n) for n in domains):
        raise ValueError(
            "Each domain needs a string id and name. A parent, description, or alias "
            "must be a string. background must be true or false."
        )

    nodes = {n["id"]: n for n in domains}
    if len(nodes) != len(domains):
        raise ValueError("Duplicate domain ID.")

    for key, node in nodes.items():
        parent = node.get("parent")
        if not node["name"] or not usable_domain_id(key):
            raise ValueError(f"Invalid domain: {key}")
        if parent and (parent not in nodes or nodes[parent].get("parent")):
            raise ValueError(f"Invalid parent for {key}")
    return nodes


def usable_domain_id(key: str) -> bool:
    return key not in ("project", "unknown") and bool(re.fullmatch(r"[\w.-]+", key))


def domain_name(module: str) -> str:
    return module.replace("_", " ").replace("-", " ").strip().capitalize()


def rule_words(node: dict[str, Any]) -> list[frozenset[str]]:
    """The word sets of the name and the aliases, which the keyword rules read."""
    names = [node["name"], *node.get("aliases", [])]
    return [words for name in names if (words := alias_words(name))]


def catalog_words(nodes: dict[str, dict[str, Any]]) -> dict[str, list[frozenset[str]]]:
    """The rule words of each domain. An overlap check reads them for each alias."""
    return {key: rule_words(node) for key, node in nodes.items()}


def label_words(node: dict[str, Any]) -> list[frozenset[str]]:
    """The word sets that label the domain. The module classifier also reads the ID."""
    return [alias_words(node["id"]), *rule_words(node)]


# Words that occur in tasks of every domain. An alias of only these words labels any task.
GENERIC_ALIAS_WORDS = frozenset(
    terms(" ".join(KINDS.values()))
    + """a an and or the for to of in on at by with from into is are be this that it
    code bug error issue task change update test tests file files function class module
    project service data value values new old""".split()
)


def overlapping_domain(
    nodes: dict[str, dict[str, Any]],
    labels: Mapping[str, list[frozenset[str]]],
    domain: str,
    words: frozenset[str],
    *,
    module: bool = False,
) -> str | None:
    """Return another domain that a prompt with these words would also label.

    Outside the family, the words must neither contain nor be part of a label of the
    other domain. In the family, only one overlap is safe: a child label that contains
    a parent label. The rules then keep the parent only when the prompt names it with
    other words. A child label inside a parent label would take the prompts that name
    only the parent.

    An ID clashes only when it has the same words. The keyword rules do not read IDs,
    and the module classifier matches a whole ID.

    With module, the words are the name of a file. The name can hold a shorter label of
    another domain and a distinctive word, because a prompt without all these words keeps
    its domains. A generic word is not enough: it occurs in most prompts with the label.
    """
    for key, node in nodes.items():
        if key == domain:
            continue
        if words == alias_words(key):
            return key
        parent_of_words = nodes[domain].get("parent") == key
        child_of_words = node.get("parent") == domain

        for other in labels[key]:
            if module and other < words and not words - other <= GENERIC_ALIAS_WORDS:
                continue
            if parent_of_words:
                clash = words <= other
            elif child_of_words:
                clash = other <= words
            else:
                # A background label inside a foreground label is safe: the rules drop
                # the background domain. The reverse hides the background domain.
                inside_words = other <= words and not (
                    is_background(nodes, key) and not is_background(nodes, domain)
                )
                around_words = words <= other and not (
                    is_background(nodes, domain) and not is_background(nodes, key)
                )
                clash = inside_words or around_words
            if clash:
                return key
    return None


def catalog_overlaps(nodes: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Return each name or alias that makes the rules label two unrelated domains."""
    labels = catalog_words(nodes)
    rows = []
    for key, node in nodes.items():
        for alias in [node["name"], *node.get("aliases", [])]:
            words = alias_words(alias)
            other = overlapping_domain(nodes, labels, key, words) if words else None
            if other:
                rows.append({"domain": key, "alias": alias, "also_labels": other})
    return rows


# Scopes that name no catalog domain: the whole project, or no known domain.
FALLBACK_SCOPES = frozenset({"project", "unknown"})


def scope_ids(
    nodes: dict[str, dict[str, Any]], values: Iterable[str] | None
) -> list[str]:
    ids = sorted(set(values or ["unknown"]))
    if set(ids) - nodes.keys() - FALLBACK_SCOPES:
        raise ValueError("Unknown domain ID.")
    if len(ids) > 1 and FALLBACK_SCOPES.intersection(ids):
        raise ValueError("Use project or unknown as a single scope.")
    return ids


def missing_domains(
    nodes: dict[str, dict[str, Any]], scopes: Iterable[str]
) -> list[str]:
    """Return the scopes that name no domain of the catalog, for example after a removal."""
    return [
        scope for scope in scopes if scope not in nodes and scope not in FALLBACK_SCOPES
    ]


def scope_text(prompt: str) -> str:
    prose = re.sub(r"(?<!\w)(?:[\w./-]+/)?[\w.-]+\.[a-zA-Z]{1,8}\b", " ", prompt)
    # The verb in "return the result" does not name the Returns domain.
    return re.sub(r"\breturn(?=\s+(?:the|a|an|its|both)\b)", " ", prose, flags=re.I)


def tagged_scopes(prompt: str, nodes: dict[str, dict[str, Any]]) -> list[str] | None:
    tags = re.findall(r"@domain\(([\w.-]+)\)", prompt)
    return scope_ids(nodes, tags) if tags else None


def is_background(nodes: dict[str, dict[str, Any]], key: str) -> bool:
    return bool(nodes.get(key, {}).get("background"))


def foreground(nodes: dict[str, dict[str, Any]], labels: list[str]) -> list[str]:
    """Drop background domains when the task also names another domain.

    A background domain is a data-model noun or a technical layer, such as users or api.
    Most prompts name one, so it labels a task only when no other domain matches.
    """
    kept = [k for k in labels if not is_background(nodes, k)]
    return kept if kept else labels


class BroadDomain(TypedDict):
    domain: str
    labeled: int
    texts: int


def broad_domains(
    nodes: dict[str, dict[str, Any]], labels: Iterable[Sequence[str]]
) -> list[BroadDomain]:
    """Return each foreground domain that labels at least half of the labeled texts.

    Such a domain usually names the project or one of its runtime surfaces, for example
    extension. Most texts contain that word, so the domain labels them beside their
    feature domain. Mark it background, so that it labels a text only when no other
    domain matches. A domain of a project with one feature can also appear here.
    """
    labeled = [set(scopes) for scopes in labels if scopes != ["unknown"]]
    if len(labeled) < BROAD_DOMAIN_MIN_TEXTS:
        return []

    counts = Counter(
        key
        for scopes in labeled
        for key in scopes
        if key in nodes and not is_background(nodes, key)
    )
    return [
        {"domain": key, "labeled": count, "texts": len(labeled)}
        for key, count in counts.most_common()
        if count >= BROAD_DOMAIN_SHARE * len(labeled)
    ]


class CrowdedDomain(TypedDict):
    domain: str
    records: int
    active: int


def crowded_domains(
    nodes: dict[str, dict[str, Any]], active: Iterable[Sequence[str]]
) -> list[CrowdedDomain]:
    """Return each foreground domain that holds at least half of the active records.

    A task with such a label searches most of the store, so the label narrows little.
    Divide the domain by feature, or mark it background.
    """
    scoped = [set(scopes) for scopes in active]
    if len(scoped) < BROAD_DOMAIN_MIN_TEXTS:
        return []

    counts = Counter(
        key
        for scopes in scoped
        for key in scopes
        if key in nodes and not is_background(nodes, key)
    )
    return [
        {"domain": key, "records": count, "active": len(scoped)}
        for key, count in counts.most_common()
        if count >= BROAD_DOMAIN_SHARE * len(scoped)
    ]


class BackgroundScopedRecord(TypedDict):
    memory: int
    scopes: list[str]
    suggested_scopes: list[str]


def background_scoped_records(
    nodes: dict[str, dict[str, Any]], records: Iterable[tuple[int, list[str]]]
) -> list[BackgroundScopedRecord]:
    """Return each record whose stored scopes put a background domain beside another.

    The classifier drops such a background domain from a task label. A stored scope
    keeps it, so a task about the background domain alone recalls the record. A record
    keeps its scopes after a catalog change, so mem-construct scope must narrow them.
    A record that names a removed domain is left out, because mem-construct scope
    refuses an unknown domain ID.
    """
    found: list[BackgroundScopedRecord] = []
    for memory, scopes in records:
        if not nodes.keys() >= set(scopes):
            continue
        kept = foreground(nodes, scopes)
        if kept != scopes:
            found.append({"memory": memory, "scopes": scopes, "suggested_scopes": kept})
    return found


def rule_labels(prompt: str, nodes: dict[str, dict[str, Any]]) -> tuple[str, list[str]]:
    words = set(terms(prompt))
    scores = {k: len(words & alias_words(v)) for k, v in KINDS.items()}
    kind = max(scores, key=scores.__getitem__) if any(scores.values()) else "other"

    # A filename alone does not establish the business scope of a task.
    scope_words = set(terms(scope_text(prompt)))
    matched: dict[str, set[str]] = {}
    for key, node in nodes.items():
        for label in rule_words(node):
            if label <= scope_words:
                matched.setdefault(key, set()).update(label)

    # Drop background matches first, so a background child cannot hide its parent.
    if any(not is_background(nodes, k) for k in matched):
        matched = {k: v for k, v in matched.items() if not is_background(nodes, k)}

    labels = []
    for key in matched:
        children = [k for k in matched if nodes[k].get("parent") == key]
        # A child name can contain its parent name. Keep the parent only when the task
        # also names it with other words: then the task concerns both domains.
        rest = scope_words - set().union(*(matched[k] for k in children))
        if not children or any(label <= rest for label in rule_words(nodes[key])):
            labels.append(key)
    return kind, labels or ["unknown"]


def module_names(nodes: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Map each ID, name, and alias to its domain, as the module classifier reads them."""
    names = {}
    for key, node in nodes.items():
        for alias in [key, node["name"], *node.get("aliases", [])]:
            names[alias.casefold()] = key
    return names


def module_scopes(prompt: str, nodes: dict[str, dict[str, Any]]) -> list[str]:
    """Return the domains whose ID, name, or alias names a Python module in the prompt."""
    modules = re.findall(r"([\w-]+)\.py\b", prompt)
    if not modules:
        return []
    names = module_names(nodes)
    return sorted({names[m.casefold()] for m in modules if m.casefold() in names})


def automatic_scopes(text: str, nodes: dict[str, dict[str, Any]]) -> list[str]:
    """Return the domains that the catalog gives a text without its domain tags."""
    # A domain tag skips the catalog words, and it can name an old domain.
    text = re.sub(r"@domain\([^)]*\)", " ", text)
    scopes = classify(text, nodes)["scopes"]
    if not isinstance(scopes, list):
        raise TypeError("The classifier returned no scope list.")
    return [str(scope) for scope in scopes]


def classify(
    prompt: str,
    nodes: dict[str, dict[str, Any]],
    *,
    explicit: list[str] | None = None,
) -> dict[str, object]:
    start = time.monotonic()
    kind, scopes = rule_labels(prompt, nodes)
    if explicit is None:
        explicit = tagged_scopes(prompt, nodes)

    # Module names count when the rules found no domain, or only background domains.
    weak_rules = scopes == ["unknown"] or all(is_background(nodes, k) for k in scopes)
    from_modules = False
    if explicit is None and weak_rules:
        named = [k for k in module_scopes(prompt, nodes) if k not in scopes]
        if named:
            ruled = [k for k in scopes if k != "unknown"]
            combined = foreground(nodes, [*named, *ruled])
            from_modules = combined != ruled
            scopes = combined
    requested = scope_ids(nodes, explicit if explicit is not None else scopes)

    # Each label records its source, so an evaluation can attribute it.
    result: dict[str, object] = {
        "kind": kind,
        "scopes": scopes,
        "classifier": "rules",
        "confidence": None,
        "kind_source": "rules",
        "scope_source": "module_name" if from_modules else "rules",
        "classifier_override": MODULE_CLASSIFIER,
    }

    if explicit is not None:
        result["scopes"] = requested
        result["scope_source"] = "explicit_tag"
    result["requested_scopes"] = requested
    result["latency_ms"] = round((time.monotonic() - start) * 1000, 2)
    return result


def issue_key(text: str) -> str | None:
    """Return the first issue key in the text, or None when the text has no issue key."""
    for match in ISSUE_KEY.finditer(text):
        if match.group(1) not in NOT_PROJECT_KEYS:
            return match.group()
    return None


def takes_lookup_domains(labels: Mapping[str, Any], scopes: Sequence[str]) -> bool:
    """Whether a task without a domain takes the domains that a lookup found."""
    has_no_domain = labels["scopes"] == ["unknown"]
    return has_no_domain and bool(scopes) and "unknown" not in scopes


def path_text(path: str) -> str:
    """Return the words of the folder names and the file name without its extension.

    The text has no dots, because scope_text removes file names.
    """
    folders, _, name = path.rpartition("/")
    stem = name.rsplit(".", 1)[0] if "." in name.lstrip(".") else name
    return " ".join(w for w in PATH_SEPARATORS.split(f"{folders}/{stem}") if w)


def path_scopes(paths: Iterable[str], nodes: dict[str, dict[str, Any]]) -> list[str]:
    """Return the domains that the changed paths of a task name, or [] for no label.

    One path can name more than one domain. A domain needs PATH_SCOPE_SHARE of the
    paths that name a domain. A path that names no domain does not vote.
    """
    votes: dict[str, int] = {}
    labeled = 0
    for path in paths:
        scopes = rule_labels(path_text(path), nodes)[1]
        if scopes == ["unknown"]:
            continue
        labeled += 1
        for key in scopes:
            votes[key] = votes.get(key, 0) + 1

    kept = [k for k, n in votes.items() if n >= labeled * PATH_SCOPE_SHARE]
    kept = foreground(nodes, kept)
    kept.sort(key=lambda k: (-votes[k], k))
    return sorted(kept[:PATH_SCOPE_LIMIT])


def path_domains(
    path: str,
    nodes: dict[str, dict[str, Any]],
    names: Mapping[str, str] | None = None,
) -> set[str]:
    """Return catalog domains matching a relative file path by rules or module/folder name."""
    matched: set[str] = set()
    scopes = rule_labels(path_text(path), nodes)[1]
    if scopes != ["unknown"]:
        matched.update(scopes)
    lookup = module_names(nodes) if names is None else names
    parts = [p for p in path.split("/") if p]
    if parts:
        stem = parts[-1].split(".", 1)[0]
        candidates = [*parts[:-1], stem]
        for candidate in candidates:
            key = lookup.get(candidate.casefold())
            if key:
                matched.add(key)
    return matched


def changed_domains(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[str]:
    """List the new domains and the domains with a field that the judge reads differently."""
    return [
        key
        for key, node in after.items()
        if key not in before
        or any(node.get(field) != before[key].get(field) for field in JUDGED_FIELDS)
    ]


def widened_domains(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[str]:
    """List the changed domains that can now fit a memory that does not have them.

    The judge suggests a background domain only when no other domain fits. A domain that
    only moved to the background thus fits no new memory.
    """
    moved = {
        key: {**node, "background": True} if is_background(after, key) else node
        for key, node in before.items()
    }
    return changed_domains(moved, after)


def domain_text(node: dict[str, Any]) -> str:
    """Give the text that a vector of a domain encodes: its name and its description."""
    return f"{node.get('name') or node['id']}. {node.get('description') or ''}".strip()
