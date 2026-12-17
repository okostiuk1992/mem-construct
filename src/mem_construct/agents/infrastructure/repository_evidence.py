"""Select read-only excerpts from a fixed revision of the open project."""

import os
import re
import subprocess
from pathlib import Path

from mem_construct.workspace.infrastructure.project import is_ancestor

MATCH_LIST_BYTES = 256_000
MAX_FILES = 8
MAX_TERMS = 8
EXCERPT_BYTES = 2100
HISTORY_BYTES = 4000
SEARCH_MATCHES_MAX = 60
SEARCH_TEXT_MAX_CHARS = 200
LINE_MAX_CHARS = 300
FILE_BYTES = 1_000_000
FILE_LINES_MAX = 200
REGULAR_FILE_MODES = ("100644", "100755")
TREE_ENTRY_BYTES = 10_000
TRUNCATED = "\n[excerpt truncated]"
# The options override user settings that change the output format.
SEARCH = (
    "grep",
    "--no-color",
    "--no-column",
    "--no-textconv",
    "--no-recurse-submodules",
    "-I",
)
DEFINITION = "(class|interface|type|struct|enum|trait|def|function|func|fn|const) +"
SAFE_SUFFIXES = (
    "py js jsx ts tsx mjs swift go java kt rs rb cs c cpp h php sql sh "
    "toml yaml yml json ini md rst vue scala tf cjs cts mts html css"
).split()
READABLE_GLOBS = ["*." + suffix for suffix in SAFE_SUFFIXES]
PRIVATE_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.|node_modules/|vendor/|dist/|build/)|secret|credential|password|private.key|\.min\."
)


def read_git_excerpt(root: Path, limit: int, *args: str) -> str:
    """Stop reading after the budget. Disable external diff and text conversion."""
    command = ["git", "-C", str(root), "--no-pager", *args]
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        # A replacement reference could change the content of a fixed commit.
        env={**os.environ, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1"},
        stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdout is not None
        data = proc.stdout.read(limit + 1)
        if len(data) > limit:
            proc.kill()
            return data[:limit].decode(errors="replace") + TRUNCATED
        if proc.wait() and not (args[0] == "grep" and proc.returncode == 1):
            raise ValueError("Git could not read the selected repository evidence.")
        return data.decode(errors="replace")


def _category(path: str) -> str:
    if "test" in path.lower() or "spec." in path:
        return "tests"
    if path.endswith((".md", ".rst")):
        return "documentation"
    if path.endswith((".toml", ".yaml", ".yml", ".json", ".ini", ".tf")):
        return "configuration"
    return "source"


def _search_terms(text: str) -> list[str]:
    """Prefer exact identifiers to plain words."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9_]{3,79}", text)
    identifiers = [
        w for w in words if "_" in w or w.isupper() or any(c.isupper() for c in w[1:])
    ]
    terms = sorted(dict.fromkeys(identifiers or words), key=len, reverse=True)
    return terms[:MAX_TERMS]


def _ranked_paths(root: Path, head: str, terms: list[str]) -> list[str]:
    """Put definitions and files with rare terms first. Omit private paths."""
    definition = DEFINITION + "(" + "|".join(terms) + ")"
    searches = [["-i", "-F", "-e", term] for term in terms]
    scores: dict[str, float] = {}
    for search in [*searches, ["-w", "-E", "-e", definition]]:
        found = read_git_excerpt(
            root,
            MATCH_LIST_BYTES,
            *SEARCH,
            "-l",
            "-z",
            *search,
            head,
            "--",
            *READABLE_GLOBS,
        ).split("\0")[:-1]
        # A definition outweighs a use, even in the only file that has the term.
        weight = 1 / len(found) if search in searches and found else 2
        for item in found:
            path = item.removeprefix(head + ":")
            if path.isprintable() and not PRIVATE_PATH.search(path):
                scores[path] = scores.get(path, 0) + weight
    return sorted(scores, key=lambda path: (-scores[path], path))


def repository_evidence(
    root: Path,
    head: str,
    start: str | None,
    claim: str,
    context: str,
    *,
    source_terms: str | None = None,
) -> str:
    """Rank files by their matches and distribute excerpts across file types."""
    if head == "unborn":
        raise ValueError("The project has no commit to inspect.")
    terms = _search_terms(context + " " + claim + " " + (source_terms or ""))
    if not terms and source_terms is not None:
        return "No search terms matched the repository search criteria. Use the supplied source changes."
    if not terms:
        raise ValueError(
            "Add a source identifier to the context for the repository search."
        )
    patterns = [arg for word in terms for arg in ("-e", word)]
    groups: dict[str, list[str]] = {}
    for path in _ranked_paths(root, head, terms):
        groups.setdefault(_category(path), []).append(path)
    sections = [f"Committed excerpts at {head}. The search is partial. No checks ran."]
    paths: list[str] = []
    for index in range(MAX_FILES):
        for group in groups.values():
            if index < len(group) and len(paths) < MAX_FILES:
                path = group[index]
                paths.append(":(literal)" + path)
                lines = read_git_excerpt(
                    root,
                    EXCERPT_BYTES,
                    *SEARCH,
                    *("-i", "-F", "-n", "-C3", "-h"),
                    *patterns,
                    head,
                    "--",
                    paths[-1],
                )
                sections.append(path + "\n" + lines)
    if not paths:
        return sections[0] + "\nNo matching excerpts were found."
    options = ["--no-ext-diff", "--no-textconv", "--no-renames"]
    sections.append(
        read_git_excerpt(
            root,
            HISTORY_BYTES,
            "log",
            *options,
            "-5",
            "--format=%h %s",
            "--stat",
            head,
            "--",
            *paths,
        )
    )
    if (
        start
        and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", start)
        and is_ancestor(root, start, head)
    ):
        sections.append(
            f"Changes since task start {start} (possibly unrelated):\n"
            + read_git_excerpt(
                root, HISTORY_BYTES, "diff", *options, "-U2", start, head, "--", *paths
            )
        )
    return "\n\n".join(sections)


def readable(path: str) -> bool:
    """Whether the judge can read the path. Key files and data dumps have no allowed suffix."""
    return (
        path.isprintable()
        and Path(path).suffix.removeprefix(".") in SAFE_SUFFIXES
        and not PRIVATE_PATH.search(path)
    )


def clipped(line: str) -> str:
    return line if len(line) <= LINE_MAX_CHARS else line[:LINE_MAX_CHARS] + " [cut]"


def search_commit(root: Path, commit: str, text: str) -> str:
    """Return the matching lines of readable files as path:line: text."""
    if not text.strip() or "\n" in text or len(text) > SEARCH_TEXT_MAX_CHARS:
        raise ValueError(
            f"Search for one line of up to {SEARCH_TEXT_MAX_CHARS} characters."
        )
    options = ("-i", "-F", "-n", "-z", "-e", text)
    found = read_git_excerpt(
        root, MATCH_LIST_BYTES, *SEARCH, *options, commit, "--", *READABLE_GLOBS
    )
    matches = []
    # Git ends a line only with a line feed, so other separators stay in the line.
    for row in found.removesuffix(TRUNCATED).split("\n"):
        name, _, rest = row.partition("\0")
        line, _, content = rest.partition("\0")
        path = name.removeprefix(commit + ":")
        # An unexpected format leaves the prefix in the name, and the row is refused.
        if path != name and content and readable(path):
            matches.append(f"{path}:{line}: {clipped(content.strip())}")
    if len(matches) > SEARCH_MATCHES_MAX or found.endswith(TRUNCATED):
        matches = matches[:SEARCH_MATCHES_MAX]
        matches.append("[The search was cut off. Search for a longer text.]")
    return "\n".join(matches) or "No readable file of the commit contains this text."


def read_commit_file(root: Path, commit: str, path: str, first_line: int) -> str:
    """Return numbered lines of a regular text file of the commit."""
    refused = ValueError("The commit has no readable file at this path.")
    if not readable(path) or first_line < 1:
        raise refused
    entry = read_git_excerpt(
        root, TREE_ENTRY_BYTES, "ls-tree", "-z", commit, "--", ":(top,literal)" + path
    )
    # A directory lists itself with another mode. A symbolic link can name a file outside the commit.
    info, _, name = entry.rstrip("\0").partition("\t")
    if name != path or info.split()[0] not in REGULAR_FILE_MODES:
        raise refused
    content = read_git_excerpt(root, FILE_BYTES, "cat-file", "blob", info.split()[2])
    if "\0" in content:
        raise refused
    cut = content.endswith(TRUNCATED)
    lines = content.removesuffix(TRUNCATED).removesuffix("\n").split("\n")
    last = min(first_line + FILE_LINES_MAX - 1, len(lines))
    total = f"{len(lines)} readable lines. The file is longer" if cut else len(lines)
    shown = [
        f"{number}: {clipped(lines[number - 1])}"
        for number in range(first_line, last + 1)
    ]
    return "\n".join([f"{path}, lines {first_line} to {last} of {total}", *shown])
