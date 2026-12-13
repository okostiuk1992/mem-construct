"""Describe the store folders on this machine for the web UI."""

import json
import sqlite3
from pathlib import Path
from typing import TypedDict, cast

from mem_construct.classification.domain.catalog import DOMAIN_FIELD_LIMITS
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import (
    PROJECT_FILE,
    STORE_DIGEST,
    STORE_FILE,
    read_project,
    store_digest,
)
from mem_construct.memory.domain.records import (
    KINDS,
    STATUSES,
)
from mem_construct.memory.infrastructure.database import store_summary


class ViewPreferences(TypedDict, total=False):
    savedFilters: list[dict[str, str]]
    memorySort: str
    memoryTab: str
    taskFilter: str
    status: str
    kind: str
    domain: str
    issue: str


VIEW_OPTIONS = {
    "memorySort": ("id", "last_update", "last_verified", "deliveries", "last_recall"),
    "memoryTab": ("active", "review", "archived", "all"),
    "taskFilter": ("needs", "all", "dismissed"),
    "status": ("", *STATUSES),
    "kind": ("", *KINDS),
    "issue": ("", "missing", "changed"),
}


def checked_preferences(data: object) -> ViewPreferences:
    if not isinstance(data, dict):
        raise ValueError("Supply the view preferences as an object.")
    for key, value in data.items():
        if key == "savedFilters":
            if not isinstance(value, list) or len(value) > 20:
                raise ValueError("Save up to 20 filters per project.")
            for entry in value:
                if (
                    not isinstance(entry, dict)
                    or set(entry)
                    != {
                        "name",
                        "q",
                        "domain",
                        "status",
                        "kind",
                        "issue",
                        "memoryTab",
                        "memorySort",
                    }
                    or not all(isinstance(field, str) for field in entry.values())
                ):
                    raise ValueError("Supply a complete memory filter.")
                if (
                    not entry["name"].strip()
                    or len(entry["name"]) > 60
                    or len(entry["q"]) > 200
                ):
                    raise ValueError("Use a short filter name and search query.")
                checked_preferences(
                    {k: v for k, v in entry.items() if k not in ("name", "q")}
                )
        elif key == "domain":
            if not isinstance(value, str) or len(value) > DOMAIN_FIELD_LIMITS["id"]:
                raise ValueError("Supply a valid domain ID or an empty string.")
        elif key not in VIEW_OPTIONS or value not in VIEW_OPTIONS[key]:
            raise ValueError("The view preferences contain an invalid option.")
    return cast(ViewPreferences, data)


def view_preferences(folder: Path, changes: dict | None) -> ViewPreferences:
    """Read or update the operator's view preferences under the project store lock."""
    path = folder / "ui-preferences.json"
    try:
        saved = checked_preferences(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        saved = ViewPreferences()
    if changes is not None:
        saved.update(checked_preferences(changes))
        atomic(path, json.dumps(saved))
    return saved


class Project(TypedDict):
    digest: str
    name: str | None
    root: str | None
    available: bool
    problem: str | None
    records: dict[str, int]
    pending_aliases: int
    pending_verdicts: int
    failed_checks: int
    linked_sessions: bool
    changed: float


def last_change(folder: Path) -> float:
    """Return the latest write time of the store files, or 0 without them.

    SQLite writes to the -wal file first, so the main file alone can look old.
    A read creates an empty -wal file, so an empty one does not count.
    SQLite deletes the -wal file when its last connection closes, at any time.
    """
    times = []
    for path in (folder / STORE_FILE, folder / f"{STORE_FILE}-wal"):
        try:
            found = path.stat()
        except FileNotFoundError:
            continue
        if found.st_size:
            times.append(found.st_mtime)
    return max(times, default=0.0)


def describe_project(folder: Path) -> Project:
    """Describe one store folder. A store without a project record shows its digest."""
    project = Project(
        digest=folder.name,
        name=None,
        root=None,
        available=False,
        problem=None,
        records={status: 0 for status in STATUSES},
        pending_aliases=0,
        pending_verdicts=0,
        failed_checks=0,
        linked_sessions=False,
        changed=0.0,
    )

    try:
        project["changed"] = last_change(folder)
    except OSError as exc:
        project["problem"] = f"Cannot read the store files: {exc}"

    try:
        record = read_project(folder)
    except (OSError, ValueError) as exc:
        record, project["problem"] = None, str(exc)
    if record is not None:
        project["name"], project["root"] = record["name"], record["root"]
        if store_digest(Path(record["git_common_dir"])) != folder.name:
            project["problem"] = (
                "The project file names the Git folder of another store."
            )
        elif not Path(record["root"]).is_dir():
            project["problem"] = "The repository folder does not exist."
        else:
            project["available"] = True
    elif project["problem"] is None:
        project["problem"] = (
            "This store has no project record. The next task in its repository, "
            "or memc install, records it."
        )

    try:
        summary = store_summary(folder)
    except sqlite3.Error as exc:
        project["available"] = False
        project["problem"] = f"Cannot read the store: {exc}"
    else:
        project["records"] = summary["by_status"]
        project["failed_checks"] = summary["failed_checks"]
        project["pending_aliases"] = summary["pending_aliases"]
        project["pending_verdicts"] = summary["pending_verdicts"]
    return project


def list_projects(state: Path) -> list[Project]:
    """List each store folder that holds a store or a project record."""
    if not state.is_dir():
        return []
    projects = [
        describe_project(folder)
        for folder in state.iterdir()
        if folder.is_dir()
        and STORE_DIGEST.fullmatch(folder.name)
        and ((folder / STORE_FILE).exists() or (folder / PROJECT_FILE).exists())
    ]
    return sorted(
        projects,
        key=lambda p: (p["name"] is None, (p["name"] or "").casefold(), p["digest"]),
    )


class Workspace(TypedDict, total=False):
    last: str
    navWidth: int
    detailWidth: int


def checked_workspace(data: object) -> Workspace:
    if not isinstance(data, dict):
        raise ValueError("Supply the workspace preferences as an object.")
    widths = {"navWidth": (190, 340), "detailWidth": (320, 800)}
    for key, value in data.items():
        if key == "last" and isinstance(value, str) and STORE_DIGEST.fullmatch(value):
            continue
        if key in widths and type(value) is int:
            low, high = widths[key]
            if low <= value <= high:
                continue
        raise ValueError("Invalid workspace preference.")
    return cast(Workspace, data)


def workspace_preferences(state: Path, changes: dict | None) -> Workspace:
    """Keep local preferences across server restarts and port changes."""
    path = state / "ui-workspace.json"
    try:
        saved = checked_workspace(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        saved = Workspace()
    if changes is not None:
        saved.update(checked_workspace(changes))
        atomic(path, json.dumps(saved))
    return saved
