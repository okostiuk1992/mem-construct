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
SAFE_SUFFIXES = (
    "py js jsx ts tsx mjs swift go java kt rs rb cs c cpp h php sql sh "
    "toml yaml yml json ini md rst vue scala tf"
).split()
PRIVATE_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.|node_modules/|vendor/|dist/|build/)|secret|credential|password|private.key|\.min\."
)


def _read(root: Path, limit: int, *args: str) -> str:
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


def repository_evidence(
    root: Path, head: str, start: str | None, claim: str, context: str
) -> str:
    """Prefer exact identifiers and distribute excerpts across file types."""
    if head == "unborn":
        raise ValueError("The project has no commit to inspect.")
    words = re.findall(r"[A-Za-z][A-Za-z0-9_]{3,79}", context + " " + claim)
    identifiers = [
        w for w in words if "_" in w or w.isupper() or any(c.isupper() for c in w[1:])
    ]
    terms = sorted(dict.fromkeys(identifiers or words), key=len, reverse=True)
    if not terms:
        raise ValueError(
            "Add a source identifier to the context for the repository search."
        )
    search = ["grep", "--no-textconv", "--no-recurse-submodules", "-I", "-i", "-F"]
    patterns = [arg for word in terms[:MAX_TERMS] for arg in ("-e", word)]
    matches = _read(
        root,
        MATCH_LIST_BYTES,
        *search,
        "-l",
        "-z",
        *patterns,
        head,
        "--",
        *("*." + ext for ext in SAFE_SUFFIXES),
    )
    groups: dict[str, list[str]] = {}
    for item in matches.split("\0")[:-1]:
        path = item.removeprefix(head + ":")
        if path.isprintable() and not PRIVATE_PATH.search(path):
            groups.setdefault(_category(path), []).append(path)
    sections = [f"Committed excerpts at {head}. The search is partial. No checks ran."]
    paths: list[str] = []
    for index in range(MAX_FILES):
        for group in groups.values():
            if index < len(group) and len(paths) < MAX_FILES:
                path = group[index]
                paths.append(":(literal)" + path)
                lines = _read(
                    root,
                    EXCERPT_BYTES,
                    *search,
                    "-n",
                    "-C3",
                    "-h",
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
        _read(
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
            + _read(
                root, HISTORY_BYTES, "diff", *options, "-U2", start, head, "--", *paths
            )
        )
    return "\n\n".join(sections)
