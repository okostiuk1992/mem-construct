"""Describe the changes of a tidy-up plan, and check them against the domain catalog."""

from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from mem_construct.agents.application.suggest_task_domains import (
    BackgroundImpact,
    OverlapConfidence,
)
from mem_construct.classification.domain.catalog import (
    catalog_overlaps,
    is_background,
)
from mem_construct.classification.domain.changes import (
    DomainChange,
    DomainEdit,
    DomainMerge,
    DomainRemoval,
)
from mem_construct.classification.domain.modules import ModuleSuggestion, NewDomain
from mem_construct.classification.infrastructure.catalog_files import tracked_code_files
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import overlap_key
from mem_construct.memory.application.store_domains import DomainPlan
from mem_construct.memory.application.store_modules import needs_more_domains

# The user can apply a safe change without a look at each memory. It moves no memory.
# A safe change takes nothing away and places no module: the page selects it at the start,
# and the server can save it by itself. refresh_item and overlap_items give the two safe cases.
# Each other change needs a look, and advice has no step that the plan can apply.
SAFE, REVIEW, ADVICE = "safe", "review", "advice"

# The kinds of change that change the priority of a domain.
PRIORITY_KINDS = ("background", "foreground")

# The kinds of change that the user can review and adjust in the dialog of the domain.
DIALOG_KINDS = ("aliases", "merge", "remove")


class TidyItem(TypedDict):
    """One suggested change of the catalog. kind names the fields that it has."""

    id: str
    kind: str
    risk: str
    reason: str
    # The domain that changes. A kept overlap names its two domains in overlaps.
    domain: NotRequired[str]
    add_aliases: NotRequired[list[str]]
    drop_aliases: NotRequired[list[str]]
    merge_into: NotRequired[str]
    overlaps: NotRequired[list[dict[str, str]]]
    # The modules that an added term places in the domain.
    placed_modules: NotRequired[list[str]]
    # Whether the change removes a term that the user or the team decided to keep.
    drops_kept: NotRequired[bool]
    module: NotRequired[str]
    # A domain to create, and the modules without a domain that it takes.
    new_domain: NotRequired[NewDomain]
    modules: NotRequired[list[str]]
    # The modules that the change leaves without a domain, each with its next domain. None
    # makes it a shared module.
    moved_modules: NotRequired[dict[str, str | None]]
    # The active and waiting memories of a domain that merges.
    memories: NotRequired[int]
    # How a change of the priority changes the domains of the recent tasks, and how
    # strongly that supports a move to the background.
    impact: NotRequired[BackgroundImpact]
    confidence: NotRequired[OverlapConfidence]


class TidyPlan(TypedDict):
    # Each save of the plan sets a new token. A request to apply names it.
    token: NotRequired[str]
    # The UTC time of the plan.
    created: str
    judge: str
    recent: int
    catalog_version: str
    # The recent tasks that the plan read, and the newest of them.
    tasks: int
    latest_task: str | None
    items: list[TidyItem]
    # The modules that the judge could not place, each with its reason.
    problems: list[str]
    # The changes and the new terms that the catalog cannot take, each with its reason.
    refused: list[str]
    # The parts that the judge did not answer.
    unanswered: list[str]
    # The pairs of overlapping domains past OVERLAP_PAIRS_MAX that the judge did not read.
    unread_pairs: int
    # The modules without a domain and without an answer of the judge.
    unread_modules: NotRequired[int]
    # Whether the catalog names so few modules that the judge reads none of them.
    needs_more_domains: NotRequired[bool]
    # The changes that lost a term or left the plan, because the judge did not read a module
    # that needs another domain then.
    unread_moves: NotRequired[int]
    # The safe changes that the server saved by itself after it prepared this plan.
    applied: NotRequired[list[TidyItem]]
    # Whether the catalog changed in another way after the judge read it. The plan then holds
    # the suggestions that still fit, and a new plan can find more.
    outdated: NotRequired[bool]


def changes_no_term(item: TidyItem) -> bool:
    """Whether a change of terms adds and removes nothing."""
    return not item["add_aliases"] and not item["drop_aliases"]


def overlap_pairs(
    overlaps: list[dict[str, str]],
) -> list[list[dict[str, str]]]:
    """Group the overlaps by their pair of domains. The catalog lists a pair from each side."""
    pairs: dict[frozenset[str], list[dict[str, str]]] = {}
    for overlap in overlaps:
        pair = frozenset((overlap["domain"], overlap["also_labels"]))
        pairs.setdefault(pair, []).append(overlap)
    return list(pairs.values())


def count_waiting_pairs(store: Store) -> int:
    """Count the pairs of overlapping domains that the user did not decide on."""
    kept = {overlap_key(row) for row in store.kept_overlaps()}
    overlaps = catalog_overlaps(store.nodes)
    return len(overlap_pairs([row for row in overlaps if overlap_key(row) not in kept]))


def module_items(
    nodes: dict[str, dict[str, Any]], suggestions: Mapping[str, ModuleSuggestion]
) -> list[TidyItem]:
    """Return the changes that settle the modules with a suggestion: a place in a domain of the
    catalog, a place in the shared modules, or a new domain with each module that it takes."""
    placed: list[TidyItem] = []
    shared: list[TidyItem] = []
    created: dict[str, TidyItem] = {}
    for path, suggestion in suggestions.items():
        domain, new = suggestion["domain"], suggestion["new_domain"]
        item = TidyItem(id="", kind="", risk=REVIEW, reason=suggestion["reason"])
        if domain in nodes:
            placed.append(
                {**item, "kind": "place_module", "domain": domain, "module": path}
            )
        elif new is None:
            shared.append({**item, "kind": "share_module", "module": path})
        elif new["id"] in created:
            created[new["id"]]["modules"].append(path)
        else:
            created[new["id"]] = {
                **item,
                "kind": "new_domain",
                "new_domain": new,
                "modules": [path],
            }
    return [*placed, *shared, *created.values()]


class PlanModules(TypedDict):
    """The modules without a domain, as a plan reads them."""

    # The modules without a domain, and the names that no module has.
    gaps: dict[str, list[Any]]
    suggestions: dict[str, ModuleSuggestion]
    # The number of modules without an answer of the judge.
    unread: int
    needs_more_domains: bool
    # Why the judge could not place a module.
    problems: list[str]


def plan_modules(store: Store) -> PlanModules:
    """Return the suggestions for the modules without a domain, and what the judge left open."""
    gaps = store.module_gaps()
    waiting = gaps["uncovered_modules"]
    suggestions = store.module_suggestions(waiting)
    unanswered = [path for path in waiting if path not in suggestions]
    # The judge reads no module of such a catalog, so none of them waits for it.
    crowded = needs_more_domains(gaps)
    unread = unanswered if crowded else store.modules_to_judge()
    errors = store.module_errors([path for path in unanswered if path not in unread])
    problems = [
        f"{path}: {error} Suggest domains in Modules reads it again."
        for path, error in errors.items()
    ]
    if staged := len(unanswered) - len(unread) - len(errors):
        problems.append(
            f"The judge reads only committed files. Modules without a commit: {staged}."
        )
    return PlanModules(
        gaps=gaps,
        suggestions=suggestions,
        unread=len(unread),
        needs_more_domains=crowded,
        problems=problems,
    )


def domain_change(store: Store, item: TidyItem) -> DomainChange:
    """Return the change of one domain that an item names, for the catalog as it is now."""
    domain = item["domain"]
    if item["kind"] == "merge":
        return DomainMerge(domain, item["merge_into"])
    if item["kind"] == "remove":
        return DomainRemoval(domain)
    return alias_edit(store, item)


def alias_edit(store: Store, item: TidyItem) -> DomainEdit:
    """Return the edit of a change of terms, for the catalog as it is now."""
    domain = item["domain"]
    node = store.nodes.get(domain)
    if node is None:
        raise ValueError("The catalog no longer has this domain.")
    current = node.get("aliases", [])
    dropped = set(item["drop_aliases"])
    kept = [alias for alias in current if alias not in dropped]
    added = [alias for alias in item["add_aliases"] if alias not in kept]
    return DomainEdit(
        domain,
        node["name"],
        node.get("description", ""),
        (*kept, *added),
        tuple(current),
    )


def leave_out_refused_aliases(store: Store, items: list[TidyItem]) -> list[str]:
    """Take the new terms that the catalog refuses out of the changes of terms.

    Return why it refuses each of them. A change keeps its other terms.
    """
    reasons = []
    for item in items:
        if item["kind"] != "aliases" or item["domain"] not in store.nodes:
            continue
        refused = store.refused_aliases(alias_edit(store, item))
        added = [term for term in item["add_aliases"] if term not in refused]
        item["add_aliases"] = added
        reasons += [f"{item['domain']}: {reason}" for reason in refused.values()]
    return reasons


def refresh_item(
    store: Store,
    item: TidyItem,
    version: str,
    files: list[str],
    gaps: Mapping[str, list[Any]],
) -> str | None:
    """Give a change of the plan its effect on the catalog and the files as they are now:
    the memories of a merge, the risk and the placed modules of a change of terms, or the
    modules of a new domain. gaps has the module names that the catalog misses or has too much.

    Return why the catalog cannot take the change, or None.
    """
    kind = item["kind"]
    if kind == "keep_overlap":
        current = catalog_overlaps(store.nodes)
        if any(overlap not in current for overlap in item["overlaps"]):
            return "The catalog no longer has this overlap."
        return None
    if kind == "unshare_module":
        if item["module"] in gaps["stale_shared_modules"]:
            return None
        return f"{item['module']} is no shared module now, or a module has its name."
    if kind == "new_domain":
        return refresh_new_domain(store, item, gaps["uncovered_modules"], files)
    if kind == "share_module":
        return covered_module(item["module"], gaps["uncovered_modules"])
    domain = item["domain"]
    if domain not in store.nodes:
        return "The catalog no longer has this domain."
    if kind in PRIORITY_KINDS:
        if is_background(store.nodes, domain) == (kind == "background"):
            return "The domain has this priority already."
        return None
    if kind == "place_module":
        return covered_module(item["module"], gaps["uncovered_modules"])
    if kind not in DIALOG_KINDS:
        return None
    try:
        effect = store.plan_domain_change(domain_change(store, item), version, files)
    except ValueError as exc:
        return str(exc)
    if problem := refresh_moved_modules(store, item, effect, files):
        return problem
    if kind == "merge":
        memories = effect["memories"]
        item["memories"] = memories["active"] + memories["waiting"]
    if kind == "aliases":
        placed = effect["placed_modules"]
        item["placed_modules"] = placed
        # A removed term changes which memories a task gets, and a placed module its domain.
        item["risk"] = REVIEW if item["drop_aliases"] or placed else SAFE
    return None


def covered_module(module: str, waiting: list[str]) -> str | None:
    """Return why a module needs no place in the catalog, or None."""
    if module in waiting:
        return None
    return f"{module} has a domain now, or the project no longer has it."


def refresh_new_domain(
    store: Store, item: TidyItem, waiting: list[str], files: list[str]
) -> str | None:
    """Keep the modules that a new domain can take. Return why it can take none, or None."""
    new = item["new_domain"]
    if new["id"] in store.nodes:
        return "The catalog has this domain now."
    item["modules"] = [
        path
        for path in item["modules"]
        if path in waiting and not store.new_domain_problem(path)
    ]
    item["placed_modules"] = store.new_domain_placements(new, item["modules"], files)
    return None if item["modules"] else "No module waits for this domain now."


def refresh_moved_modules(
    store: Store, item: TidyItem, effect: DomainPlan, files: list[str]
) -> str | None:
    """Keep the moves that a change still needs. Return why a module has no place, or None."""
    moved = item.get("moved_modules", {})
    needed = {}
    for path in effect["uncovered_modules"]:
        if path not in moved:
            return f"The change leaves {path} without a domain."
        if problem := store.module_move_problem(
            effect["nodes"], path, moved[path], files
        ):
            return problem
        needed[path] = moved[path]
    item["moved_modules"] = needed
    return None


def checked_tidy_items(
    store: Store, items: list[TidyItem], refused: list[str]
) -> list[TidyItem]:
    """Drop each change and each new term that the catalog cannot take, and add the reason
    to refused. Update the effect of the other changes."""
    version = store.current_catalog_version()
    files = tracked_code_files(store.root)
    gaps = store.module_gaps(files)
    kept_rows = store.kept_overlaps()
    kept = {(row["domain"], row["alias"]) for row in kept_rows}
    decided = {overlap_key(row) for row in kept_rows}
    refused += leave_out_refused_aliases(store, items)
    checked = []
    for item in items:
        if item["kind"] == "aliases" and changes_no_term(item):
            continue
        if item["kind"] == "keep_overlap":
            # The user can keep the pair in Alias overlaps too.
            item["overlaps"] = [
                row for row in item["overlaps"] if overlap_key(row) not in decided
            ]
            if not item["overlaps"]:
                continue
        problem = refresh_item(store, item, version, files, gaps)
        if problem:
            refused.append(f"{item_name(item)}: {problem}")
            continue
        if item["kind"] == "aliases":
            # The user can keep an overlap after the plan, and the catalog keeps its version.
            item["drops_kept"] = any(
                (item["domain"], term) in kept for term in item["drop_aliases"]
            )
        checked.append(item)
    return leave_out_ended_overlaps(store, checked)


def leave_out_ended_overlaps(store: Store, items: list[TidyItem]) -> list[TidyItem]:
    """Take each overlap that another change of the plan ends out of the pairs to keep.

    A keep is safe, so the server could save it against the change that the judge suggests.
    When the user does not apply that change, the overlap waits in Alias overlaps.
    """
    dropped = {
        (item["domain"], alias)
        for item in items
        for alias in item.get("drop_aliases", [])
    }
    removed = {item["domain"] for item in items if item["kind"] == "remove"}
    merged = [
        {item["domain"], item["merge_into"]}
        for item in items
        if item["kind"] == "merge"
    ]
    nodes = {
        domain: {
            **node,
            "aliases": [
                alias
                for alias in node.get("aliases", [])
                if (domain, alias) not in dropped
            ],
        }
        for domain, node in store.nodes.items()
    }
    # A removed term can end the overlap of a term of the other domain too.
    remaining = catalog_overlaps(nodes)

    def stays(row: dict[str, str]) -> bool:
        pair = {row["domain"], row["also_labels"]}
        return row in remaining and not pair & removed and pair not in merged

    left = []
    for item in items:
        if item["kind"] == "keep_overlap":
            item["overlaps"] = [row for row in item["overlaps"] if stays(row)]
            if not item["overlaps"]:
                continue
        left.append(item)
    return left


def item_name(item: TidyItem) -> str:
    """Name what a change is about, for the reason why the plan leaves it out."""
    if "new_domain" in item:
        return item["new_domain"]["id"]
    return item.get("domain") or item.get("module") or "An overlap"
