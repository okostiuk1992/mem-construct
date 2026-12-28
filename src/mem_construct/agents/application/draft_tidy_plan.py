"""Ask the judge for the suggested changes of the domain catalog."""

from collections.abc import Mapping, Set
from pathlib import Path
from typing import Any, TypedDict

from mem_construct.agents.application.suggest_task_domains import (
    JudgeFailures,
    OpenStore,
    Proceed,
    judge_module_move,
    review_domain_health,
    overlap_tasks,
    replay_tasks,
    suggest_overlap,
)
from mem_construct.agents.application.tidy_catalog import (
    ADVICE,
    DIALOG_KINDS,
    PRIORITY_KINDS,
    PlanModules,
    REVIEW,
    SAFE,
    TidyItem,
    changes_no_term,
    domain_change,
    module_items,
    overlap_pairs,
)
from mem_construct.classification.domain.modules import ModuleSuggestion
from mem_construct.classification.infrastructure.catalog_files import (
    module_name,
    tracked_code_files,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import (
    OverlapKey,
    TaskLookup,
    overlap_key,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent

# The kinds of change that the plan takes from the analysis of the domains.
HEALTH_KINDS = frozenset(
    {"aliases", "merge", "remove", "background", "foreground", "split"}
)

# The pairs of overlapping domains that a plan in the background asks the judge about: the
# pairs that wait before the kept ones, and then the pairs with the most recent tasks. Each
# pair is one request. A plan of the user reads each pair that waits.
OVERLAP_PAIRS_MAX = 5
NO_EFFECT = "No recent task got both domains for these terms."
NO_MODULE = "No module of the project has this name now."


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
