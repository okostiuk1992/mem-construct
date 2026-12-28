"""Gather the suggested changes of the domain catalog in one plan, and apply the selected ones."""

import secrets
from collections.abc import Collection, Mapping, Set
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from mem_construct.agents.application.suggest_task_domains import (
    BackgroundImpact,
    JudgeFailures,
    OpenStore,
    OverlapConfidence,
    Proceed,
    judge_module_move,
    overlap_confidence,
    preview_priorities,
    review_domain_health,
    overlap_tasks,
    replay_tasks,
    suggest_overlap,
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
from mem_construct.classification.infrastructure.catalog_files import (
    module_domains,
    module_name,
    shared_modules,
    tracked_code_files,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import (
    CatalogChanged,
    OverlapKey,
    TaskLookup,
    overlap_key,
)
from mem_construct.memory.application.store_domains import DomainPlan
from mem_construct.memory.application.store_modules import needs_more_domains
from mem_construct.workspace.infrastructure.settings import JudgeAgent

# The user can apply a safe change without a look at each memory. It moves no memory.
SAFE, REVIEW, ADVICE = "safe", "review", "advice"
# A safe change takes nothing away and places no module: the page selects it at the start,
# and the server can save it by itself. refresh_item and overlap_items give the two safe cases.
# Each other change needs a look, and advice has no step that the plan can apply.
# The kinds of change that the plan takes from the analysis of the domains.
PRIORITY_KINDS = ("background", "foreground")
# The kinds of change that the user can review and adjust in the dialog of the domain.
DIALOG_KINDS = ("aliases", "merge", "remove")
# The kinds of change that settle a module without a domain. The suggestions in the store
# give them, so the plan makes them again after each change of the catalog.
MODULE_KINDS = ("place_module", "share_module", "new_domain")
HEALTH_KINDS = frozenset(
    {"aliases", "merge", "remove", "background", "foreground", "split"}
)
# The pairs of overlapping domains that a plan in the background asks the judge about: the
# pairs that wait before the kept ones, and then the pairs with the most recent tasks. Each
# pair is one request. A plan of the user reads each pair that waits.
OVERLAP_PAIRS_MAX = 5
NO_EFFECT = "No recent task got both domains for these terms."
NO_MODULE = "No module of the project has this name now."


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


def add_reason(reasons: list[str], error: Exception) -> None:
    """Add why the judge gave no answer. One reason stands for each request with it."""
    reason = str(error) or type(error).__name__
    if reason not in reasons:
        reasons.append(reason)


def health_items(
    judge: JudgeAgent,
    nodes: dict[str, dict[str, Any]],
    texts: list[str],
    lookups: list[TaskLookup],
    active: list[list[str]],
    files: Mapping[str, int],
    used: set[str],
) -> list[TidyItem]:
    """Return the changes that the judge suggests for single domains."""
    report = review_domain_health(
        judge, nodes, texts, lookups, active, files=files, used=used
    )
    items = []
    for suggestion in report["suggestions"]:
        kind = suggestion["action"]
        if kind not in HEALTH_KINDS:
            continue
        item = TidyItem(
            id="",
            kind=kind,
            risk=ADVICE if kind == "split" else REVIEW,
            reason=suggestion["reason"],
            domain=suggestion["id"],
        )
        if kind == "aliases":
            item["add_aliases"] = suggestion.get("add_aliases", [])
            item["drop_aliases"] = suggestion.get("drop_aliases", [])
            if changes_no_term(item):
                continue
        impact = suggestion.get("impact")
        if kind in PRIORITY_KINDS and impact:
            item["impact"] = impact
        if "overlap_confidence" in suggestion:
            item["confidence"] = suggestion["overlap_confidence"]
        if kind == "merge":
            into = suggestion.get("merge_into")
            if not into:
                continue
            item["merge_into"] = into
        items.append(item)
    return items


def kept_overlap(overlaps: list[dict[str, str]], risk: str, reason: str) -> TidyItem:
    """Return the change that keeps the overlaps of one pair of domains."""
    return TidyItem(
        id="", kind="keep_overlap", risk=risk, reason=reason, overlaps=overlaps
    )


def overlap_item(
    judge: JudgeAgent,
    nodes: dict[str, dict[str, Any]],
    lookups: list[TaskLookup],
    overlaps: list[dict[str, str]],
    kept: Set[OverlapKey],
) -> TidyItem | None:
    """Ask the judge about one pair of domains. Return None when the user keeps it already."""
    suggestion = suggest_overlap(judge, nodes, overlaps, lookups)
    domain, dropped = suggestion["id"], suggestion["drop_aliases"]
    # suggest_overlap gives a domain with each change of aliases.
    if domain is None:
        waiting = [row for row in overlaps if overlap_key(row) not in kept]
        return kept_overlap(waiting, REVIEW, suggestion["reason"]) if waiting else None

    return TidyItem(
        id="",
        kind="aliases",
        # refresh_item finds the safe changes of terms, because it knows the modules.
        risk=REVIEW,
        reason=suggestion["reason"],
        domain=domain,
        add_aliases=suggestion["add_aliases"],
        drop_aliases=dropped,
    )


def overlap_items(
    judge: JudgeAgent,
    nodes: dict[str, dict[str, Any]],
    lookups: list[TaskLookup],
    overlaps: list[dict[str, str]],
    kept: Set[OverlapKey],
    unanswered: list[str],
    *,
    read_all: bool,
    failures: JudgeFailures,
) -> tuple[list[TidyItem], int]:
    """Return the changes for the pairs of overlapping domains, and the number of pairs
    that the judge did not read.

    The judge reads the pairs that changed the domains of a recent task, up to
    OVERLAP_PAIRS_MAX. A pair without such a task in lookups is kept, and only
    that keep is safe. The caller passes the tasks of the whole window of a plan.
    kept has the keys of the overlaps that the user or the team decided to keep. The
    judge reads them again, and the plan lists them only for a change of terms.
    With read_all, the judge reads each pair that waits. A kept pair past the limit is
    settled, so it does not count as unread then. After too many
    failures, the judge reads no other pair.
    """
    replay = replay_tasks(nodes, lookups)
    counted = []
    for rows in overlap_pairs(overlaps):
        found = overlap_tasks(rows, replay)
        tasks = {task["id"] for item in found for task in item["tasks"]}
        waiting = [row for row in rows if overlap_key(row) not in kept]
        counted.append((len(tasks), rows, waiting))
    counted.sort(key=lambda pair: (bool(pair[2]), pair[0]), reverse=True)

    items = []
    asked, unread = 0, 0
    for count, rows, waiting in counted:
        if not count:
            if waiting:
                items.append(kept_overlap(waiting, SAFE, NO_EFFECT))
            continue
        past_limit = asked >= OVERLAP_PAIRS_MAX and not (read_all and waiting)
        if past_limit or failures.stop:
            unread += bool(waiting) or not read_all
            continue
        asked += 1
        try:
            item = overlap_item(judge, nodes, lookups, rows, kept)
        except RuntimeError as exc:
            add_reason(unanswered, exc)
            failures.add()
            continue
        failures.clear()
        if item:
            items.append(item)
    return items, unread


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


def stale_name_items(
    gaps: Mapping[str, list[Any]], items: list[TidyItem]
) -> list[TidyItem]:
    """Return the changes that remove the names of modules that the project no longer has.

    items has the other changes of the plan. A name that one of them removes needs no
    second change.
    """
    dropped = {
        (item["domain"], alias)
        for item in items
        for alias in item.get("drop_aliases", [])
    }
    gone = {item["domain"] for item in items if item["kind"] == "remove"}
    names: dict[str, list[str]] = {}
    for row in gaps["stale_module_aliases"]:
        domain, alias = row["domain"], row["alias"]
        if domain not in gone and (domain, alias) not in dropped:
            names.setdefault(domain, []).append(alias)
    aliases = [
        TidyItem(
            id="",
            kind="aliases",
            risk=REVIEW,
            reason=NO_MODULE,
            domain=domain,
            add_aliases=[],
            drop_aliases=stale,
        )
        for domain, stale in names.items()
    ]
    shared = [
        TidyItem(
            id="", kind="unshare_module", risk=REVIEW, reason=NO_MODULE, module=name
        )
        for name in gaps["stale_shared_modules"]
    ]
    return aliases + shared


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


class TidyDraft(TypedDict):
    """The changes that the judge suggested, before the catalog checks them."""

    items: list[TidyItem]
    unanswered: list[str]
    unread_pairs: int


def draft_tidy_items(
    judge: JudgeAgent,
    nodes: dict[str, dict[str, Any]],
    texts: list[str],
    lookups: list[TaskLookup],
    active: list[list[str]],
    *,
    files: Mapping[str, int],
    used: set[str],
    overlaps: list[dict[str, str]],
    kept: Set[OverlapKey],
    modules: PlanModules,
    read_all: bool,
    failures: JudgeFailures,
) -> TidyDraft:
    """Ask the judge for the changes of the catalog.

    The judge gets the catalog and counts, as the analysis and the overlap suggestion do.
    A part that fails leaves the other parts in the draft. After too many failures, the
    judge gets no other request. With read_all, the judge reads each pair of domains that waits.
    """
    unanswered: list[str] = []
    items: list[TidyItem] = []
    if not failures.stop:
        try:
            items += health_items(judge, nodes, texts, lookups, active, files, used)
        except RuntimeError as exc:
            add_reason(unanswered, exc)
            failures.add()
        else:
            failures.clear()
    pairs, unread = overlap_items(
        judge,
        nodes,
        lookups,
        overlaps,
        kept,
        unanswered,
        read_all=read_all,
        failures=failures,
    )
    items += pairs
    # A stale name goes before a merge can move it to the other domain.
    items = stale_name_items(modules["gaps"], items) + items
    # The places of the modules come last, so they follow a merge of their domain.
    items += module_items(nodes, modules["suggestions"])
    for number, item in enumerate(items, 1):
        item["id"] = f"t{number}"
    return TidyDraft(
        items=items,
        unanswered=unanswered,
        unread_pairs=unread,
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


class LostModules(TypedDict):
    """The modules that a change leaves without a domain, and the catalog after it."""

    modules: list[str]
    nodes: dict[str, dict[str, Any]]


def lost_modules(store: Store, items: list[TidyItem]) -> dict[str, LostModules]:
    """Return the modules that each change leaves without a domain, by the ID of the change."""
    version = store.current_catalog_version()
    files = tracked_code_files(store.root)
    lost = {}
    for item in items:
        if item["kind"] not in DIALOG_KINDS:
            continue
        try:
            effect = store.plan_domain_change(
                domain_change(store, item), version, files
            )
        except ValueError:
            # checked_tidy_items leaves this change out, and says why.
            continue
        if effect["uncovered_modules"]:
            lost[item["id"]] = LostModules(
                modules=effect["uncovered_modules"], nodes=effect["nodes"]
            )
    return lost


# The next domain of each module that the judge read, by its path.
MoveAnswers = dict[str, ModuleSuggestion]


def judge_lost_modules(
    open_store: OpenStore,
    lost: Mapping[str, LostModules],
    judge: JudgeAgent,
    proceed: Proceed,
    unanswered: list[str],
    failures: JudgeFailures,
) -> dict[str, MoveAnswers]:
    """Ask the judge for the next domain of each module that a change leaves without one.

    Return the answers by the ID of the change. A change without an answer has no entry.
    proceed works as in revalidate_catalog_change. After too many failures, the judge
    reads no other module. unanswered gets the reason of each module without an answer,
    such as a file without a commit.
    """
    answers: dict[str, MoveAnswers] = {}
    moves = [(item, path) for item, found in lost.items() for path in found["modules"]]
    for done, (item, path) in enumerate(moves):
        if failures.stop or not proceed(done, len(moves)):
            return answers
        nodes = lost[item]["nodes"]
        try:
            answer = judge_module_move(open_store, path, nodes, judge)
        except ValueError as exc:
            add_reason(unanswered, ValueError(f"{path}: {exc}"))
            continue
        except RuntimeError as exc:
            add_reason(unanswered, exc)
            failures.add()
            continue
        failures.clear()
        answers.setdefault(item, {})[path] = answer
    proceed(len(moves), len(moves))
    return answers


def move_lost_modules(
    store: Store, item: TidyItem, lost: LostModules, answers: MoveAnswers
) -> list[str]:
    """Give each module that a change leaves without a domain the one that the judge selected.

    A module without another domain keeps its terms in the change of terms. Return why
    each of these terms stays. A merge or a removal cannot keep a term, so
    checked_tidy_items leaves it out of the plan.
    """
    moved: dict[str, str | None] = {}
    # One name covers each module that has it, so these modules go to one domain.
    targets: dict[str, str | None] = {}
    files = tracked_code_files(store.root)
    reasons = []
    for path in lost["modules"]:
        answer = answers.get(path)
        why = f"{path} has no other domain"
        if path not in answers:
            why = f"the judge did not read {path}"
        if answer and not answer["new_domain"] and answer["domain"] != item["domain"]:
            target = targets.setdefault(module_name(path), answer["domain"])
            problem = store.module_move_problem(lost["nodes"], path, target, files)
            if not problem:
                moved[path] = target
                continue
            why = problem.rstrip(".")
        if item["kind"] != "aliases":
            continue
        names = {module_name(path), *Path(path).parent.parts}
        names = {name.casefold() for name in names}
        stay = [term for term in item["drop_aliases"] if term.casefold() in names]
        item["drop_aliases"] = [t for t in item["drop_aliases"] if t not in stay]
        reasons += [
            f'{item["domain"]}: "{term}" stays, because {why}.' for term in stay
        ]
    item["moved_modules"] = moved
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
    return checked


def item_name(item: TidyItem) -> str:
    """Name what a change is about, for the reason why the plan leaves it out."""
    if "new_domain" in item:
        return item["new_domain"]["id"]
    return item.get("domain") or item.get("module") or "An overlap"


def stored_tidy_plan(store: Store) -> TidyPlan | None:
    """Return the plan of the store. A plan in the format of an earlier version counts
    as no plan, so the user prepares a new one."""
    plan = store.tidy_plan()
    if plan is None:
        return None
    # An earlier version kept the refused changes in problems. Its plan stays usable.
    plan.setdefault("refused", [])
    if not TidyPlan.__required_keys__ <= plan.keys():
        return None
    return cast(TidyPlan, plan)


def shown_tidy_plan(store: Store) -> TidyPlan | None:
    """Return the plan of the store with the current effect of its changes, and save nothing.

    A file that came after the plan can have the name of a term, and the catalog keeps
    its version then."""
    plan = stored_tidy_plan(store)
    if plan and plan["catalog_version"] == store.current_catalog_version():
        plan["items"] = checked_tidy_items(store, plan["items"], plan["refused"])
    return plan


def module_decision(item: TidyItem) -> tuple[str, str, str]:
    """Name the decision of a change that settles a module, so its ID can stay."""
    if item["kind"] == "new_domain":
        return item["kind"], item["new_domain"]["id"], ""
    return item["kind"], item["module"], item.get("domain", "")


def keep_plan_current(store: Store, plan: TidyPlan, items: list[TidyItem]) -> None:
    """Make the plan the plan of the catalog as it is now, with the changes that it can take."""
    modules = plan_modules(store)
    left = [item for item in items if item["kind"] not in MODULE_KINDS]
    earlier = {
        module_decision(item): item["id"]
        for item in plan["items"]
        if item["kind"] in MODULE_KINDS
    }
    for item in module_items(store.nodes, modules["suggestions"]):
        item["id"] = earlier.get(module_decision(item), "")
        left.append(item)
    # A change that stays keeps its ID, and a new decision about a module gets a new one.
    used = {int(item["id"][1:]) for item in plan["items"] if item["id"]}
    for number, item in enumerate(left, max(used, default=0) + 1):
        item["id"] = item["id"] or f"t{number}"
    plan["items"] = checked_tidy_items(store, left, plan["refused"])
    plan["problems"] = modules["problems"]
    plan["unread_modules"] = modules["unread"]
    plan["needs_more_domains"] = modules["needs_more_domains"]
    plan["catalog_version"] = store.current_catalog_version()
    # The effect of a priority was counted for the earlier catalog.
    shown = [item for item in plan["items"] if "impact" in item]
    if not shown:
        return
    lookups = store.recent_task_lookups(plan["recent"])
    for item in shown:
        background = item["kind"] == "background"
        impact = preview_priorities(store.nodes, {item["domain"]: background}, lookups)
        item["impact"] = impact
        if background:
            item["confidence"] = overlap_confidence(impact)


def tidy_plan_due(store: Store, new_tasks: int) -> bool:
    """Whether the store needs a new plan: it has none, the catalog changed, the judge
    left a part without an answer, or new tasks came.

    new_tasks is the number of tasks after the plan that make it old.
    """
    plan = stored_tidy_plan(store)
    if plan is None or plan["catalog_version"] != store.current_catalog_version():
        return True
    if unanswered_part(plan):
        return True
    # The newest tasks come first. The plan is old when its newest task is not among them.
    tasks = [lookup["task"] for lookup in store.recent_task_lookups(new_tasks)]
    return len(tasks) == new_tasks and plan["latest_task"] not in tasks


def unanswered_part(plan: TidyPlan) -> str | None:
    """Return why the judge left a part of the plan without an answer, or None."""
    return plan["unanswered"][0] if plan["unanswered"] else None


def count_tidy_changes(store: Store) -> int:
    """Count the changes that the user can apply now. A plan for an earlier catalog has none."""
    plan = shown_tidy_plan(store)
    if plan is None or plan["catalog_version"] != store.current_catalog_version():
        return 0
    return sum(item["risk"] != ADVICE for item in plan["items"])


def save_tidy_plan(store: Store, plan: TidyPlan) -> None:
    """Keep the plan with a new token. A page with an earlier state of the plan then applies nothing."""
    plan["token"] = secrets.token_urlsafe(8)
    store.save_tidy_plan(plan)


def apply_tidy_item(store: Store, item: TidyItem, may_place: Collection[str]) -> None:
    """Save one change of the plan through the command of its kind. The store checks it.

    may_place names the modules that a change of terms can place."""
    kind = item["kind"]
    version = store.current_catalog_version()
    if kind == "aliases" and changes_no_term(item):
        raise ValueError("The catalog can take no term of this change now.")
    if kind in DIALOG_KINDS:
        change, moved = domain_change(store, item), item.get("moved_modules", {})
        # A file can come or go after the plan, so only the modules of now move.
        lost = store.plan_domain_change(change, version)["uncovered_modules"]
        if unknown := [path for path in lost if path not in moved]:
            raise ValueError(
                f"The change leaves {unknown[0]} without a domain. Prepare a new plan."
            )
        needed = {path: moved[path] for path in lost}
        store.change_domain(change, version, may_place=may_place, moved_modules=needed)
    elif kind in PRIORITY_KINDS:
        store.set_domain_priorities({item["domain"]: kind == "background"}, version)
    elif kind == "keep_overlap":
        store.keep_overlaps(item["overlaps"])
    elif kind == "unshare_module":
        store.remove_shared_module(item["module"])
    elif kind == "new_domain":
        store.create_module_domain(
            item["new_domain"], item["modules"], may_place=may_place
        )
    elif kind in ("place_module", "share_module"):
        # Another change of the request can cover the module, such as one with its name.
        if item["module"] in store.module_gaps()["uncovered_modules"]:
            store.assign_module(item["module"], item.get("domain"))
        elif not has_place(store, item["module"], item.get("domain")):
            raise ValueError(
                f"Another change gave {item['module']} a different place. "
                "One module name places each file that has it."
            )
    else:
        raise ValueError("The plan cannot apply this change.")


def has_place(store: Store, module: str, domain: str | None) -> bool:
    """Whether a module is in a domain, or in the shared modules without a domain."""
    if domain is None:
        shared = {name.casefold() for name in shared_modules(store.catalog_path())}
        return module_name(module).casefold() in shared
    return domain in module_domains([module], store.nodes)[module]


def follow_merges(item: TidyItem, merged: Mapping[str, str]) -> TidyItem:
    """Return the change with the domains that its modules get after the merges of a request."""

    def current(domain: str) -> str:
        while domain in merged:
            domain = merged[domain]
        return domain

    followed = item.copy()
    if item["kind"] == "place_module":
        followed["domain"] = current(item["domain"])
    if moved := item.get("moved_modules"):
        followed["moved_modules"] = {
            path: domain and current(domain) for path, domain in moved.items()
        }
    return followed


class FailedItem(TypedDict):
    id: str
    error: str


class TidyResult(TypedDict):
    plan: TidyPlan
    applied: int
    failed: list[FailedItem]


def apply_tidy_items(
    store: Store,
    token: str,
    ids: list[str],
    *,
    shown_modules: Mapping[str, Collection[str]] | None = None,
    by_itself: bool = False,
) -> TidyResult:
    """Save the selected changes of the plan, one after another, and keep the rest in the plan.

    The plan must be for the catalog as it is now. A change that the store refuses stays
    in the plan with its reason, and the changes before it stay saved. The other
    changes are then checked against the new catalog. shown_modules has the
    modules that the user saw as an effect of each change, by the ID of the change. A
    change that places another module is refused. With by_itself, the plan lists the saved changes, because no user selected them.
    """
    plan = stored_tidy_plan(store)
    if plan is None or plan["token"] != token:
        raise ValueError("The plan changed. Reload the page.")
    if plan["catalog_version"] != store.current_catalog_version():
        raise CatalogChanged
    chosen = [
        item for item in plan["items"] if item["id"] in ids and item["risk"] != ADVICE
    ]
    if not chosen or len(chosen) != len(set(ids)):
        raise ValueError("Select changes of the plan.")
    # An alias accepted on this computer can come after the plan, and the catalog keeps its
    # version then. The page shows the change without the terms that this alias refuses.
    plan["refused"] += leave_out_refused_aliases(store, chosen)
    applied: set[str] = set()
    failed: list[FailedItem] = []
    merged: dict[str, str] = {}
    try:
        try:
            for item in chosen:
                try:
                    apply_tidy_item(
                        store,
                        follow_merges(item, merged),
                        (shown_modules or {}).get(item["id"], ()),
                    )
                except ValueError as exc:
                    failed.append(FailedItem(id=item["id"], error=str(exc)))
                    continue
                applied.add(item["id"])
                if item["kind"] == "merge":
                    merged[item["domain"]] = item["merge_into"]
        finally:
            # A memory that keeps a foreground domain needs no background domain. The
            # memories are read once, after each priority of the request has changed,
            # also when a later change ends the request.
            if any(i["id"] in applied and i["kind"] in PRIORITY_KINDS for i in chosen):
                store.narrow_background_scopes()
    finally:
        # An error of another kind ends the request. The saved changes still leave the plan.
        if applied:
            left = [item for item in plan["items"] if item["id"] not in applied]
            keep_plan_current(store, plan, left)
            if by_itself:
                plan["applied"] = [item for item in chosen if item["id"] in applied]
            save_tidy_plan(store, plan)
    return TidyResult(plan=plan, applied=len(applied), failed=failed)


def reviewed_moves(
    store: Store, token: str, item_id: str, change: DomainChange
) -> dict[str, str | None]:
    """Return the next domain of each module that a change leaves without one.

    The user saves the change in the dialog of a domain as a change of the plan. Refuse
    it unless the plan is for the catalog as it is now and holds a change of this domain.
    The moves belong to the suggested kind of change, so another kind moves no module.

    The user can save another change than the plan suggested, such as an edit for a
    suggested merge. That is the decision of the user on the suggestion, so it leaves
    the plan too."""
    plan = stored_tidy_plan(store)
    if plan is None or plan["token"] != token:
        raise ValueError("The plan changed. Reload the page.")
    if plan["catalog_version"] != store.current_catalog_version():
        raise CatalogChanged
    for item in plan["items"]:
        if item["id"] == item_id:
            if item["kind"] not in DIALOG_KINDS or item["domain"] != change.id:
                break
            if type(change) is not type(domain_change(store, item)):
                return {}
            version = store.current_catalog_version()
            lost = store.plan_domain_change(change, version)["uncovered_modules"]
            moved = item.get("moved_modules", {})
            return {path: moved[path] for path in lost if path in moved}
    raise ValueError("Select a change of the plan.")


def drop_reviewed_item(store: Store, token: str, item_id: str) -> None:
    """Take a change out of the plan after the user saved it in the dialog of its domain.

    reviewed_moves accepted the change before the catalog changed. The other
    changes are checked against the new catalog, so the plan stays its plan.
    """
    plan = stored_tidy_plan(store)
    if plan is None or plan["token"] != token:
        raise ValueError("The plan changed. Reload the page.")
    left = [item for item in plan["items"] if item["id"] != item_id]
    keep_plan_current(store, plan, left)
    save_tidy_plan(store, plan)


def follow_promotion(store: Store, version: str) -> None:
    """Keep the plan of the catalog that had this version before the user promoted aliases.

    This computer used the aliases already, so the suggestions of the judge stay useful.
    The changes are checked against the new catalog.
    """
    plan = stored_tidy_plan(store)
    if plan and plan["catalog_version"] == version:
        keep_plan_current(store, plan, plan["items"])
        save_tidy_plan(store, plan)


def apply_safe_items(store: Store, token: str) -> None:
    """Save the changes of a plan that need no look, and list them in the plan as applied.

    token names the plan that the server prepared. Another plan, or a plan that a
    user changed meanwhile, stays as it is.
    """
    plan = stored_tidy_plan(store)
    if plan is None or plan["token"] != token:
        return
    ids = [item["id"] for item in plan["items"] if item["risk"] == SAFE]
    if ids:
        apply_tidy_items(store, token, ids, by_itself=True)
