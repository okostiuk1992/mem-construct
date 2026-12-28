"""Prepare the plan of suggested changes of a domain catalog for the Domains page."""

from datetime import UTC, datetime

from mem_construct.agents.application.suggest_task_domains import (
    JudgeFailures,
    OpenStore,
    Proceed,
    judge_waiting_modules,
)
from mem_construct.agents.application.draft_tidy_plan import (
    MoveAnswers,
    draft_tidy_items,
    judge_lost_modules,
    lost_modules,
    move_lost_modules,
)
from mem_construct.agents.application.keep_tidy_plan import (
    save_tidy_plan,
)
from mem_construct.agents.application.tidy_catalog import (
    TidyPlan,
    checked_tidy_items,
    leave_out_refused_aliases,
    plan_modules,
)
from mem_construct.classification.domain.catalog import catalog_overlaps
from mem_construct.memory.application.store_catalog import (
    CatalogChanged,
    overlap_key,
)
from mem_construct.memory.application.catalog_sample import (
    CATALOG_EVIDENCE_TASKS,
    catalog_sample,
    used_domains,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


def prepare_tidy_plan(
    open_store: OpenStore,
    judge: JudgeAgent,
    *,
    read_modules: Proceed | None = None,
) -> TidyPlan:
    """Ask the judge for the changes of the catalog, and keep them as the plan of the store.

    The judge runs outside the store lock. A catalog that changes meanwhile gets no plan.
    With read_modules, the plan covers all work of the catalog. The judge first gets the
    source code of each module without a suggestion, and the store keeps each answer, also
    without a plan. Before each module, read_modules gets the number of finished modules
    and their total, and False skips the other modules. The judge then also reads each pair
    of domains that waits, and each module that a change leaves without a domain. The
    modules of the changes are a second count for read_modules, and after a stop the
    judge gets none of them.
    """
    with open_store(False) as store:
        version = store.current_catalog_version()
    failures, stopped = JudgeFailures(), None
    if read_modules:
        stopped = judge_waiting_modules(open_store, read_modules, failures, judge)

    with open_store(False) as store:
        if store.current_catalog_version() != version:
            raise CatalogChanged
        sample = catalog_sample(store, CATALOG_EVIDENCE_TASKS)
        nodes = store.nodes
        files = store.domain_files()
        kept = {overlap_key(overlap) for overlap in store.kept_overlaps()}
        modules = plan_modules(store)

    lookups = sample["lookups"]
    draft = draft_tidy_items(
        judge,
        nodes,
        sample["texts"],
        lookups,
        sample["active"],
        files=files,
        used=used_domains(sample),
        overlaps=catalog_overlaps(nodes),
        kept=kept,
        modules=modules,
        read_all=read_modules is not None,
        failures=failures,
    )
    if stopped:
        draft["unanswered"].insert(0, stopped)

    with open_store(False) as store:
        if store.current_catalog_version() != version:
            raise CatalogChanged
        refused = leave_out_refused_aliases(store, draft["items"])
        lost = lost_modules(store, draft["items"])
    answers: dict[str, MoveAnswers] = {}
    # A catalog without enough domains needs those first, so the judge reads no module.
    if read_modules and not modules["needs_more_domains"]:
        answers = judge_lost_modules(
            open_store, lost, judge, read_modules, draft["unanswered"], failures
        )

    with open_store(False) as store:
        if store.current_catalog_version() != version:
            raise CatalogChanged
        for item in draft["items"]:
            if found := lost.get(item["id"]):
                refused += move_lost_modules(
                    store, item, found, answers.get(item["id"], {})
                )
        plan = TidyPlan(
            created=datetime.now(UTC).isoformat(timespec="seconds"),
            judge=judge.name,
            recent=CATALOG_EVIDENCE_TASKS,
            catalog_version=version,
            tasks=len(lookups),
            latest_task=lookups[0]["task"] if lookups else None,
            items=checked_tidy_items(store, draft["items"], refused),
            problems=modules["problems"],
            refused=refused,
            unanswered=draft["unanswered"],
            unread_pairs=draft["unread_pairs"],
            unread_modules=modules["unread"],
            needs_more_domains=modules["needs_more_domains"],
            unread_moves=sum(
                len(answers.get(item, {})) < len(found["modules"])
                for item, found in lost.items()
            ),
        )
        save_tidy_plan(store, plan)
    return plan
