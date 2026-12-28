"""Keep the tidy-up plan of a store, and make it follow the domain catalog."""

import hashlib
import json
import secrets
from typing import cast

from mem_construct.agents.application.suggest_task_domains import (
    overlap_confidence,
    preview_priorities,
)
from mem_construct.agents.application.tidy_catalog import (
    ADVICE,
    TidyItem,
    TidyPlan,
    checked_tidy_items,
    module_items,
    plan_modules,
)
from mem_construct.memory.application.store import Store

# The kinds of change that settle a module without a domain. The suggestions in the store
# give them, so the plan makes them again after each change of the catalog.
MODULE_KINDS = ("place_module", "share_module", "new_domain")

# The characters of the digest in the token of an outdated plan.
TOKEN_DIGEST_LENGTH = 16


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


def fit_to_catalog(store: Store, plan: TidyPlan) -> bool:
    """Make a plan for an earlier catalog a plan for the catalog as it is now, and save nothing.

    The plan keeps the suggestions that the catalog can still take. Its token then names that
    catalog and the changes that settle a module. Those changes come from the store on each
    read, so a page can apply only the changes that it showed. Return whether the plan was old.
    """
    version = store.current_catalog_version()
    if plan["catalog_version"] == version:
        return False
    plan["outdated"] = True
    keep_plan_current(store, plan, plan["items"])
    modules = [
        [item["id"], *module_decision(item), item.get("modules")]
        for item in plan["items"]
        if item["kind"] in MODULE_KINDS
    ]
    shown = hashlib.sha256(json.dumps([version, modules]).encode()).hexdigest()
    plan["token"] = f"{plan['token']}.{shown[:TOKEN_DIGEST_LENGTH]}"
    return True


def current_tidy_plan(store: Store) -> TidyPlan | None:
    """Return the plan of the store for the catalog as it is now, and save nothing."""
    plan = stored_tidy_plan(store)
    if plan:
        fit_to_catalog(store, plan)
    return plan


def plan_of_token(store: Store, token: str) -> TidyPlan:
    """Return the plan that a page shows. Refuse a plan or a catalog that changed after that."""
    plan = current_tidy_plan(store)
    if plan is None or plan["token"] != token:
        raise ValueError("The plan changed. Reload the page.")
    return plan


def shown_tidy_plan(store: Store) -> TidyPlan | None:
    """Return the plan of the store with the current effect of its changes, and save nothing.

    A file that came after the plan can have the name of a term, and the catalog keeps
    its version then."""
    plan = stored_tidy_plan(store)
    if plan and not fit_to_catalog(store, plan):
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
    refresh_impacts(store, plan)


def refresh_impacts(store: Store, plan: TidyPlan) -> None:
    """Count the effect of each change of a priority again for the catalog as it is now."""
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
    # The user can apply an outdated plan. The judge did not read the other change then.
    if plan.get("outdated"):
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
    """Count the changes that the user can apply now."""
    plan = shown_tidy_plan(store)
    return sum(item["risk"] != ADVICE for item in plan["items"]) if plan else 0


def save_tidy_plan(store: Store, plan: TidyPlan) -> None:
    """Keep the plan with a new token. A page with an earlier state of the plan then applies nothing."""
    plan["token"] = secrets.token_urlsafe(8)
    store.save_tidy_plan(plan)


def follow_promotion(store: Store, version: str) -> None:
    """Keep the plan of the catalog that had this version before the user promoted aliases.

    This computer used the aliases already, so the suggestions of the judge stay useful.
    The changes are checked against the new catalog.
    """
    plan = stored_tidy_plan(store)
    if plan and plan["catalog_version"] == version:
        keep_plan_current(store, plan, plan["items"])
        save_tidy_plan(store, plan)
