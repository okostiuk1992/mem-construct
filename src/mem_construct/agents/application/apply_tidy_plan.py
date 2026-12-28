"""Save the selected changes of the tidy-up plan in the domain catalog."""

from collections.abc import Collection, Mapping
from typing import TypedDict

from mem_construct.agents.application.keep_tidy_plan import (
    current_tidy_plan,
    keep_plan_current,
    plan_of_token,
    save_tidy_plan,
    stored_tidy_plan,
)
from mem_construct.agents.application.tidy_catalog import (
    ADVICE,
    DIALOG_KINDS,
    PRIORITY_KINDS,
    SAFE,
    TidyItem,
    TidyPlan,
    changes_no_term,
    domain_change,
    leave_out_refused_aliases,
)
from mem_construct.classification.domain.changes import DomainChange
from mem_construct.classification.infrastructure.catalog_files import (
    module_domains,
    module_name,
    shared_modules,
)
from mem_construct.memory.application.store import Store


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

    The token names the plan and the catalog that the page showed. A change that the store refuses stays
    in the plan with its reason, and the changes before it stay saved. The other
    changes are then checked against the new catalog. shown_modules has the
    modules that the user saw as an effect of each change, by the ID of the change. A
    change that places another module is refused. With by_itself, the plan lists the saved changes, because no user selected them.
    """
    plan = plan_of_token(store, token)
    chosen = [
        item for item in plan["items"] if item["id"] in ids and item["risk"] != ADVICE
    ]
    if not chosen or len(chosen) != len(set(ids)):
        raise ValueError("Select changes of the plan.")
    # A merge moves the kept pairs of its domain, so the pairs are kept first.
    chosen.sort(key=lambda item: item["kind"] != "keep_overlap")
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
    it unless the page showed this plan for the catalog as it is now, with a change of this domain.
    The moves belong to the suggested kind of change, so another kind moves no module.

    The user can save another change than the plan suggested, such as an edit for a
    suggested merge. That is the decision of the user on the suggestion, so it leaves
    the plan too."""
    plan = plan_of_token(store, token)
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


def drop_reviewed_item(store: Store, item_id: str, version: str) -> None:
    """Take a change out of the plan after the user saved it in the dialog of its domain.

    reviewed_moves accepted the change for the catalog of this version, under the same store
    lock. The other changes are checked against the new catalog, so the plan stays its plan.
    """
    plan = stored_tidy_plan(store)
    if plan is None:
        return
    if plan["catalog_version"] != version:
        plan["outdated"] = True
    left = [item for item in plan["items"] if item["id"] != item_id]
    keep_plan_current(store, plan, left)
    save_tidy_plan(store, plan)


def apply_safe_items(store: Store, token: str) -> None:
    """Save the changes of a plan that need no look, and list them in the plan as applied.

    token names the plan that the server prepared. Another plan, a plan that a
    user changed meanwhile, and a plan for an earlier catalog stay as they are.
    """
    plan = current_tidy_plan(store)
    if plan is None or plan["token"] != token:
        return
    ids = [item["id"] for item in plan["items"] if item["risk"] == SAFE]
    if ids:
        apply_tidy_items(store, token, ids, by_itself=True)
