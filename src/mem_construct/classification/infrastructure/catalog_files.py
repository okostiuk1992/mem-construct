"""Read the domain catalog file, and compare the catalog with the Python files that Git tracks."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from mem_construct.classification.domain.catalog import (
    checked_catalog,
    domain_name,
    module_names,
    usable_domain_id,
)
from mem_construct.workspace.infrastructure.settings import catalog_setting


def catalog(root: Path) -> dict[str, dict[str, Any]]:
    """Read the catalog that MEMORY_CATALOG names, relative to the root, or the default file."""
    return read_catalog(root / catalog_setting())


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


def shared_modules(path: Path) -> list[str]:
    """Return the modules that the catalog marks as shared. read_catalog checks them."""
    data = json.loads(path.read_text()) if path.is_file() else {}
    return list(data.get("shared_modules", []))


# A draft catalog leaves out files that hold no project domain.
DRAFT_SKIPPED_FOLDERS = {"tests", "test", "docs", "alembic", "migrations", "scripts"}


DRAFT_SKIPPED_FILES = {"__init__", "__main__", "conftest", "setup"}


def tracked_python_files(root: Path) -> list[str]:
    """Return the Python files that Git tracks, relative to the root."""
    files = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.py"], text=True
    ).split("\0")
    return [file for file in files if file]


def project_modules(root: Path) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return each tracked Python module that can hold project rules.

    Each item is the file, the module name, and the subpackage folders below the
    package. Tests, migrations, scripts, and private modules are left out.
    """
    modules = []
    for file in sorted(tracked_python_files(root)):
        parts = Path(file).parts
        if parts[0] == "src":
            parts = parts[1:]
        module = Path(parts[-1]).stem
        if (
            len(parts) < 2
            or DRAFT_SKIPPED_FOLDERS.intersection(parts[:-1])
            or module in DRAFT_SKIPPED_FILES
            or module.startswith(("_", "test_"))
        ):
            continue
        modules.append((file, module, tuple(parts[1:-1])))

    return modules


def draft_catalog(root: Path) -> dict[str, Any]:
    """Propose one domain for each Python module that Git tracks, for the user to edit.

    A module in a subpackage gets the subpackage as its parent domain. The catalog allows
    one parent level, so a deeper module uses its first subpackage as the parent. The
    module classifier matches a module name in a prompt to the domain ID. Add a
    description and aliases in the words that tasks use.
    """
    domains: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []

    for file, module, folders in project_modules(root):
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

    draft: dict[str, Any] = {"version": 1, "domains": list(domains.values())}
    if skipped:
        draft["skipped_files"] = skipped
    return draft


def tracked_python_names(root: Path) -> set[str]:
    """Return the casefolded names of all tracked Python modules and their folders."""
    names: set[str] = set()
    for file in tracked_python_files(root):
        path = Path(file)
        names.update(part.casefold() for part in path.parent.parts)
        names.add(path.stem.casefold())
    return names


def catalog_coverage(
    root: Path, nodes: dict[str, dict[str, Any]], shared: list[str]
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
    present = tracked_python_names(root)

    return {
        "uncovered_modules": [
            file
            for file, module, folders in project_modules(root)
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
