"""Validate team transfer requests from the local project page."""

from typing import Any

from mem_construct.memory.application.store_sharing import Decision
from mem_construct.memory.domain.sharing import encode_changes, fingerprint
from mem_construct.memory.infrastructure.team_git import (
    local_default_branch,
    snapshot,
    team_branch,
    team_diff,
)
from mem_construct.memory.interface.exchange import read_content
from mem_construct.memory.interface.team import OpenStore, send_export, team_file


def decisions(value: object) -> dict[str, Decision]:
    if not isinstance(value, dict):
        raise ValueError("Supply conflict decisions by lineage.")
    result = {}
    for key, choice in value.items():
        if not isinstance(choice, dict) or choice.get("action") not in (
            "keep",
            "accept",
            "merge",
            "both",
            "forget",
        ):
            raise ValueError("Choose how to resolve each conflict.")
        raw = choice.get("record")
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("Supply the merged memory as an object.")
        result[key] = Decision(
            action=choice["action"],
            record=read_content(raw) if raw is not None else None,
        )
    return result


def sharing_request(
    open_store: OpenStore, operation: str, body: dict[str, Any]
) -> object:
    if operation == "status":
        with open_store() as store:
            return {
                "exports": store.export_views(),
                "last_export": store.last_team_export(),
                "activity": store.team_activity(),
                "branch": team_branch(store.root),
                "default_branch": local_default_branch(store.root),
            }
    if operation == "diff":
        commit = body.get("commit")
        if not isinstance(commit, str):
            raise ValueError("Select a team commit.")
        with open_store() as store:
            root = store.root
        return {"diff": team_diff(root, commit)}
    if operation in ("preview", "apply"):
        data = body.get("data")
        remote = None
        if "data" not in body:
            with open_store() as store:
                root = store.root
            remote = snapshot(root)
            data = remote["data"]
        if not isinstance(data, str) or (not remote and not data):
            raise ValueError("Choose a JSONL file with at least one memory.")
        changes = team_file(data)
        with open_store() as store:
            if operation == "preview":
                return {
                    **store.preview_team(changes),
                    "commit": remote["commit"] if remote else None,
                    "default_branch": remote["branch"] if remote else None,
                    "history": remote["history"] if remote else [],
                }
            if remote and body.get("commit") != remote["commit"]:
                raise ValueError("The remote branch changed. Pull the team file again.")
            return store.apply_team(
                changes, body.get("token", ""), decisions(body.get("decisions", {}))
            )
    if operation in ("inspect", "export"):
        ids = body.get("ids")
        redacted = body.get("redact", False)
        if (
            not isinstance(ids, list)
            or not ids
            or not all(type(key) is int and key > 0 for key in ids)
            or type(redacted) is not bool
        ):
            raise ValueError("Select memories and a redaction option.")
        redactions = body.get("redact_ids")
        if "redact_ids" in body:
            if (
                redacted
                or not isinstance(redactions, list)
                or not all(type(key) is int and key in ids for key in redactions)
            ):
                raise ValueError("Select redactions only for memories in this export.")
            redacted = bool(redactions)
        with open_store() as store:
            items = store.prepare_export(ids, redacted)
        if redactions is not None and set(redactions) != {
            item["memory"] for item in items if item["private"]
        }:
            raise ValueError("Review each flagged memory before exporting.")
        token = fingerprint(items)
        if operation == "inspect":
            return {
                "token": token,
                "items": items,
                "data": encode_changes([item["change"] for item in items]),
            }
        if token != body.get("token"):
            raise ValueError("The selection changed. Review the export again.")
        destination = body.get("destination")
        if not isinstance(destination, str) or (
            destination == "direct" and body.get("confirm") is not True
        ):
            raise ValueError("Confirm the export destination.")
        return send_export(open_store, items, destination)
    raise ValueError("Select a team sharing operation.")
