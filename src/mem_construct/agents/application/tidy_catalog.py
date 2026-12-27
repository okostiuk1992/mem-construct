"""Gather the suggested changes of the domain catalog in one plan, and apply the selected ones."""

import secrets
from collections.abc import Collection, Mapping, Set
from typing import Any, NotRequired, TypedDict, cast

from mem_construct.agents.application.suggest_task_domains import (
    BackgroundImpact,
    OverlapConfidence,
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
from mem_construct.classification.domain.modules import ModuleSuggestion
from mem_construct.classification.infrastructure.catalog_files import (
    module_coverage,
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
HEALTH_KINDS = frozenset(
    {"aliases", "merge", "remove", "background", "foreground", "split"}
)
# The pairs of overlapping domains that one plan asks the judge about: the pairs that wait
# before the kept ones, and then the pairs with the most recent tasks. Each pair is one request.
OVERLAP_PAIRS_MAX = 5
# The modules that one plan asks the judge about. Each module is one request.
PLAN_MODULES_MAX = 10
NO_EFFECT = "No recent task got both domains for these terms."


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
    # The modules with a suggestion that the plan cannot apply: a new domain, or shared.
    other_modules: NotRequired[int]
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
) -> tuple[list[TidyItem], int]:
    """Return the changes for the pairs of overlapping domains, and the number of pairs
    that the judge did not read.

    The judge reads the pairs that changed the domains of a recent task, up to
    OVERLAP_PAIRS_MAX. A pair without such a task in lookups is kept, and only
    that keep is safe. The caller passes the tasks of the whole window of a plan.
    kept has the keys of the overlaps that the user or the team decided to keep. The
    judge reads them again, and the plan lists them only for a change of terms.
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
        if asked == OVERLAP_PAIRS_MAX:
            unread += 1
            continue
        asked += 1
        try:
            item = overlap_item(judge, nodes, lookups, rows, kept)
        except RuntimeError as exc:
            unanswered.append(str(exc) or type(exc).__name__)
            continue
        if item:
            items.append(item)
    return items, unread


def module_items(
    nodes: dict[str, dict[str, Any]], suggestions: Mapping[str, ModuleSuggestion]
) -> list[TidyItem]:
    """Return a change for each module that has a suggestion for a domain of the catalog."""
    return [
        TidyItem(
            id="",
            kind="place_module",
            risk=REVIEW,
            reason=suggestion["reason"],
            domain=suggestion["domain"],
            module=path,
        )
        for path, suggestion in suggestions.items()
        if suggestion["domain"] in nodes
    ]


class PlanModules(TypedDict):
    """The modules without a domain, as a plan reads them."""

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
    other_modules: int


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
    modules: Mapping[str, ModuleSuggestion],
) -> TidyDraft:
    """Ask the judge for the changes of the catalog.

    The judge gets the catalog and counts, as the analysis and the overlap suggestion do.
    A part that fails leaves the other parts in the draft.
    """
    unanswered: list[str] = []
    items: list[TidyItem] = []
    try:
        items += health_items(judge, nodes, texts, lookups, active, files, used)
    except RuntimeError as exc:
        unanswered.append(str(exc) or type(exc).__name__)
    pairs, unread = overlap_items(judge, nodes, lookups, overlaps, kept, unanswered)
    items += pairs
    placed = module_items(nodes, modules)
    items += placed
    for number, item in enumerate(items, 1):
        item["id"] = f"t{number}"
    return TidyDraft(
        items=items,
        unanswered=unanswered,
        unread_pairs=unread,
        other_modules=len(modules) - len(placed),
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
    store: Store, item: TidyItem, version: str, files: list[str]
) -> str | None:
    """Give a change of the plan its effect on the catalog and the files as they are now:
    the memories of a merge, or the risk and the placed modules of a change of terms.

    Return why the catalog cannot take the change, or None.
    """
    kind = item["kind"]
    if kind == "keep_overlap":
        current = catalog_overlaps(store.nodes)
        if any(overlap not in current for overlap in item["overlaps"]):
            return "The catalog no longer has this overlap."
        return None
    domain = item["domain"]
    if domain not in store.nodes:
        return "The catalog no longer has this domain."
    if kind in PRIORITY_KINDS:
        if is_background(store.nodes, domain) == (kind == "background"):
            return "The domain has this priority already."
        return None
    if kind == "place_module":
        shared = shared_modules(store.catalog_path())
        coverage = module_coverage(files, store.nodes, shared)
        if item["module"] not in coverage["uncovered_modules"]:
            return (
                f"{item['module']} has a domain now, or the project no longer has it."
            )
        return None
    if kind not in ("aliases", "merge", "remove"):
        return None
    try:
        effect = store.plan_domain_change(domain_change(store, item), version, files)
    except ValueError as exc:
        return str(exc)
    if kind == "merge":
        memories = effect["memories"]
        item["memories"] = memories["active"] + memories["waiting"]
    if kind == "aliases":
        placed = effect["placed_modules"]
        item["placed_modules"] = placed
        # A removed term changes which memories a task gets, and a placed module its domain.
        item["risk"] = REVIEW if item["drop_aliases"] or placed else SAFE
    return None


def checked_tidy_items(
    store: Store, items: list[TidyItem], refused: list[str]
) -> list[TidyItem]:
    """Drop each change and each new term that the catalog cannot take, and add the reason
    to refused. Update the effect of the other changes."""
    version = store.current_catalog_version()
    files = tracked_code_files(store.root)
    kept = {(row["domain"], row["alias"]) for row in store.kept_overlaps()}
    refused += leave_out_refused_aliases(store, items)
    checked = []
    for item in items:
        if item["kind"] == "aliases" and changes_no_term(item):
            continue
        problem = refresh_item(store, item, version, files)
        if problem:
            name = item.get("domain", "An overlap")
            refused.append(f"{name}: {problem}")
            continue
        if item["kind"] == "aliases":
            # The user can keep an overlap after the plan, and the catalog keeps its version.
            item["drops_kept"] = any(
                (item["domain"], term) in kept for term in item["drop_aliases"]
            )
        checked.append(item)
    return checked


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


def keep_plan_current(store: Store, plan: TidyPlan, items: list[TidyItem]) -> None:
    """Make the plan the plan of the catalog as it is now, with the changes that it can take."""
    plan["items"] = checked_tidy_items(store, items, plan["refused"])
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
    plan = stored_tidy_plan(store)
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
    if kind in ("aliases", "merge", "remove"):
        store.change_domain(domain_change(store, item), version, may_place=may_place)
    elif kind in PRIORITY_KINDS:
        store.set_domain_priorities({item["domain"]: kind == "background"}, version)
    elif kind == "keep_overlap":
        store.keep_overlaps(item["overlaps"])
    elif kind == "place_module":
        store.assign_module(item["module"], item["domain"])
    else:
        raise ValueError("The plan cannot apply this change.")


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
    try:
        try:
            for item in chosen:
                try:
                    apply_tidy_item(
                        store, item, (shown_modules or {}).get(item["id"], ())
                    )
                except ValueError as exc:
                    failed.append(FailedItem(id=item["id"], error=str(exc)))
                    continue
                applied.add(item["id"])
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


def check_reviewed_item(store: Store, token: str, item_id: str, domain: str) -> None:
    """Refuse a change that the user saves in the dialog of a domain as a change of the plan,
    unless the plan is for the catalog as it is now and holds a change of this domain.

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
            if item["kind"] in DIALOG_KINDS and item["domain"] == domain:
                return
            break
    raise ValueError("Select a change of the plan.")


def drop_reviewed_item(store: Store, token: str, item_id: str) -> None:
    """Take a change out of the plan after the user saved it in the dialog of its domain.

    check_reviewed_item accepted the change before the catalog changed. The other
    changes are checked against the new catalog, so the plan stays its plan.
    """
    plan = stored_tidy_plan(store)
    if plan is None or plan["token"] != token:
        raise ValueError("The plan changed. Reload the page.")
    left = [item for item in plan["items"] if item["id"] != item_id]
    keep_plan_current(store, plan, left)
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
