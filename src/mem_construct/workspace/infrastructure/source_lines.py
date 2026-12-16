"""Find source lines in the worktrees and the commits of a repository."""

import re
import subprocess
from collections.abc import Iterable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Literal, NamedTuple

from mem_construct.workspace.infrastructure.project import git, git_paths

# "absent" is a line that HEAD does not have and that no commit removed. The line can be
# in another branch or in uncommitted work. "unknown" is a comparison that Git refused.
LineState = Literal["current", "removed", "absent", "unknown"]


class SavedLine(NamedTuple):
    path: str
    line: str
    # HEAD when the line was saved. Only later commits can have removed the line.
    revision: str


def worktree_has_line(root: Path, path: str, line: str) -> bool:
    """Whether a file that Git can commit has the line in a worktree of the repository.

    An agent can work in a linked worktree while its MCP server runs in the main one.
    """
    worktrees = [
        Path(entry.removeprefix("worktree "))
        for entry in git(root, "worktree", "list", "--porcelain").splitlines()
        if entry.startswith("worktree ")
    ]
    return any(_worktree_has_line(folder, path, line) for folder in (root, *worktrees))


def _worktree_has_line(root: Path, path: str, line: str) -> bool:
    file = root / path
    if not file.is_file() or file.is_symlink():
        return False
    try:
        # Git lists no ignored file, no file of its own folder, and no path through a link.
        # It also compares the case of the path.
        listed = git_paths(
            root,
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            _literal(path),
        )
    except subprocess.CalledProcessError:
        return False
    return path in listed and line in _lines(file.read_bytes())


def source_line_states(
    root: Path, head: str, saved: Sequence[SavedLine]
) -> list[tuple[LineState, str | None]]:
    """Compare each line with HEAD. Return its state, and the commit that removed it."""
    if head == "unborn":
        return [("absent", None)] * len(saved)
    contents = _committed_lines(root, head, {item.path for item in saved})
    states: list[tuple[LineState, str | None]] = []
    for item in saved:
        if contents is None:
            states.append(("unknown", None))
        elif item.line in contents.get(item.path, frozenset()):
            states.append(("current", None))
        else:
            states.append(_missing_line_state(root, head, item))
    return states


def _missing_line_state(
    root: Path, head: str, item: SavedLine
) -> tuple[LineState, str | None]:
    try:
        commit = _removal_commit(str(root), head, *item)
    except subprocess.CalledProcessError:
        return "unknown", None
    return ("removed", commit) if commit else ("absent", None)


def _committed_lines(
    root: Path, head: str, paths: Iterable[str]
) -> dict[str, frozenset[str]] | None:
    """Read the files of a commit in one Git process. Return None when Git fails."""
    ordered = sorted(paths)
    if not ordered:
        return {}
    run = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch"],
        input="".join(f"{head}:{path}\n" for path in ordered).encode(),
        capture_output=True,
    )
    if run.returncode != 0:
        return None
    contents = {}
    rest = run.stdout
    for path in ordered:
        header, _, rest = rest.partition(b"\n")
        fields = header.rsplit(b" ", 2)
        if not fields[-1].isdigit():
            # Git has no such file. The path is missing, or it names a submodule.
            continue
        size = int(fields[-1])
        if fields[-2] == b"blob":
            contents[path] = _lines(rest[:size])
        rest = rest[size + 1 :]
    return contents


def _lines(content: bytes) -> frozenset[str]:
    """Return the lines without their indentation, as the store keeps them."""
    text = content.decode("utf-8", errors="replace")
    return frozenset(line.strip() for line in text.split("\n"))


# The answer never changes for one HEAD, so a page that reloads searches each line once.
# A failure raises, and the cache keeps no exception. A later fetch can repair the search.
@lru_cache(maxsize=4096)
def _removal_commit(
    root: str, head: str, path: str, line: str, revision: str
) -> str | None:
    """Return the last commit that removed a line that HEAD does not have, or None."""
    commits = head
    if _has_commit(root, revision):
        commits = f"{revision}..{head}"
    pattern = source_line_pattern(line)
    # The pattern also matches a commit that adds or indents the line. Along the first
    # parents, history is one sequence, so its last match is the removal. A line that only
    # another parent of a merge had needs the search through all parents.
    for parents in ("--first-parent", "--full-history"):
        commit = git(
            root,
            # A user setting can change the differences that -m shows.
            "-c",
            "log.diffMerges=separate",
            "log",
            "-1",
            "-m",
            parents,
            "--format=%H",
            "--no-patch",
            "--no-show-signature",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--text",
            f"-G{pattern}",
            commits,
            "--",
            _literal(path),
        )
        if commit:
            # With -m, Git repeats a merge commit for each parent that it differs from.
            return commit.split("\n", 1)[0]
    return None


def _has_commit(root: str, revision: str) -> bool:
    """Whether the clone has the commit. Git prunes the commits of a deleted branch."""
    try:
        git(root, "rev-parse", "--verify", "-q", f"{revision}^{{commit}}")
    except subprocess.CalledProcessError:
        return False
    return True


def source_line_pattern(line: str) -> str:
    """Match the complete source line without surrounding whitespace."""
    escaped = re.sub(r"([\\.\[\](){}*+?^$|])", r"\\\1", line)
    return f"^[[:space:]]*{escaped}[[:space:]]*$"


def _literal(path: str) -> str:
    """Match the path itself, without wildcards."""
    return f":(top,literal){path}"
