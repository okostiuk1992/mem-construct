"""Use the same JSONL transfer operations in the CLI and the local UI."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TypedDict

from mem_construct.memory.application.store_sharing import SharingStore, ExportItem
from mem_construct.memory.domain.records import check_shared_record
from mem_construct.memory.domain.sharing import encode_changes, Change
from mem_construct.memory.infrastructure.team_git import (
    MAX_TEAM_BYTES,
    snapshot,
    stage_team,
    publish_team,
)
from mem_construct.memory.interface.exchange import parse_exchange


OpenStore = Callable[[], AbstractContextManager[SharingStore]]


class ExportResult(TypedDict, total=False):
    data: str
    message: str


def team_file(data: str) -> list[Change]:
    if len(data.encode()) > MAX_TEAM_BYTES:
        raise ValueError("Use a team file of at most 4 MB.")
    return parse_exchange(data.encode().splitlines()).changes if data else []


def merged_snapshot(store: SharingStore, data: str, items: list[ExportItem]) -> str:
    changes = team_file(data)
    # The export only carries the other lines over, so their domains need no local entry.
    for number, change in enumerate(changes, 1):
        if change["record"]:
            try:
                check_shared_record(change["record"])
            except ValueError as exc:
                raise ValueError(f"Line {number}: {exc}") from exc
    by_lineage = {item["lineage"]: item for item in changes}
    lines = {
        item["lineage"]: line.decode()
        for item, line in zip(
            changes, data.encode().splitlines(keepends=True), strict=True
        )
    }
    for entry in items:
        item = entry["change"]
        old = by_lineage.get(item["lineage"])
        if old and old["revision"] == item["revision"]:
            continue
        if old and not store.team_ancestor(item, old["revision"]):
            raise ValueError(
                "The team has a different revision. Pull the team file and resolve the conflict first."
            )
        lines[item["lineage"]] = encode_changes([item])
    result = "".join(
        line if line.endswith("\n") else line + "\n" for line in lines.values()
    )
    if len(result.encode()) > MAX_TEAM_BYTES:
        raise ValueError("The resulting team file exceeds 4 MB.")
    return result


def send_export(
    open_store: OpenStore,
    items: list[ExportItem],
    destination: str,
    branch: str | None = None,
) -> ExportResult:
    if destination == "download":
        result: ExportResult = {
            "data": encode_changes([item["change"] for item in items])
        }
    elif destination in ("stage", "pr", "direct"):
        with open_store() as store:
            root = store.root
        source = snapshot(root, destination == "stage")
        with open_store() as store:
            if store.root != root:
                raise ValueError("The project moved. Open the project again.")
            current = store.prepare_export(
                [item["memory"] for item in items],
                any(item["private"] for item in items),
            )
            if current != items:
                raise ValueError(
                    "A memory changed during the Git operation. Inspect the selection again."
                )
            data = merged_snapshot(store, source["data"], items)
        if data == source["data"]:
            result = {"message": "The team file already contains these revisions."}
        elif destination == "stage":
            stage_team(root, source["commit"], data)
            result = {"message": "Git staged .memory/team.jsonl."}
        else:
            result = {
                "message": publish_team(
                    root, source["commit"], data, destination == "direct", branch
                )
            }
    else:
        raise ValueError("Select an export destination.")
    with open_store() as store:
        store.finish_export(items, destination)
    return result
