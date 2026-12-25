"""Prepare the plan of suggested changes of a domain catalog for the Domains page."""

from datetime import UTC, datetime

from mem_construct.agents.application.suggest_task_domains import OpenStore
from mem_construct.agents.application.tidy_catalog import (
    TidyPlan,
    checked_tidy_items,
    draft_tidy_items,
    save_tidy_plan,
)
from mem_construct.classification.domain.catalog import catalog_overlaps
from mem_construct.memory.application.store_catalog import (
    CATALOG_CHANGED,
    overlap_key,
)
from mem_construct.memory.interface.review import (
    DOMAIN_HEALTH_WINDOWS,
    catalog_sample,
    used_domains,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


def prepare_tidy_plan(
    open_store: OpenStore, judge: JudgeAgent, recent: int
) -> TidyPlan:
    """Ask the judge for the changes of the catalog, and keep them as the plan of the store.

    The judge runs outside the store lock. A catalog that changes meanwhile gets no plan.
    """
    with open_store(False) as store:
        sample = catalog_sample(store, recent)
        nodes = store.nodes
        version = store.current_catalog_version()
        files = store.domain_files()
        kept = {overlap_key(overlap) for overlap in store.kept_overlaps()}
        waiting = store.module_gaps()["uncovered_modules"]
        modules = store.module_suggestions(waiting)

    lookups = sample["lookups"]
    # Fewer tasks than the window, or the largest window, show the whole recent use.
    whole_window = len(lookups) < recent or recent == max(DOMAIN_HEALTH_WINDOWS)
    draft = draft_tidy_items(
        judge,
        nodes,
        sample["labels"],
        lookups,
        sample["active"],
        files=files,
        used=used_domains(sample),
        overlaps=[
            overlap
            for overlap in catalog_overlaps(nodes)
            if overlap_key(overlap) not in kept
        ],
        whole_window=whole_window,
        modules=modules,
    )

    with open_store(False) as store:
        if store.current_catalog_version() != version:
            raise ValueError(CATALOG_CHANGED)
        problems: list[str] = []
        plan = TidyPlan(
            created=datetime.now(UTC).isoformat(timespec="seconds"),
            judge=judge.name,
            recent=recent,
            catalog_version=version,
            tasks=len(lookups),
            latest_task=lookups[0]["task"] if lookups else None,
            items=checked_tidy_items(store, draft["items"], problems),
            problems=problems,
            unanswered=draft["unanswered"],
            unread_pairs=draft["unread_pairs"],
        )
        save_tidy_plan(store, plan)
    return plan
