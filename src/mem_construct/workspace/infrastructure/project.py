"""Find the repository of a store, and the store folder of a repository."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from typing import TypedDict

from mem_construct.memory.domain.records import absolute_directory_flag_args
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


def git_paths(cwd: str | Path, *args: str, errors: str = "strict") -> list[str]:
    """Return the paths of a Git command that lists them with -z.

    With errors="replace", a name that is not UTF-8 does not stop the caller.
    """
    rows = subprocess.check_output(
        ["git", "-C", str(cwd), *args, "-z"],
        text=True,
        errors=errors,
        stderr=subprocess.DEVNULL,
    )
    return [row for row in rows.split("\0") if row]


def has_tracked_changes(cwd: str | Path, *, ignore: str | None = None) -> bool:
    """Whether tracked files differ from the commit. ignore is a path from the root."""
    paths = ["--", ":/", f":(top,exclude,literal){ignore}"] if ignore else []
    # An index refresh here could block a Git command of the user.
    return bool(
        git(
            cwd,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "--untracked-files=no",
            *paths,
        )
    )


def is_ancestor(cwd: str | Path, start: str, head: str) -> bool:
    """Whether start is an ancestor of head. A missing commit is not an ancestor."""
    try:
        git(cwd, "merge-base", "--is-ancestor", start, head)
    except subprocess.CalledProcessError:
        return False
    return True


def changed_files(root: str | Path, start: str | None) -> list[str]:
    """Return the files that changed from the start commit of a task to the worktree.

    The list includes the untracked files that Git does not ignore. Without a usable
    start, it holds only the changes of the worktree from HEAD. A start is not usable
    when it is None, "unborn", or not an ancestor of HEAD.
    """
    try:
        head: str | None = git(root, "rev-parse", "--verify", "-q", "HEAD")
    except subprocess.CalledProcessError:
        head = None
    if start in (None, "unborn") or head is None or not is_ancestor(root, start, head):
        start = head

    # An unborn branch has no commit, so its tracked changes are in the index.
    since = [start] if start else ["--cached"]
    tracked = git_paths(root, "diff", "--name-only", "--no-renames", *since)
    untracked = git_paths(root, "ls-files", "--others", "--exclude-standard")
    return sorted({*tracked, *untracked})


def uncommitted_new_files(root: str | Path) -> set[str]:
    """Return the staged new files and the untracked files that Git does not ignore."""
    rows = git_paths(
        root,
        # An index refresh here could block a Git command of the user.
        "--no-optional-locks",
        "status",
        "--porcelain=v2",
        "--no-renames",
        "--untracked-files=all",
        errors="replace",
    )
    files = set()
    for row in rows:
        if row.startswith("? "):
            files.add(row[2:])
        elif row.startswith("1 "):
            # The fields are the entry kind, the state, 6 fields of the file, and the path.
            _, state, *_, path = row.split(" ", 8)
            if "A" in state and "D" not in state:
                files.add(path)
    return files


def own_committed_new_files(
    root: str | Path, start: str | None, since: str | None
) -> set[str]:
    """Return the files that the user of this checkout added in commits after the start.

    since is a UTC time. It leaves out older commits of a branch that a task checks out.
    """
    if start is None:
        return set()
    try:
        head = git(root, "rev-parse", "--verify", "-q", "HEAD")
    except subprocess.CalledProcessError:
        return set()
    if start == "unborn":
        return files_committed_by_user(root, head, since)
    if start == head or is_missing_commit(root, start):
        return set()

    # An amended or rebased commit adds its files again. The start already has them.
    new = git_paths(
        root,
        "diff",
        "--name-only",
        "--no-renames",
        "--diff-filter=A",
        start,
        head,
        errors="replace",
    )
    if not new:
        return set()
    return files_committed_by_user(root, f"{start}..{head}", since).intersection(new)


def files_committed_by_user(
    root: str | Path, commits: str, since: str | None
) -> set[str]:
    """Return the files that commits of the user of this checkout added.

    A pull or a merge brings commits of other people. Their files do not count.
    """
    email = committer_email(root)
    if email is None:
        return set()
    return set(
        git_paths(
            root,
            "log",
            # The raw email identifies the user, not the one that .mailmap shows.
            "--no-mailmap",
            "--no-merges",
            "--no-renames",
            "--diff-filter=A",
            "--name-only",
            "--format=",
            "--fixed-strings",
            f"--committer=<{email}>",
            *([f"--since={since} +0000"] if since else []),
            commits,
            errors="replace",
        )
    )


def committer_email(root: str | Path) -> str | None:
    """Return the email that Git writes in the commits of this checkout."""
    try:
        identity = git(root, "var", "GIT_COMMITTER_IDENT")
    except subprocess.CalledProcessError:
        return None
    return identity[identity.index("<") + 1 : identity.index(">")]


@dataclass(frozen=True)
class WorktreeContent:
    head: str
    committed_tree: str | None
    tree: str
    # The tree without the excluded path, or the tree when no path is excluded.
    tree_without_excluded: str


@contextmanager
def scratch_git(
    root: Path, index: Path | None
) -> Iterator[tuple[list[str], dict[str, str]]]:
    """Give a Git command and environment for a copied index and temporary objects.

    The real index and object store do not change. Git reads their objects.
    """
    objects = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="memc-review-") as temporary:
        scratch = Path(temporary)
        temporary_index = scratch / "index"
        if index is not None and index.exists():
            copyfile(index, temporary_index)
        temporary_objects = scratch / "objects"
        temporary_objects.mkdir()
        (temporary_objects / "info").mkdir()
        (temporary_objects / "info" / "alternates").write_text(objects + "\n")
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(temporary_index),
            "GIT_OBJECT_DIRECTORY": str(temporary_objects),
        }
        yield ["git", "-C", str(root), "-c", "core.splitIndex=false"], env


def write_tree_without(command: list[str], env: dict[str, str], excluded: str) -> str:
    """Remove a path from the scratch index and write its tree."""
    subprocess.run(
        command
        + [
            "rm",
            "-q",
            "--cached",
            "-r",
            "--ignore-unmatch",
            "--",
            f":(literal){excluded}",
        ],
        env=env,
        check=True,
    )
    return subprocess.check_output(command + ["write-tree"], env=env, text=True).strip()


def tree_without(root: Path, tree: str, excluded: str | None) -> str:
    """Return a tree without the excluded path. Git keeps the real stores unchanged."""
    if excluded is None:
        return tree
    with scratch_git(root, None) as (command, env):
        subprocess.run(command + ["read-tree", tree], env=env, check=True)
        return write_tree_without(command, env, excluded)


# Git refuses to add a nested repository that has no commit. The tree has no entry for it.
EMPTY_REPOSITORY_ERROR = re.compile(r"error: ('.+') does not have a commit checked out")


def only_empty_repositories(errors: list[str]) -> bool:
    """Tell whether each error is about a nested repository without a commit."""
    matches = [EMPTY_REPOSITORY_ERROR.fullmatch(error) for error in errors]
    # Git 2.54 also prints a general error for the same path.
    repeated = {f"error: unable to index file {match[1]}" for match in matches if match}
    return all(match or error in repeated for match, error in zip(matches, errors))


def add_worktree(command: list[str], env: dict[str, str]) -> None:
    """Add the worktree to the scratch index. Skip a nested repository without a commit."""
    added = subprocess.run(
        command + ["add", "-A", "--ignore-errors", "--"],
        env=env,
        capture_output=True,
        text=True,
    )
    errors = [line for line in added.stderr.splitlines() if line.strip()]
    # With --ignore-errors, exit code 1 means that Git skipped a path. Skip only this one.
    skipped = added.returncode == 1 and only_empty_repositories(errors)
    if added.returncode != 0 and not skipped:
        raise subprocess.CalledProcessError(
            added.returncode, added.args, added.stdout, added.stderr
        )


def worktree_content(root: Path, excluded: str | None = None) -> WorktreeContent:
    """Read the effective Git tree without changing the index or object store."""
    try:
        head = git(root, "rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError:
        head = "unborn"
    committed_tree = (
        git(root, "rev-parse", f"{head}^{{tree}}") if head != "unborn" else None
    )
    if committed_tree and not git(
        root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"
    ):
        without = tree_without(root, committed_tree, excluded)
        return WorktreeContent(head, committed_tree, committed_tree, without)

    index = Path(
        git(root, "rev-parse", "--path-format=absolute", "--git-path", "index")
    )
    with scratch_git(root, index) as (command, env):
        if not index.exists() and committed_tree:
            subprocess.run(command + ["read-tree", head], env=env, check=True)
        add_worktree(command, env)
        tree = subprocess.check_output(
            command + ["write-tree"], env=env, text=True
        ).strip()
        without = write_tree_without(command, env, excluded) if excluded else tree
    return WorktreeContent(head, committed_tree, tree, without)


def code_snapshot(root: Path, excluded: str | None = None) -> str:
    """Hash the commit, index, worktree changes, and nonignored untracked content.

    The hash ignores the worktree changes of the excluded path. Store only the digest.
    Do not store file contents in assessment metadata.
    """
    pathspec = ["--", ".", f":(exclude,literal){excluded}"] if excluded else []
    digest = hashlib.sha256()
    try:
        head = git(root, "rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError:
        head = "unborn"
    digest.update(head.encode())
    for args in (
        ("diff", "--binary", "--no-ext-diff", "--no-textconv"),
        ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv"),
        ("status", "--porcelain=v1", "-z", "--untracked-files=all"),
    ):
        digest.update(
            subprocess.check_output(["git", "-C", str(root), *args, *pathspec])
        )
    for name in sorted(git_paths(root, "ls-files", "--others", "--exclude-standard")):
        if name == excluded:
            continue
        path = root / name
        digest.update(os.fsencode(name) + b"\0")
        if path.is_symlink():
            digest.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def git_common_dir(cwd: str | Path) -> Path:
    """Return the Git folder that all worktrees of the repository share."""
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).resolve()


def worktree_in_repository(cwd: str | Path, project: str | Path) -> Path | None:
    """Return the worktree of cwd, or None outside the worktrees of the project repository."""
    try:
        if git_common_dir(cwd) != git_common_dir(project):
            return None
        return Path(git(cwd, "rev-parse", "--show-toplevel"))
    except subprocess.CalledProcessError:
        # The folder does not exist, or it is not in a worktree.
        return None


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


AGENT_WORKTREE_MARKERS = ("/.codex/worktrees/", "/.claude/worktrees/")
VERSION_MANAGER_MARKERS = ("/.nvm/", "/.pyenv/", "/.asdf/", "/.rbenv/", "/.volta/")


def worktree_roots(root: str | Path) -> list[Path]:
    """Return resolved paths of all Git worktrees for this repository."""
    fallback = [Path(root).resolve()]
    try:
        output = git(root, "worktree", "list", "--porcelain")
    except (subprocess.CalledProcessError, OSError):
        return fallback
    roots = [
        Path(line.removeprefix("worktree ")).resolve()
        for line in output.splitlines()
        if line.startswith("worktree ")
    ]
    return roots or fallback


def non_portable_check_argument(command: list[str], root: str | Path) -> str | None:
    """Return the first non-portable directory flag or repository-bound absolute path."""
    flag_paths = absolute_directory_flag_args(command)
    if flag_paths:
        return flag_paths[0]
    roots: list[Path] | None = None
    for arg in command:
        if arg.startswith("-C/"):
            value = arg[2:]
        elif "=" in arg:
            value = arg.partition("=")[2]
        else:
            value = arg
        if not value.startswith("/"):
            continue
        if any(marker in value for marker in AGENT_WORKTREE_MARKERS):
            return arg
        if roots is None:
            roots = worktree_roots(root)
        candidate = Path(value).resolve()
        if any(candidate == wt or wt in candidate.parents for wt in roots):
            return arg
    return None


def host_specific_executable(command: list[str]) -> str | None:
    """Return the executable path when it points inside a host version-manager folder."""
    if not command:
        return None
    program = command[0]
    if program.startswith("/") and any(
        marker in program for marker in VERSION_MANAGER_MARKERS
    ):
        return program
    return None


def commits_since(root: str | Path, start: str, head: str) -> int | None:
    """Count the commits of head that start does not have, or return None without start.

    The start can be on another branch, for example the branch of a linked worktree.
    """
    try:
        return int(git(root, "rev-list", "--count", f"{start}..{head}"))
    except subprocess.CalledProcessError:
        if is_missing_commit(root, start):
            return None
        raise


def is_missing_commit(root: str | Path, commit: str) -> bool:
    try:
        git(root, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}")
    except subprocess.CalledProcessError as exc:
        # Git exits with 1 only for a missing commit. Another code is another failure.
        return exc.returncode == 1
    return False


def committed_changed_files(root: str | Path, start: str, head: str) -> set[str] | None:
    """Return files changed between start and head, or None if unreachable."""
    if start in ("", "unborn") or head in ("", "unborn"):
        return None
    if start == head:
        return set()
    if not is_ancestor(root, start, head):
        return None
    return set(
        git_paths(root, "diff", "--name-only", "--no-renames", f"{start}..{head}")
    )
