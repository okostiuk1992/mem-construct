"""Describe the store folders on this machine for the web UI."""

import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import TypedDict, cast

from mem_construct.classification.domain.catalog import DOMAIN_FIELD_LIMITS
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import (
    PROJECT_FILE,
    STORE_DIGEST,
    STORE_FILE,
    git,
    read_project,
    record_project,
    store_digest,
)
from mem_construct.memory.domain.records import (
    KINDS,
    STATUSES,
)
from mem_construct.memory.infrastructure.database import store_summary


class ViewPreferences(TypedDict, total=False):
    memorySort: str
    memoryTab: str
    taskFilter: str
    status: str
    kind: str
    autoDomainCheck: str
    autoDomainApply: str
    autoModuleCheck: str
    autoTidyPlan: str
    autoTidyApply: str
    domain: str
    issue: str


VIEW_OPTIONS = {
    "memorySort": (
        "id",
        "id_desc",
        "last_update",
        "last_verified",
        "deliveries",
        "last_recall",
    ),
    "memoryTab": ("active", "attention", "review", "archived", "all"),
    "taskFilter": ("needs", "all", "dismissed"),
    "status": ("", *STATUSES),
    "kind": ("", *KINDS),
    "autoDomainCheck": ("on", "off"),
    "autoDomainApply": ("on", "off"),
    "autoModuleCheck": ("on", "off"),
    "autoTidyPlan": ("on", "off"),
    "autoTidyApply": ("on", "off"),
    # Files from earlier versions hold this key. The current UI does not write it.
    "issue": ("", "missing", "changed", "suggestions"),
}
# The value of a preference that the file does not hold. The module check sends source code,
# so it has no default: the UI asks one time, and the check waits for the answer.
VIEW_DEFAULTS: ViewPreferences = {"autoDomainCheck": "on"}


def checked_preferences(data: object) -> ViewPreferences:
    if not isinstance(data, dict):
        raise ValueError("Supply the view preferences as an object.")
    for key, value in data.items():
        if key == "domain":
            if not isinstance(value, str) or len(value) > DOMAIN_FIELD_LIMITS["id"]:
                raise ValueError("Supply a valid domain ID or an empty string.")
        elif key not in VIEW_OPTIONS or value not in VIEW_OPTIONS[key]:
            raise ValueError("The view preferences contain an invalid option.")
    return cast(ViewPreferences, data)


def view_preferences(folder: Path, changes: dict | None) -> ViewPreferences:
    """Read or update the operator's view preferences under the project store lock.

    The result adds the defaults. The file keeps only the choices of the user.
    """
    path = folder / "ui-preferences.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    # Keep named searches from older versions on disk only.
    legacy = {}
    if isinstance(data, dict) and "savedFilters" in data:
        legacy["savedFilters"] = data.pop("savedFilters")
    saved = checked_preferences(data)
    if changes is not None:
        saved.update(checked_preferences(changes))
        atomic(path, json.dumps({**legacy, **saved}))
    return {**VIEW_DEFAULTS, **saved}


class WorkCounts(TypedDict):
    """The work that waits for the user in a project. None means not counted."""

    # The memories in Needs attention.
    open_reviews: int | None
    # The open reviews themselves. A page repaints when they change, also when the count stays.
    open_reviews_version: str | None
    # Accepted aliases that are not in the catalog file yet.
    unshared_aliases: int | None
    # Updates to make in the domain catalog.
    maintenance: int | None
    # The active memories whose domains came from the judge, while Undo can restore them.
    automatic_domains: int | None
    # The changes of the tidy-up plan that the user can apply.
    tidy_changes: int | None


class Project(WorkCounts):
    digest: str
    name: str | None
    root: str | None
    available: bool
    problem: str | None
    records: dict[str, int]
    pending_aliases: int
    # No page shows this count. A menu bar app of an earlier version requires the field.
    # Earlier menu bar clients require this field.
    pending_verdicts: int
    linked_sessions: bool
    changed: float
    # Why the UI server could not count the work.
    open_reviews_error: str | None
    # Why the background catalog check of the project stopped early.
    catalog_check_error: str | None
    # Why the background module check of the project stopped early.
    module_check_error: str | None
    # Why the latest tidy-up plan in the background stopped early.
    tidy_plan_error: str | None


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
        linked_sessions=False,
        changed=0.0,
        open_reviews=None,
        open_reviews_version=None,
        open_reviews_error=None,
        unshared_aliases=None,
        maintenance=None,
        automatic_domains=None,
        tidy_changes=None,
        catalog_check_error=None,
        module_check_error=None,
        tidy_plan_error=None,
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
        project["pending_aliases"] = summary["pending_aliases"]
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


class ProjectDisplay(TypedDict):
    label: str
    group: str
    pinned: bool
    hidden: bool


def valid_display(key: str, item: object) -> bool:
    return (
        bool(STORE_DIGEST.fullmatch(key))
        and isinstance(item, dict)
        and set(item) == {"label", "group", "pinned", "hidden"}
        and all(
            isinstance(item[k], str) and len(item[k]) <= 80 for k in ("label", "group")
        )
        and all(isinstance(item[k], bool) for k in ("pinned", "hidden"))
    )


class Workspace(TypedDict, total=False):
    display: dict[str, ProjectDisplay]
    recent: list[str]
    sort: str
    query: str
    last: str
    startup: str
    theme: str
    navWidth: int
    detailWidth: int


def checked_workspace(data: object) -> Workspace:
    if not isinstance(data, dict):
        raise ValueError("Supply the workspace preferences as an object.")
    widths = {"navWidth": (190, 340), "detailWidth": (320, 800)}
    for key, value in data.items():
        if (
            key == "display"
            and isinstance(value, dict)
            and all(valid_display(k, v) for k, v in value.items())
        ):
            continue
        if (
            key == "recent"
            and isinstance(value, list)
            and len(value) <= 20
            and all(isinstance(k, str) and STORE_DIGEST.fullmatch(k) for k in value)
        ):
            continue
        if key == "sort" and value in ("opened", "recent", "name", "active", "pending"):
            continue
        if key == "query" and isinstance(value, str) and len(value) <= 200:
            continue
        if key == "startup" and value in ("projects", "resume", "inbox"):
            continue
        if key == "theme" and value in ("auto", "dark", "light"):
            continue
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
        patch = checked_workspace(changes)
        if "display" in patch:
            patch["display"] = {**saved.get("display", {}), **patch["display"]}
        if "last" in patch:
            last = patch["last"]
            recent = saved.get("recent", [])
            patch["recent"] = [last, *(k for k in recent if k != last)][:20]
        saved.update(patch)
        atomic(path, json.dumps(saved))
    return saved


def reconnect_project(state: Path, digest: str, path: object) -> Project:
    """Restore a missing project record only for its original Git common folder."""
    if (
        not STORE_DIGEST.fullmatch(digest)
        or not isinstance(path, str)
        or not Path(path).is_absolute()
    ):
        raise ValueError("Supply the original repository's absolute path.")
    folder = state / digest
    if (
        folder.is_symlink()
        or (folder / STORE_FILE).is_symlink()
        or not (folder / STORE_FILE).is_file()
        or describe_project(folder)["available"]
    ):
        raise ValueError("Select a disconnected store with an existing database.")
    try:
        record_project(path, folder)
    except subprocess.CalledProcessError as exc:
        raise ValueError("Select a Git worktree in the original repository.") from exc
    return describe_project(folder)


class EvidenceChanges(TypedDict):
    changed: dict[str, list[str]]
    unknown: list[int]


def evidence_changes(root: Path, records: list[dict]) -> EvidenceChanges:
    """Compare tracked paths in evidence with the worktree at the submission revision."""
    changed: dict[str, list[str]] = {}
    unknown: list[int] = []
    by_revision: dict[str, list[dict]] = {}
    for record in records:
        if record["status"] == "active":
            by_revision.setdefault(record["revision"], []).append(record)
    for revision, group in by_revision.items():
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
            unknown.extend(item["id"] for item in group)
            continue
        try:
            names = git(
                root,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-only",
                "-z",
                revision,
                "--",
            )
            files = names.removesuffix("\0").split("\0") if names else []
        except (subprocess.CalledProcessError, UnicodeError):
            unknown.extend(item["id"] for item in group)
            continue
        for item in group:
            evidence = item["evidence"]
            paths = [
                name
                for name in files
                if name in evidence
                and re.search(
                    r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-])", evidence
                )
            ]
            if paths:
                changed[str(item["id"])] = paths
    return EvidenceChanges(changed=changed, unknown=unknown)
