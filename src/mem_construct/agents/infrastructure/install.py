"""Install the hooks and MCP server of Codex, Claude Code, or Antigravity in each worktree.

Each update replaces the entries that install owns where they are, and keeps the
other entries of the file. A second install with the same Python changes nothing.
"""

import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path


from mem_construct.classification.infrastructure.catalog_files import (
    catalog_text,
    catalog_write_lock,
    format_catalog,
    read_catalog,
)
from mem_construct.embedding.infrastructure.embedder import embed
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import (
    git,
    git_common_dir,
    record_project,
    store_folder,
)
from mem_construct.workspace.infrastructure.settings import (
    DEFAULT_CATALOG,
    MACHINE_SETTINGS,
    PROFILES,
    SETTINGS_FILE,
    read_settings,
    settings_text,
)
from mem_construct.agents.infrastructure.install_common import (
    BEGIN,
    END,
    HOOK_MARKERS,
    SERVER,
    json_object,
    current_text,
    marked_blocks,
    AGENT_FILES,
    AGENTS,
    owns_event,
    hook_text,
    unchanged,
)
from mem_construct.agents.infrastructure.install_claude import (
    is_managed_server,
    claude_server_text,
)
from mem_construct.agents.infrastructure.install_codex import (
    codex_integration,
    has_codex_prompt_hook,
)
from mem_construct.agents.infrastructure.install_antigravity import (
    ANTIGRAVITY_MANIFEST,
    antigravity_integration,
    is_antigravity_hook,
)
from mem_construct.agents.infrastructure.install_git_hooks import (
    GIT_HOOKS,
    hooks_folder,
    hook_writes,
)


def integration(
    root: Path, remove: bool = False, agents: tuple[str, ...] = ("codex",)
) -> dict[Path, str | None]:
    """Return the agent files of one worktree that change. None removes a file.

    Raise before any write on a conflict. A file with the same content is not written.
    """
    files: dict[Path, str | None] = {}
    for name in agents:
        agent = AGENT_FILES[name]
        server, hooks = root / agent.server_file, root / agent.hook_file
        if name == "antigravity":
            files.update(antigravity_integration(root, remove))
        elif name == "codex":
            files.update(codex_integration(server, hooks, remove))
        else:
            files[server] = claude_server_text(server, remove)
            files[hooks] = hook_text(hooks, name, remove, json_object(hooks))
    return {path: text for path, text in files.items() if not unchanged(path, text)}


@dataclass(frozen=True)
class InstallationCheck:
    installed: bool
    hook_update: bool = False
    error: str | None = None


def changed_hooks(root: Path, agent: str, writes: dict[Path, str | None]) -> bool:
    """Compare existing MemConstruct hooks with the proposed installation."""
    if agent == "antigravity":
        hooks = root / AGENT_FILES[agent].hook_file
        return hooks in writes and is_antigravity_hook(json_object(hooks).get(SERVER))
    if agent not in ("codex", "claude"):
        return False
    files = AGENT_FILES[agent]
    hooks = root / files.hook_file
    server = root / files.server_file
    if hooks in writes:
        current = json_object(hooks)
    elif agent == "codex" and server in writes and server.exists():
        current = tomllib.loads(server.read_text())
        proposed = tomllib.loads(writes[server] or "")
        if current.get("hooks") == proposed.get("hooks"):
            return False
    else:
        return False
    return any(owns_event(current, event) for event in HOOK_MARKERS)


def check_installation(root: Path, agent: str) -> InstallationCheck:
    """Report missing, outdated, or unreadable agent configuration without writes."""
    try:
        writes = integration(root, agents=(agent,))
        return InstallationCheck(not writes, changed_hooks(root, agent, writes))
    except (ValueError, OSError) as error:
        return InstallationCheck(False, error=str(error))


def installation_status(root: Path, agent: str) -> tuple[bool, str | None]:
    check = check_installation(root, agent)
    return check.installed, check.error


def agent_files(agent: str) -> tuple[str, ...]:
    a = AGENT_FILES[agent]
    return tuple(n for n in (a.hook_file, a.server_file, a.manifest_file) if n)


def owns_file(path: Path) -> bool:
    """Whether the agent file holds an entry that install wrote."""
    try:
        if path.suffix == ".toml":
            text = path.read_text()
            if marked_blocks(path, text):
                return True
            doc = tomllib.loads(text)
        else:
            doc = json_object(path)
    except (ValueError, OSError):
        # Keep the file hidden when its owner is unclear.
        return path.exists()
    if path.parent.name == ".agents":
        return is_antigravity_hook(doc.get(SERVER))
    if path.name == "plugin.json":
        return doc == ANTIGRAVITY_MANIFEST
    if path.name in (".mcp.json", "mcp_config.json"):
        servers = doc.get("mcpServers")
        return isinstance(servers, dict) and any(
            is_managed_server(servers.get(name)) for name in (SERVER,)
        )
    return any(owns_event(doc, event) for event in HOOK_MARKERS)


def agent_paths(root: Path, agents: tuple[str, ...]) -> list[Path]:
    return [root / name for agent in agents for name in agent_files(agent)]


def not_ignored(paths: list[Path]) -> list[str]:
    """Return the files that Git does not ignore, tracked or not. They hold a machine path."""
    shown = []
    for path in paths:
        ignored = subprocess.run(
            ["git", "-C", str(path.parent), "check-ignore", "-q", str(path)],
            capture_output=True,
        )
        if ignored.returncode != 0:
            shown.append(str(path))
    return shown


def exclude_file(project: str | Path) -> Path:
    """Return the exclude file of the repository. Every worktree reads it."""
    common = git(project, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common) / "info/exclude"


def exclude_text(path: Path, add: set[str], drop: set[str]) -> str | None:
    """Add and remove patterns in the block that install owns.

    The agent files hold the path of this Python, so Git must not show them as
    changes. Other lines in the block keep their order, because Git reads the rules
    in order. The exclude file itself stays, even when the block goes away.
    """
    text = path.read_text() if path.exists() else ""
    blocks = marked_blocks(path, text)
    if not blocks and not add:
        return current_text(path)

    inner = [line for _, _, block in blocks for line in block.splitlines()]
    kept = [line for line in inner if line.strip() not in drop]
    present = {line.strip() for line in kept}
    lines = kept + [p for p in sorted(add) if p not in present]

    rest = text
    for begin, stop, _ in reversed(blocks):
        rest = rest[:begin] + rest[stop:]

    block = BEGIN + "".join(line + "\n" for line in lines) + END if lines else ""
    if blocks:
        new = rest[: blocks[0][0]] + block + rest[blocks[0][0] :]
    else:
        new = text + ("\n" if text and not text.endswith("\n") else "") + block
    return new if new or path.exists() else None


def worktrees(project: str | Path) -> list[Path]:
    """Return the checked-out worktrees of the repository. Skip bare and missing ones."""
    roots = []
    for block in git(project, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        path = next(
            (n.removeprefix("worktree ") for n in lines if n.startswith("worktree ")),
            None,
        )
        stale = "bare" in lines or any(n.startswith("prunable") for n in lines)
        # Before Python 3.14, Path.is_dir raises for a folder that is not readable.
        if path and not stale and os.path.isdir(path):
            roots.append(Path(path))
    return roots


def codex_hook_root(project: str | Path) -> Path | None:
    """Return the folder whose hooks Codex runs in a linked worktree.

    Codex uses the parent of a shared .git folder. With another Git folder, such as
    repo.git or the folder of a submodule, it runs the hooks of the worktree.
    """
    common = git_common_dir(project)
    return common.parent if common.name == ".git" else None


def codex_worktree_warnings(project: str | Path) -> list[str]:
    """Warn about linked worktrees whose Codex hooks never run."""
    main = codex_hook_root(project)
    if main is None or has_codex_prompt_hook(main):
        return []
    silent = [str(root) for root in worktrees(project) if has_codex_prompt_hook(root)]
    if not silent:
        return []
    if git(main, "rev-parse", "--is-bare-repository") == "true":
        # Install needs a checkout, and this folder holds only the Git folder.
        fix = (
            "Add the MemConstruct hooks from .codex/hooks.json or .codex/config.toml "
            f"of a worktree to {main / '.codex/hooks.json'}. Keep its other hooks."
        )
    else:
        fix = (
            f"Run `{cli_command()} --project {shlex.quote(str(main))} "
            "init --agent codex`."
        )
    return [
        f"In a linked worktree, Codex runs the hooks of {main}. That folder has no "
        "readable MemConstruct hooks, so Codex runs no memory hooks in "
        f"{', '.join(silent)}. {fix}"
    ]


def profile_problems(settings: dict[str, str], root: Path) -> list[str]:
    """Check that the settings can work on this machine. Return one message for each problem."""
    problems = []
    # The frozen configuration uses hybrid retrieval: sqlite-vec and the worker.
    try:
        import sqlite_vec

        with closing(sqlite3.connect(":memory:")) as db:
            if not hasattr(db, "enable_load_extension"):
                problems.append(
                    "This Python cannot load SQLite extensions. Use a build that can, such as Homebrew Python."
                )
            else:
                db.enable_load_extension(True)
                sqlite_vec.load(db)
    except ImportError:
        problems.append("Install sqlite-vec. The store needs it.")
    except sqlite3.Error as exc:
        problems.append(f"sqlite-vec does not load: {exc}.")

    socket = settings.get("MEMORY_SOCKET")
    if embed(["Check the worker."], Path(socket) if socket else None) is None:
        problems.append(
            "The worker does not answer an embed request. Start it with "
            "`mem-construct worker`, with the embedder in the local cache."
        )

    if "MEMORY_CATALOG" in settings:
        # The store reads a relative catalog path from the worktree root.
        path = root / settings["MEMORY_CATALOG"]
        try:
            if not path.is_file():
                problems.append(f"The catalog {path} does not exist.")
            elif not read_catalog(path):
                problems.append(f"The catalog {path} has no domains.")
        except ValueError as exc:
            problems.append(str(exc))
    return problems


def catalog_warnings(settings: dict[str, str], root: Path) -> list[str]:
    """Warn when a catalog setting hides the catalog that the repository tracks."""
    setting = settings.get("MEMORY_CATALOG")
    tracked = root / DEFAULT_CATALOG
    chosen = root / setting if setting else None
    # A tracked file that this worktree deleted cannot replace the setting.
    if chosen is None or not tracked.is_file():
        return []
    if chosen.exists() and chosen.samefile(tracked):
        return []

    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--error-unmatch", DEFAULT_CATALOG],
        capture_output=True,
    )
    if listed.returncode != 0:
        return []

    return [
        f"MEMORY_CATALOG points to {setting}, so the store ignores the tracked "
        f"catalog {tracked}. Run `install --profile PROFILE --no-catalog` to use it."
    ]


_PR_WORKFLOW_RE = re.compile(r"(?m)^\s*pull_request\b")


def ci_fast_path_warnings(root: Path) -> list[str]:
    """Warn when GitHub pull-request workflows lack a .memory/ fast path."""
    workflows = root / ".github/workflows"
    if (
        (root / ".github").is_symlink()
        or workflows.is_symlink()
        or not workflows.is_dir()
    ):
        return []
    try:
        entries = sorted(workflows.iterdir())
    except OSError:
        return []
    has_pr_workflow = False
    for path in entries:
        if path.suffix not in (".yml", ".yaml"):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if ".memory/" in text:
            return []
        if _PR_WORKFLOW_RE.search(text):
            has_pr_workflow = True
    if not has_pr_workflow:
        return []
    return [
        "GitHub PR CI workflows have no .memory/ fast path. Memory-only PRs will run "
        "full CI; see mem-construct-setup for the fail-closed pattern."
    ]


# The console scripts that --link-command links: the full name and the short name.
# The first name is the "link" result field.
COMMAND_NAMES = ("mem-construct", "memc")


def cli_command() -> str:
    """Return the command that runs this harness, for the user to type."""
    script = Path(sys.executable).parent / COMMAND_NAMES[0]
    if script.exists():
        return shlex.quote(str(script))
    return shlex.join([sys.executable, "-m", "mem_construct.cli"])


def command_link(name: str) -> Path:
    """The link in the user command folder. Most shells put it on the PATH."""
    return Path.home() / ".local/bin" / name


def link_target(name: str) -> Path:
    return Path(sys.executable).parent / name


def link_problem(name: str) -> str | None:
    """Check the link before any write. Refuse a file or a link of another install."""
    link, target = command_link(name), link_target(name)
    if not target.exists():
        return f"{target} does not exist. Install the package first."
    if link.parent.exists() and not link.parent.is_dir():
        return f"{link.parent} is not a folder."
    if link.is_symlink():
        if link.resolve() == target.resolve():
            return None
        return f"{link} links to another install, {os.readlink(link)}."
    if link.exists():
        return f"{link} exists and is not a link to this {name} command."
    return None


def update_links(remove: bool) -> dict[str, object]:
    links = [command_link(name) for name in COMMAND_NAMES]
    for name, link in zip(COMMAND_NAMES, links):
        target = link_target(name)
        if remove:
            # Remove only a link to this install.
            if link.is_symlink() and link.resolve() == target.resolve():
                link.unlink()
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.is_symlink():
            link.symlink_to(target)

    result: dict[str, object] = {
        "link": str(links[0]),
        "links": [str(link) for link in links],
        "linked": any(link.is_symlink() for link in links),
    }

    if not remove:
        folders = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        result["on_path"] = any(
            Path(p).expanduser().resolve() == links[0].parent.resolve() for p in folders
        )
    return result


def command_hint(name: str, relink: str) -> str | None:
    """Return how to fix the command name on PATH, or None if it runs this install."""
    target = link_target(name)
    found = shutil.which(name)
    if found and target.exists() and Path(found).resolve() == target.resolve():
        return None

    link = command_link(name)
    entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]

    if found:
        return (
            f"PATH runs {found}, which is a different installation. "
            f"The hooks use {cli_command()}."
        )
    if link.is_symlink() and not link.exists():
        return f"{link} is a broken link. Remove it, then run {relink}."
    if link.is_symlink() and link.resolve() == target.resolve():
        named = any(
            Path(p).expanduser().resolve() == link.parent.resolve() for p in entries
        )
        if named:
            return (
                f"PATH names {link.parent} with a literal ~. zsh does not expand it. "
                "Use the full path."
            )
        return f"Add {link.parent} to PATH."
    return link_problem(name) or f"Run {relink} in this repository."


def command_state(agents: tuple[str, ...]) -> dict[str, object]:
    """Report whether each command name on PATH runs this install, and how to fix it.

    The hooks run this install by its full path. Another install on PATH reads and
    writes the same store with different code. agents are the agents that this
    worktree has, so the suggested install command keeps them.
    """
    agent = "all" if set(agents) == set(AGENTS) else (agents[0] if agents else "codex")
    relink = f"`{cli_command()} install --agent {agent} --link-command`"
    for name in COMMAND_NAMES:
        hint = command_hint(name, relink)
        if hint:
            return {"command_on_path": False, "command_hint": hint}
    return {"command_on_path": True}


def write_or_restore(writes: list[tuple[Path, str | None]]) -> None:
    """Write or remove each file. If a step fails, restore the files already changed."""
    done: list[tuple[Path, bytes | None, bool]] = []

    try:
        for path, content in writes:
            old = path.read_bytes() if path.exists() else None
            made = not path.parent.exists()
            if content is None:
                path.unlink()
            else:
                atomic(path, content)
            done.append((path, old, made))
    except OSError:
        for path, old, made in reversed(done):
            if old is None:
                path.unlink(missing_ok=True)
                if made and not any(path.parent.iterdir()):
                    path.parent.rmdir()
            else:
                atomic(path, old)
        raise


def refresh_apolo_roles(root: Path) -> list[str]:
    """Refresh managed roles after the installer writes the integration files."""
    if (root / ".apolo-agent-harness-ignore").exists():
        return []
    warning = f"The Apolo role refresh failed for {root}."
    try:
        for name in ("AGENTS.override.md", "AGENTS.md"):
            guide = root / name
            if guide.is_symlink():
                return []
            if guide.is_file() and (content := guide.read_bytes()).strip():
                if b"<!-- apolo-agent-harness:start -->" not in content:
                    return []
                break
        else:
            return []
        configured = os.environ.get("APOLO_HARNESS_PATH")
        harness = (
            Path(configured) if configured else Path.home() / "apolo-agent-harness"
        )
        script = (harness / "scripts/refresh_memory.py").resolve()
        if (
            not harness.is_absolute()
            or not script.is_relative_to(harness.resolve())
            or not script.is_file()
            or script.is_relative_to(root.resolve())
            or any(script.is_relative_to(tree.resolve()) for tree in worktrees(root))
        ):
            return [
                f"{warning} Set APOLO_HARNESS_PATH to an absolute harness path "
                "outside all project worktrees. Check that scripts/refresh_memory.py exists."
            ]
        result = subprocess.run(
            [sys.executable, "-IB", str(script), str(root)],
            cwd=harness,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        return [
            f"{warning} The refresh exceeded {error.timeout} seconds. Run the project harness setup."
        ]
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return [
            f"{warning} Check the project and harness paths. Run the project harness setup."
        ]
    if result.returncode:
        return [
            f"{warning} The command returned exit code {result.returncode}. Run the project harness setup."
        ]
    return []


def install_repository(
    project: str | Path,
    *,
    remove: bool = False,
    every_worktree: bool = False,
    profile: str | None = None,
    catalog_path: str | None = None,
    catalog_formatter: str | None = None,
    drop_catalog: bool = False,
    agents: tuple[str, ...] = ("codex",),
    git_exclude: bool = True,
    link_command: bool = False,
    git_hooks: bool = True,
) -> dict[str, object]:
    """Install or remove the integration, and write the repository settings.

    Do all checks before the first write, so a refusal changes nothing. If a write
    fails, restore the files already written. Removal keeps the settings file, because
    it belongs to the store that the worktrees share. With git_exclude, the agent files
    go into the exclude file of the repository. Removal always takes them out.
    link_command adds or removes the user command links, and git_hooks the reminder
    hooks of the repository.
    """
    root = Path(git(project, "rev-parse", "--show-toplevel"))
    folder = store_folder(project)
    roots = worktrees(project) if every_worktree else [root]

    settings = None
    if profile:
        settings = dict(PROFILES[profile])
        try:
            current = read_settings(folder)
        except ValueError:
            # The new profile replaces a file that no store can read.
            current = None

        for key in MACHINE_SETTINGS:
            # A value of the profile wins over the current one.
            if current and key in current["settings"] and key not in settings:
                settings[key] = current["settings"][key]
        if drop_catalog:
            settings.pop("MEMORY_CATALOG", None)
        if catalog_path:
            # A path on the command line is relative to the current folder.
            settings["MEMORY_CATALOG"] = str(Path(catalog_path).expanduser().resolve())

        if catalog_formatter is not None:
            if catalog_formatter:
                settings["MEMORY_CATALOG_FORMATTER"] = catalog_formatter
            else:
                settings.pop("MEMORY_CATALOG_FORMATTER", None)

        problems = profile_problems(settings, root)
        if problems:
            raise ValueError(" ".join(problems))

    writes: list[tuple[Path, str | None]] = [
        (path, text)
        for each in roots
        for path, text in integration(each, remove, agents).items()
    ]

    original_catalogs: dict[Path, str] = {}
    if catalog_formatter:
        assert settings is not None
        seen: set[Path] = set()
        for each in roots:
            path = each / settings.get("MEMORY_CATALOG", DEFAULT_CATALOG)
            target = path.resolve()
            if target in seen:
                continue
            seen.add(target)
            old = catalog_text(path)
            candidate = old if old is not None else '{"version":1,"domains":[]}\n'
            formatted = format_catalog(each, path, candidate, catalog_formatter)
            if old is not None and formatted != old:
                original_catalogs[target] = old
                writes.append((target, formatted))

    if git_exclude or remove:
        exclude = exclude_file(project)
        patterns = {"/" + name for agent in agents for name in agent_files(agent)}
        add, drop = (set(), patterns) if remove else (patterns, set())
        if remove:
            # The exclude file is shared. Keep a pattern while another worktree holds
            # an install entry in that file.
            done = {each.resolve() for each in roots}
            others = [w for w in worktrees(project) if w.resolve() not in done]
            drop = {
                p for p in patterns if not any(owns_file(w / p[1:]) for w in others)
            }

        text = exclude_text(exclude, add, drop)
        if not unchanged(exclude, text):
            writes.append((exclude, text))

    hooks = hook_writes(project, remove) if git_hooks else []
    writes += hooks

    if link_command and not remove:
        for name in COMMAND_NAMES:
            if problem := link_problem(name):
                raise ValueError(problem)

    result: dict[str, object] = {}
    if profile and settings is not None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        writes.append((folder / SETTINGS_FILE, settings_text(profile, settings)))
        result["profile"] = profile
        result["settings"] = settings

    with catalog_write_lock(folder) if original_catalogs else nullcontext():
        for path, old in original_catalogs.items():
            if catalog_text(path) != old:
                raise ValueError(
                    f"The catalog {path} changed during formatting. Retry the install."
                )
        write_or_restore(writes)
    if not remove:
        # The UI lists the stores by this record. Removal keeps it with the store.
        record_project(project, folder)

    for path, text in hooks:
        if text is not None:
            path.chmod(0o755)
    if git_hooks:
        # Removal skips a hooks folder outside the Git folder, so it lists no hook.
        git_folder, owned_folder = hooks_folder(project)
        names = GIT_HOOKS if owned_folder else ()
        result["git_hooks"] = [str(git_folder / name) for name in names]
    if link_command:
        result.update(update_links(remove))
    result["command"] = cli_command()

    if settings is None:
        try:
            found = read_settings(folder)
        except ValueError:
            found = None
        settings = found["settings"] if found else {}

    warnings = catalog_warnings(settings, root)
    if "claude" in agents or "codex" in agents:
        for each in roots:
            warnings.extend(refresh_apolo_roles(each))
    if not remove:
        warnings = [*warnings, *ci_fast_path_warnings(root)]
    if "codex" in agents:
        # A removal from the main checkout also stops the hooks of the linked worktrees.
        silent = codex_worktree_warnings(project)
        if remove and silent:
            silent.append(
                "To remove Codex from those linked worktrees instead, run "
                f"`{cli_command()} uninstall --agent codex --no-git-hooks` in each one."
            )
        warnings = [*warnings, *silent]
    if warnings:
        result["warnings"] = warnings
    if (folder / SETTINGS_FILE).exists():
        result["settings_file"] = str(folder / SETTINGS_FILE)

    result["worktrees"] = [
        {"worktree": str(each), "agents": list(agents), "installed": not remove}
        for each in roots
    ]

    if not remove:
        shown = not_ignored([p for each in roots for p in agent_paths(each, agents)])
        if shown:
            result["not_ignored"] = shown
    return result
