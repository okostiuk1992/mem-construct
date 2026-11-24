"""Write project notes from the git history: one line per area, newest work first.

Phase 7 found that these notes help Codex more than recalled records on a repository
without a reviewed domain catalog. The notes read only the first-parent history before
HEAD, so they never show work that the checkout does not contain. They prefer the latest
changes to files that the task names, and then fill with the latest changes.
"""

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

HISTORY = 200
LIMIT = 4
NOTES_BYTES = 2048
MERGE = re.compile(r"Merge pull request #(\d+) from ")
SQUASH = re.compile(r"\s*\(#(\d+)\)\s*$")
# A file name has a letter in its extension, so a version such as 3.5 is not a file.
FILE_NAME = re.compile(r"[\w./-]*[\w-]\.[A-Za-z][A-Za-z0-9]{0,7}\b")


@dataclass
class Change:
    title: str
    ref: str
    files: list[str] = field(default_factory=list)


def history(root: Path | str, count: int = HISTORY) -> list[Change]:
    """Return the latest first-parent changes before HEAD, newest first."""
    try:
        # Call git directly: str.strip() would remove the separators, which Python
        # treats as whitespace.
        out = subprocess.check_output(
            [
                "git",
                "-C",
                str(root),
                "log",
                "--first-parent",
                "-m",
                "--name-only",
                f"-n{count}",
                "--format=%x1e%H%x1f%s%x1f%b%x1f",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    changes = []
    for block in out.split("\x1e")[1:]:
        commit, subject, body, listed = block.split("\x1f", 3)
        merge = MERGE.match(subject)
        squash = SQUASH.search(subject)
        if merge:
            title = next(
                (line.strip() for line in body.splitlines() if line.strip()), subject
            )
            ref = f"PR {merge[1]}"
        elif squash:
            title, ref = SQUASH.sub("", subject), f"PR {squash[1]}"
        else:
            title, ref = subject, f"commit {commit[:7]}"
        files = list(dict.fromkeys(f for f in listed.splitlines() if f.strip()))
        changes.append(Change(" ".join(title.split()), ref, files))
    return changes


def named_files(task: str) -> set[str]:
    """Return the file names and paths that a task mentions."""
    return {m.strip("./") for m in FILE_NAME.findall(task)}


def touches(change: Change, names: set[str]) -> bool:
    return any(
        f == n or f.endswith("/" + n) or f.rsplit("/", 1)[-1] == n
        for f in change.files
        for n in names
    )


def select(changes: list[Change], task: str, limit: int = LIMIT) -> list[Change]:
    """Prefer the latest changes to named files. Fill with the latest changes."""
    names = named_files(task)
    chosen = [i for i, c in enumerate(changes) if names and touches(c, names)][:limit]
    for i in range(len(changes)):
        if len(chosen) == limit:
            break
        if i not in chosen:
            chosen.append(i)
    return [changes[i] for i in sorted(chosen)]


def lines(changes: list[Change]) -> list[str]:
    """Group the changes by top-level folder. Keep the newest change first in each area."""
    by_area: dict[str, list[str]] = {}
    for change in changes:
        areas = sorted({f.split("/")[0] for f in change.files}) or ["project"]
        for area in areas:
            by_area.setdefault(area, []).append(f"{change.title} ({change.ref})")
    return [f"{area}: " + "; ".join(items) for area, items in sorted(by_area.items())]


def render(notes: list[str], cap: int = NOTES_BYTES) -> str:
    """Keep whole lines within cap UTF-8 bytes, newline separators included."""
    kept: list[str] = []
    used = 0
    for note in notes:
        line = "- " + " ".join(note.split())
        size = len(line.encode()) + bool(kept)
        if size <= cap - used:
            kept.append(line)
            used += size
    return "\n".join(kept)


def project_notes(
    root: Path | str, task: str = "", limit: int = LIMIT, cap: int = NOTES_BYTES
) -> str:
    return render(lines(select(history(root), task, limit)), cap)
