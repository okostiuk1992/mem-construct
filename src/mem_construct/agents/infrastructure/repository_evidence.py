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
SEARCH = ("grep", "--no-textconv", "--no-recurse-submodules", "-I")
DEFINITION = "(class|interface|type|struct|enum|trait|def|function|func|fn|const) +"
SAFE_SUFFIXES = (
    "py js jsx ts tsx mjs swift go java kt rs rb cs c cpp h php sql sh "
    "toml yaml yml json ini md rst vue scala tf"
).split()
PRIVATE_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.|node_modules/|vendor/|dist/|build/)|secret|credential|password|private.key|\.min\."
)


def read_git_excerpt(root: Path, limit: int, *args: str) -> str:
    """Stop reading after the budget. Disable external diff and text conversion."""
    command = ["git", "-C", str(root), "--no-pager", *args]
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        env={**os.environ, "GIT_ALLOW_PROTOCOL": ""},
        stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdout is not None
        data = proc.stdout.read(limit + 1)
        if len(data) > limit:
            proc.kill()
            return data[:limit].decode(errors="replace") + "\n[excerpt truncated]"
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
    globs = ["*." + ext for ext in SAFE_SUFFIXES]
    definition = DEFINITION + "(" + "|".join(terms) + ")"
    searches = [["-i", "-F", "-e", term] for term in terms]
    scores: dict[str, float] = {}
    for search in [*searches, ["-w", "-E", "-e", definition]]:
        found = read_git_excerpt(
            root, MATCH_LIST_BYTES, *SEARCH, "-l", "-z", *search, head, "--", *globs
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
