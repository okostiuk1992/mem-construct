"""Read the part of a committed Git diff that removed a saved source line."""

import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import TypedDict

from mem_construct.agents.infrastructure.repository_evidence import (
    MATCH_LIST_BYTES,
    PRIVATE_PATH,
    SEARCH,
    read_git_excerpt,
)
from mem_construct.memory.domain.source_lines import (
    SOURCE_LINE_MAX_CHARS,
    SourceLine,
    checked_source_lines,
)
from mem_construct.workspace.infrastructure.source_lines import source_line_pattern

MAX_SUGGESTIONS = 3
MAX_HUNK_LINES = 12
MIN_SIMILARITY = 0.45


class SourceChange(TypedDict):
    path: str
    line: str
    commit: str
    diff: list[str]
    suggestions: list[SourceLine]
    notice: str


def _matching_hunk(patch: str, line: str) -> list[str]:
    """Limit the excerpt to the change that removed this line."""
    for hunk in re.split(r"(?m)^(?:@@ .*? @@.*|diff --git .*)$", patch):
        rows = [row for row in hunk.split("\n") if row.startswith(("+", "-"))]
        if any(row.startswith("-") and row[1:].strip() == line for row in rows):
            return rows
    return []


def _matches(
    root: Path, head: str, line: str, path: str | None = None
) -> list[SourceLine]:
    """Check complete lines at the reviewed commit. Never use the working tree."""
    paths = read_git_excerpt(
        root,
        MATCH_LIST_BYTES,
        *SEARCH,
        "-l",
        "-z",
        "-E",
        "-e",
        source_line_pattern(line),
        head,
        "--",
        *([":(literal)" + path] if path else []),
    )
    matches: list[SourceLine] = []
    for item in paths.split("\0")[:-1]:
        name = item.removeprefix(head + ":")
        if PRIVATE_PATH.search(name):
            continue
        try:
            matches.extend(checked_source_lines([{"path": name, "line": line}]))
        except ValueError:
            # Git can return paths that the source editor cannot store.
            continue
        if len(matches) == MAX_SUGGESTIONS:
            break
    return matches


def source_change(
    root: Path, head: str, path: str, line: str, commit: str
) -> SourceChange:
    change = SourceChange(
        path=path, line=line, commit=commit, diff=[], suggestions=[], notice=""
    )
    if PRIVATE_PATH.search(path):
        change["notice"] = "Repository review excludes this path."
        return change

    patch = read_git_excerpt(
        root,
        MATCH_LIST_BYTES,
        "show",
        "--format=",
        "--diff-merges=separate",
        "--no-show-signature",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "-U0",
        commit,
        "--",
        ":(literal)" + path,
    )
    rows = _matching_hunk(patch, line)
    if not rows:
        change["notice"] = "The available Git diff does not show the removed line."
    elif len(rows) > MAX_HUNK_LINES or any(
        len(row) > SOURCE_LINE_MAX_CHARS + 1 for row in rows
    ):
        change["notice"] = "The change is too large to show. Inspect the commit in Git."
    else:
        change["diff"] = rows

    suggestions: list[SourceLine] = []
    additions = dict.fromkeys(
        row[1:].strip() for row in change["diff"] if row.startswith("+")
    )
    ranked = sorted(
        ((SequenceMatcher(None, line, new).ratio(), new) for new in additions),
        reverse=True,
    )
    for score, new in ranked:
        if score < MIN_SIMILARITY or len(suggestions) == MAX_SUGGESTIONS:
            break
        suggestions.extend(_matches(root, head, new, path))
    if len(suggestions) < MAX_SUGGESTIONS:
        suggestions.extend(_matches(root, head, line))
    change["suggestions"] = suggestions[:MAX_SUGGESTIONS]
    return change
