"""Find the repository of a store, and the store folder of a repository."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import TypedDict

from mem_construct.shared.files import atomic


def default_state_root() -> Path:
    """Return the folder that holds the stores and the worker socket."""
    return Path.home() / ".local/state/mem-construct"


# The project file names the repository of a store, so a list of stores can show it.
# Stores from earlier versions have no project file until their next task or install.
PROJECT_FILE = "project.json"
STORE_FILE = "store.sqlite3"
STORE_DIGEST = re.compile(r"[0-9a-f]{64}")


def git(cwd: str | Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


def git_common_dir(cwd: str | Path) -> Path:
    """Return the Git folder that all worktrees of the repository share."""
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).resolve()


def state_root(state: str | Path | None = None) -> Path:
    """Return the folder that holds one store folder for each repository."""
    return Path(state or os.getenv("MEMORY_STATE") or default_state_root())


def store_digest(common: Path) -> str:
    """Return the store folder name of a Git common folder."""
    return hashlib.sha256(os.fsencode(common)).hexdigest()


def store_folder(cwd: str | Path = ".", state: str | Path | None = None) -> Path:
    """Return the store folder of a repository. Linked worktrees share one folder."""
    return state_root(state) / store_digest(git_common_dir(cwd))


def store_exists(cwd: str | Path = ".", state: str | Path | None = None) -> bool:
    """Whether the repository has a store. The check creates no file."""
    return (store_folder(cwd, state) / STORE_FILE).exists()


class ProjectRecord(TypedDict):
    # The main worktree of the repository. Git lists it first.
    root: str
    # The folder name of the main worktree.
    name: str
    git_common_dir: str


def main_worktree(cwd: str | Path) -> Path:
    """Return the main worktree of the repository. Git lists it first."""
    first = git(cwd, "worktree", "list", "--porcelain").split("\n", 1)[0]
    if not first.startswith("worktree "):
        raise ValueError("Git did not list the main worktree.")
    return Path(first.removeprefix("worktree "))


def read_project(folder: Path) -> ProjectRecord | None:
    """Return the repository that a store folder records, or None if it has no record."""
    path = folder / PROJECT_FILE
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    fields = ("root", "name", "git_common_dir")
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not all(isinstance(data.get(key), str) and data[key] for key in fields)
    ):
        raise ValueError(f"{path} is not a version 1 project file.")
    return ProjectRecord(
        root=data["root"], name=data["name"], git_common_dir=data["git_common_dir"]
    )


def record_project(cwd: str | Path, folder: Path) -> ProjectRecord:
    """Record the repository of the store folder. Write only when the record changed.

    All worktrees write the same record, because it names the main worktree.
    """
    common = git_common_dir(cwd)
    if store_digest(common) != folder.name:
        raise ValueError(f"{folder} is not the store folder of {cwd}.")

    root = main_worktree(cwd)
    record = ProjectRecord(root=str(root), name=root.name, git_common_dir=str(common))
    try:
        current = read_project(folder)
    except ValueError:
        # A new record replaces a file that no version can read.
        current = None

    if current != record:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        text = json.dumps({"version": 1, **record}, indent=2, ensure_ascii=False)
        atomic(folder / PROJECT_FILE, text + "\n")
    return record
