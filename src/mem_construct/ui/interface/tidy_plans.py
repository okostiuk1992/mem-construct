"""Prepare the plan of suggested changes of a domain catalog for the Domains page."""

from datetime import UTC, datetime

from mem_construct.agents.application.suggest_task_domains import (
    OpenStore,
    judge_waiting_modules,
)
from mem_construct.agents.application.tidy_catalog import (
    PLAN_MODULES_MAX,
    TidyPlan,
    checked_tidy_items,
    draft_tidy_items,
    plan_modules,
    save_tidy_plan,
)
from mem_construct.classification.domain.catalog import catalog_overlaps
from mem_construct.memory.application.store_catalog import (
    CatalogChanged,
    overlap_key,
)
from mem_construct.memory.interface.review import (
    CATALOG_EVIDENCE_TASKS,
    catalog_sample,
    used_domains,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


def prepare_tidy_plan(
    open_store: OpenStore, judge: JudgeAgent, *, read_modules: bool
) -> TidyPlan:
    """Ask the judge for the changes of the catalog, and keep them as the plan of the store.

    The judge runs outside the store lock. A catalog that changes meanwhile gets no plan.
    With read_modules, the judge first gets the source code of up to PLAN_MODULES_MAX
    modules without a suggestion. The store keeps each answer, also without a plan.
    """
    with open_store(False) as store:
        version = store.current_catalog_version()
    stopped = None
    if read_modules:
        stopped = judge_waiting_modules(
            open_store, lambda done, _: done < PLAN_MODULES_MAX, judge
        )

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
        modules=modules["suggestions"],
    )
    if stopped:
        draft["unanswered"].insert(0, stopped)

    with open_store(False) as store:
        if store.current_catalog_version() != version:
            raise CatalogChanged
        refused: list[str] = []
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
            other_modules=draft["other_modules"],
        )
        save_tidy_plan(store, plan)
    return plan
