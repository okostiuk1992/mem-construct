"""Read the domain catalog file, and compare the catalog with the source files that Git tracks.

A source file is a tracked code file that can hold project rules. No check names a
programming language.
"""

import fcntl
import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

from mem_construct.classification.domain.catalog import (
    OVERLAP_FIELDS,
    JUDGED_FIELDS,
    checked_catalog,
    domain_name,
    module_names,
    usable_domain_id,
)
from mem_construct.workspace.infrastructure.settings import catalog_setting

# The file lists whose modules stay in memory: those of the projects in use.
PROJECT_MODULES_CACHED = 8
# The Git indexes whose list of code files stays in memory. The UI reads the projects in turn.
INDEXES_CACHED = 32

HISTORY_MAX_COMMITS = 200
HISTORY_TIMEOUT_SECONDS = 2


def catalog(root: Path) -> dict[str, dict[str, Any]]:
    """Read the catalog that MEMORY_CATALOG names, relative to the root, or the default file."""
    return read_catalog(root / catalog_setting())


def catalog_version(nodes: dict[str, dict[str, Any]]) -> str:
    """Return a short fingerprint of the domains. Any catalog edit changes it."""
    text = json.dumps(nodes, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def judged_catalog_version(nodes: dict[str, dict[str, Any]]) -> str:
    """Return a fingerprint of the fields that the judge reads. An alias edit keeps it."""
    return catalog_version(
        {
            key: {field: node[field] for field in JUDGED_FIELDS if node.get(field)}
            for key, node in nodes.items()
        }
    )


def committed_catalogs(root: Path) -> list[dict[str, dict[str, Any]]]:
    """Return the recent catalogs that Git keeps on any branch.

    The list is empty when Git does not track the catalog.
    """

    def run(args: list[str], text: str = "") -> bytes:
        # The input is never None. Git would then read the standard input of this process,
        # which holds the messages of an MCP client.
        return subprocess.run(
            ["git", "-C", str(root), *args],
            input=text.encode(),
            capture_output=True,
            timeout=HISTORY_TIMEOUT_SECONDS,
            check=True,
        ).stdout

    # -m also lists the catalog of a merge that combines two edits.
    log = ["log", "--all", "-m", f"--max-count={HISTORY_MAX_COMMITS}", "--format="]
    try:
        try:
            rows = run([*log, "--raw", "--no-abbrev", "--", catalog_setting()]).decode()
        except subprocess.CalledProcessError:
            return []  # The catalog is outside the repository.
        # A raw row holds the modes, the blob IDs before and after, and the status.
        blobs = {row.split()[3] for row in rows.splitlines() if row.startswith(":")}
        if not blobs:
            return []
        return batch_catalogs(
            run(["cat-file", "--batch"], "".join(f"{blob}\n" for blob in blobs))
        )
    except subprocess.SubprocessError as exc:
        print(
            f"Git could not read the earlier catalogs ({type(exc).__name__}). Earlier "
            "alias edits can still flag memories for a domain check.",
            file=sys.stderr,
        )
        return []


def batch_catalogs(output: bytes) -> list[dict[str, dict[str, Any]]]:
    """Read the valid catalogs in the output of git cat-file --batch."""
    catalogs = []
    stream = io.BytesIO(output)
    while header := stream.readline().split():
        # A deleted catalog has a blob ID of zeros, and Git reports it as missing.
        if len(header) != 3:
            continue
        content = stream.read(int(header[2]))
        stream.readline()
        try:
            catalogs.append(checked_catalog(json.loads(content)))
        except (ValueError, RecursionError):
            continue  # An earlier commit can hold an invalid catalog.
    return catalogs


def read_catalog(path: Path) -> dict[str, dict[str, Any]]:
    """Read and check a catalog. An error names the file."""
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"The catalog {path} is not a file.")
    try:
        return checked_catalog(json.loads(path.read_text()))
    except ValueError as exc:
        raise ValueError(f"The catalog {path} is not valid: {exc}") from exc


@contextmanager
def catalog_write_lock(folder: Path) -> Iterator[None]:
    """Serialize catalog writes from the installer, draft command, and alias review."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "catalog.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def catalog_text(path: Path) -> str | None:
    """Read the catalog without translating its line endings."""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def format_catalog(root: Path, path: Path, text: str, command: str) -> str:
    """Format the candidate on standard input and check that its JSON values agree."""
    if not command:
        return text
    try:
        args = shlex.split(command)
        if not args:
            raise ValueError("Supply a formatter executable.")
        result = subprocess.run(
            [*args, str(path)],
            cwd=root,
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=30,
            check=True,
        )
        original = json.dumps(json.loads(text), sort_keys=True)
        output = result.stdout.decode("utf-8")
        formatted = json.dumps(json.loads(output), sort_keys=True)
        if formatted != original:
            raise ValueError("The formatter changed catalog values.")
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        reason = reason or f"The formatter exited with status {exc.returncode}."
        raise ValueError(f"Cannot format {path}: {reason}") from exc
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot format {path}: {exc}") from exc
    return output


def file_kept_overlaps(path: Path) -> list[dict[str, str]]:
    """Return the overlaps that the catalog file keeps for the team.

    The file can change after the store read it, so this checks the file again.
    """
    text = catalog_text(path)
    if text is None:
        return []
    data = json.loads(text)
    checked_catalog(data)
    return [
        {field: row[field] for field in OVERLAP_FIELDS}
        for row in data.get("kept_overlaps", [])
    ]


def shared_modules(path: Path) -> list[str]:
    """Return the modules that the catalog marks as shared. read_catalog checks them."""
    data = json.loads(path.read_text()) if path.is_file() else {}
    return list(data.get("shared_modules", []))


# A draft catalog leaves out files that hold no project domain.
DRAFT_SKIPPED_FOLDERS = {"tests", "test", "docs", "alembic", "migrations", "scripts"}


DRAFT_SKIPPED_FILES = {"__init__", "__main__", "conftest", "setup"}
# The extensions of formats for documents, data, and configuration. A file of another
# format that Git reads as text is code. The list names formats, not languages, so a
# file of a new language is code with no change here.
NON_CODE_EXTENSIONS = frozenset(
    "md rst txt adoc json yaml yml toml ini cfg conf env properties xml csv tsv lock svg".split()
)
# Parts of a file name that mark a test file, for example x.test.ts or x_test.go.
TEST_FILE_MARKS = ("_test.", ".test.", ".spec.")


def is_code_file(path: str, eol_info: str) -> bool:
    """Whether a tracked file is code: text, with an extension, and not a data format.

    eol_info is a field of git ls-files --eol. It ends with -text for a binary file.
    """
    name = path.rpartition("/")[2]
    if eol_info in ("i/-text", "w/-text") or name.startswith(".") or "." not in name:
        return False
    return name.rpartition(".")[2].casefold() not in NON_CODE_EXTENSIONS


def tracked_code_files(root: Path) -> list[str]:
    """Return the code files that Git tracks, relative to the root.

    Git leaves out ignored files, such as build output and dependencies.
    """
    return list(indexed_code_files(root, index_version(root)))


def index_version(root: Path) -> tuple[int, int, int] | None:
    """Identify the Git index of the project. Git replaces the file on each change.

    A new repository has no index until the first git add.
    """
    path = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--git-path", "index"], text=True
    )
    try:
        found = (root / path.removesuffix("\n")).stat()
    except FileNotFoundError:
        return None
    return found.st_ino, found.st_mtime_ns, found.st_size


# Git reads the content of each file for this list, so one version of the index gives one list.
@lru_cache(maxsize=INDEXES_CACHED)
def indexed_code_files(
    root: Path, version: tuple[int, int, int] | None
) -> tuple[str, ...]:
    """Return the tracked code files of one version of the Git index."""
    return tuple(list_code_files(root))


def worktree_code_files(root: Path) -> list[str]:
    """Return the tracked code files and the new ones that Git does not ignore."""
    return list_code_files(root, "--cached", "--others", "--exclude-standard")


def list_code_files(root: Path, *options: str) -> list[str]:
    rows = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--eol", *options],
        text=True,
        # One name that is not UTF-8 must not hide the other files.
        errors="replace",
    ).split("\0")
    files = []
    for row in rows:
        # Each row has the end-of-line fields, a tab, and the path.
        info, tab, path = row.partition("\t")
        if not tab:
            continue
        index, worktree = info.split()[:2]
        # The index field of an untracked file is empty.
        if is_code_file(path, worktree if index == "i/" else index):
            files.append(path)
    return files


def module_name(file: str) -> str:
    """Return the file name before its first dot. A Python module name has no dot."""
    return file.rpartition("/")[2].split(".", 1)[0]


def is_test_or_private(name: str) -> bool:
    """Whether a file name marks a test file or a private file."""
    return name.startswith(("_", "test_")) or any(m in name for m in TEST_FILE_MARKS)


def main_extension_first(files: list[str]) -> list[str]:
    """Sort the files by path, with the files of the most common extension first.

    A draft keeps the first file of a domain. The main language of a project then
    gives the same domains when the project also has files of other languages.
    """
    counts = Counter(file.rpartition(".")[2] for file in files)
    return sorted(files, key=lambda f: (-counts[f.rpartition(".")[2]], f))


# One check of a plan compares the same files with the catalog for each change.
@lru_cache(maxsize=PROJECT_MODULES_CACHED)
def project_modules(
    files: tuple[str, ...],
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Return each of the tracked source files that can hold project rules.

    Each item is the file, the module name, and the subpackage folders below the
    package. Tests, migrations, scripts, and private files are left out.
    """
    modules = []
    for file in main_extension_first(list(files)):
        parts = Path(file).parts
        if parts[0] == "src":
            parts = parts[1:]
        module = module_name(file)
        if (
            DRAFT_SKIPPED_FOLDERS.intersection(parts[:-1])
            or module in DRAFT_SKIPPED_FILES
            or is_test_or_private(parts[-1])
        ):
            continue
        modules.append((file, module, tuple(parts[1:-1])))

    return tuple(modules)


def draft_catalog(root: Path) -> dict[str, Any]:
    """Propose one domain for each source file that Git tracks, for the user to edit.

    A module in a subpackage gets the subpackage as its parent domain. The catalog allows
    one parent level, so a deeper module uses its first subpackage as the parent. The
    module classifier matches a module name in a prompt to the domain ID. Add a
    description and aliases in the words that tasks use.
    """
    domains: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    files = tracked_code_files(root)

    for file, module, folders in project_modules(tuple(files)):
        if not usable_domain_id(module):
            skipped.append(file)
            continue
        parent = folders[0] if folders and usable_domain_id(folders[0]) else None
        if parent == module:
            # The module that has the name of its subpackage describes the subpackage.
            parent = None
        if parent:
            if parent not in domains:
                domains[parent] = {"id": parent, "name": domain_name(parent)}
            elif "parent" in domains[parent]:
                # The ID is a child elsewhere, and a child cannot be a parent.
                skipped.append(file)
                continue

        if module in domains:
            if domains[module].get("parent") != parent:
                skipped.append(file)
            continue

        node: dict[str, Any] = {"id": module, "name": domain_name(module)}
        if parent:
            node["parent"] = parent
        # The classifier reads the name, description, and aliases. "source" is a note.
        node["source"] = file
        domains[module] = node

    # A top-level folder with code in its subfolders, such as extension/src, is a
    # surface of the project. Most tasks there name it, so its domain labels a task only
    # when no other domain matches. A flat feature package, such as billing/billing.go,
    # has no subfolder and stays a feature domain.
    surfaces = {Path(f).parts[0] for f in files if f.count("/") > 1}
    for key in surfaces.intersection(domains):
        domains[key]["background"] = True

    draft: dict[str, Any] = {"version": 1, "domains": list(domains.values())}
    if skipped:
        draft["skipped_files"] = skipped
    return draft


def code_names(files: list[str]) -> set[str]:
    """Return the casefolded names of the tracked code files and their folders.

    Tests and scripts count, because an alias can name them.
    """
    names: set[str] = set()
    for file in files:
        names.update(part.casefold() for part in Path(file).parent.parts)
        names.add(module_name(file).casefold())
    return names


def catalog_coverage(
    root: Path,
    nodes: dict[str, dict[str, Any]],
    shared: list[str],
    files: list[str] | None = None,
) -> dict[str, list[Any]]:
    """Compare the catalog with the code files that Git tracks.

    The catalog can already name a new file that Git does not track yet, so a name is
    stale only when no new file has it either. files are the tracked code files, for a
    caller that has them already.
    """
    if files is None:
        files = tracked_code_files(root)
    coverage = module_coverage(files, nodes, shared)
    if coverage["stale_module_aliases"] or coverage["stale_shared_modules"]:
        present = module_coverage(worktree_code_files(root), nodes, shared)
        coverage = present | {"uncovered_modules": coverage["uncovered_modules"]}
    return coverage


def module_domains(
    files: list[str], nodes: dict[str, dict[str, Any]]
) -> dict[str, set[str]]:
    """Return all domains that name each module or one of its package folders."""
    # Two domains can have the same term. module_names keeps only the last of them.
    domains: dict[str, set[str]] = {}
    for key, node in nodes.items():
        for name in module_names({key: node}):
            domains.setdefault(name, set()).add(key)
    return {
        file: {
            key
            for name in (module, *folders)
            for key in domains.get(name.casefold(), ())
        }
        for file, module, folders in project_modules(tuple(files))
    }


def module_coverage(
    files: list[str], nodes: dict[str, dict[str, Any]], shared: list[str]
) -> dict[str, list[Any]]:
    """Find modules that no domain names, and module names that no module has.

    A module is covered when a domain ID, name, or alias, or a shared module entry,
    names the module or one of its package folders. A shared module or package holds
    the rules of many domains. An alias in snake_case counts as a module name, so it
    is stale when no tracked module or folder has that name.
    """

    names = set(module_names(nodes))
    shared_names = {m.casefold() for m in shared}
    known = names | shared_names
    present = code_names(files)

    return {
        "uncovered_modules": [
            file
            for file, module, folders in project_modules(tuple(files))
            if not known.intersection(n.casefold() for n in (module, *folders))
        ],
        "stale_module_aliases": [
            {"domain": key, "alias": alias}
            for key, node in nodes.items()
            for alias in node.get("aliases", [])
            if re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)+", alias, re.I)
            and alias.casefold() not in present
        ],
        "stale_shared_modules": [m for m in shared if m.casefold() not in present],
    }
