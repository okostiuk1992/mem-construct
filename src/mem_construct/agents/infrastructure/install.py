"""Install the prompt hook and MCP server of Codex or Claude Code in each worktree.

Each update replaces the entries that install owns where they are, and keeps the
other entries of the file. A second install with the same Python changes nothing.
"""

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path

import tomlkit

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
    record_project,
    store_folder,
)
from mem_construct.workspace.infrastructure.settings import (
    DEFAULT_CATALOG,
    MACHINE_SETTINGS,
    PROFILE_SETTINGS,
    PROFILES,
    SETTINGS_FILE,
    read_settings,
    settings_text,
)

# The MCP process needs the same memory settings as the hook, because follow-up
# searches and verifications run there.
FORWARDED = ("MEMORY_STATE", *PROFILE_SETTINGS)
BEGIN, END = "# BEGIN mem-construct\n", "# END mem-construct\n"
HOOK_MARKER = "Recall verified project memory"
STOP_MARKER = "Check for project memory to submit"
PUSH_MARKER = "Check for project memory to review"
# The hook entries that install owns, by event. Each status message marks its entry.
HOOK_MARKERS = {
    "UserPromptSubmit": HOOK_MARKER,
    "Stop": STOP_MARKER,
    "PostToolUse": PUSH_MARKER,
}
# The tool that each tool event of install watches. Both agents name the shell Bash.
HOOK_MATCHERS = {"PostToolUse": "Bash"}
# The name of the MCP server in the agent configuration. Agents show its tools under it.
SERVER = "mem-construct"
MCP_ARGS = ["-m", "mem_construct.cli", "mcp"]
# Claude Code may start the server without the parent environment. The marker names
# the .mcp.json entry that install owns. An empty MEMORY_STATE selects the default store.
INSTALL_MARK = "MEM_CONSTRUCT_INSTALL"
CLAUDE_SERVER_ENV = {"MEMORY_STATE": "${MEMORY_STATE:-}", INSTALL_MARK: "managed"}
# The command of every hook that install writes contains this text.
HOOK_COMMAND = "mem_construct.cli hook"


def is_memory_hook(entry: object, event: str = "UserPromptSubmit") -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("statusMessage") == HOOK_MARKERS[event]
        and isinstance(entry.get("command"), str)
        and HOOK_COMMAND in entry["command"]
    )


def is_managed_server(entry: object) -> bool:
    env = entry.get("env") if isinstance(entry, dict) else None
    return isinstance(env, dict) and env.get(INSTALL_MARK) == "managed"


def json_object(path: Path) -> dict:
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object.")
    return data


def current_text(path: Path) -> str | None:
    """Return the file as it is. Removal that finds no owned entry changes nothing."""
    return path.read_text() if path.exists() else None


def json_text(doc: dict) -> str | None:
    """Return the file text, or None to remove a file that holds nothing."""
    return json.dumps(doc, indent=2) + "\n" if doc else None


def marked_blocks(path: Path, text: str) -> list[tuple[int, int, str]]:
    """Return the start, the stop, and the inner text of each block that install wrote.

    The blocks are in the order of the file.
    """
    blocks = []
    start = text.find(BEGIN)
    while start >= 0:
        stop = text.find(END, start)
        if stop < 0:
            raise ValueError(f"{path} has '{BEGIN.strip()}' without '{END.strip()}'.")
        blocks.append((start, stop + len(END), text[start + len(BEGIN) : stop]))
        start = text.find(BEGIN, stop)
    return blocks


def codex_server_text(path: Path, remove: bool) -> str | None:
    text = path.read_text() if path.exists() else ""
    blocks = marked_blocks(path, text)
    if remove and not blocks:
        return current_text(path)

    rest = text
    for begin, stop, _ in reversed(blocks):
        rest = rest[:begin] + rest[stop:]
    servers = tomllib.loads(rest).get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path} has an invalid mcp_servers table.")
    if not remove and SERVER in servers:
        raise ValueError(f"{path} has another {SERVER} MCP server.")

    block = ""
    if not remove:
        block = (
            BEGIN
            + "# This server runs locally over stdio.\n"
            + f"[mcp_servers.{SERVER}]\ncommand = "
            + json.dumps(sys.executable)
            + "\nargs = "
            + json.dumps(MCP_ARGS)
            + "\nenv_vars = "
            + json.dumps(list(FORWARDED))
            + '\ntools.update_task_summary.approval_mode = "approve"\n'
            + 'tools.propose_verdict.approval_mode = "approve"\n'
            + END
        )

    if blocks:
        # The first block keeps its place. A second block from a merge goes away.
        first = blocks[0][0]
        new = rest[:first] + block + rest[first:]
    else:
        new = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block

    tomllib.loads(new)
    return new if new.strip() else None


def claude_server_text(path: Path, remove: bool) -> str | None:
    """Install owns only the entries with its marker. Another entry with the server name
    is a conflict on install. An entry without the marker stays on removal."""
    doc = json_object(path)
    servers = doc.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path} has an invalid mcpServers object.")

    owned = [name for name in (SERVER,) if is_managed_server(servers.get(name))]
    if remove and not owned:
        return current_text(path)
    if SERVER in servers and SERVER not in owned:
        raise ValueError(f"{path} has another {SERVER} MCP server.")

    entry = {
        "command": sys.executable,
        "args": MCP_ARGS,
        "env": dict(CLAUDE_SERVER_ENV),
    }

    kept: dict[str, object] = {}
    for name, value in servers.items():
        if name not in owned:
            kept[name] = value
        elif not remove and SERVER not in kept:
            # The new entry takes the place of the first entry that install owns.
            kept[SERVER] = entry
    if not remove and SERVER not in kept:
        kept[SERVER] = entry

    if kept:
        doc["mcpServers"] = kept
    else:
        doc.pop("mcpServers", None)
    return json_text(doc)


@dataclass(frozen=True)
class Agent:
    hook_file: str
    server_file: str
    # Claude Code sends the shell folder as cwd. With --host claude, the hook uses
    # CLAUDE_PROJECT_DIR, the folder where the session started.
    hook_args: tuple[str, ...] = ()
    # The permission rule that limits the PostToolUse hook to a push. Codex has no
    # such filter, so its hook runs after each shell command and checks the command.
    push_filter: str | None = None


AGENT_FILES = {
    "codex": Agent(".codex/hooks.json", ".codex/config.toml"),
    "claude": Agent(
        ".claude/settings.local.json",
        ".mcp.json",
        ("--host", "claude"),
        "Bash(git push *)",
    ),
}
AGENTS = tuple(AGENT_FILES)


def memory_hook(agent: str, event: str) -> dict[str, object]:
    command = [sys.executable, "-m", "mem_construct.cli", "hook"]
    entry: dict[str, object] = {
        "type": "command",
        "command": shlex.join([*command, *AGENT_FILES[agent].hook_args]),
        "statusMessage": HOOK_MARKERS[event],
        "timeout": 15,
    }
    push_filter = AGENT_FILES[agent].push_filter
    if event == "PostToolUse" and push_filter:
        entry["if"] = push_filter
    return entry


def owns_event(doc: dict, event: str) -> bool:
    hooks = doc.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    return isinstance(groups, list) and any(
        is_memory_hook(h, event)
        for g in groups
        if isinstance(g, dict) and isinstance(g.get("hooks"), list)
        for h in g["hooks"]
    )


def place_hook(path: Path, hooks: dict, event: str, agent: str, remove: bool) -> None:
    """Replace or remove the memory hook of one event in the hooks object."""
    if remove and event not in hooks:
        return

    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list) or not all(
        isinstance(g, dict) and isinstance(g.get("hooks", []), list) for g in groups
    ):
        raise ValueError(f"{path} has an invalid {event} hook list.")
    replacement = memory_hook(agent, event)
    matcher = HOOK_MATCHERS.get(event)
    placed = remove
    empty_groups = []
    for group_index, group in enumerate(groups):
        entries = group.get("hooks", [])
        obsolete = []
        for index, entry in enumerate(entries):
            if not is_memory_hook(entry, event):
                continue
            if placed:
                obsolete.append(index)
            else:
                if matcher is not None and group.get("matcher") != matcher:
                    if not all(is_memory_hook(hook, event) for hook in entries):
                        raise ValueError(
                            f"{path} has a shared {event} group with a different matcher. "
                            f"Move the memc hook to a separate group with matcher {matcher!r}."
                        )
                    group["matcher"] = matcher
                if entry != replacement:
                    del entries[index]
                    entries.insert(index, replacement)
                placed = True
        for index in reversed(obsolete):
            del entries[index]
        if obsolete and not entries:
            empty_groups.append(group_index)
    for index in reversed(empty_groups):
        del groups[index]

    if not placed:
        new_group: dict[str, object] = {"hooks": [replacement]}
        if matcher is not None:
            new_group["matcher"] = matcher
        groups.append(new_group)
    if empty_groups and not groups:
        del hooks[event]


def hook_object(path: Path, doc: dict) -> dict:
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} has an invalid hooks object.")
    return hooks


def update_hooks(path: Path, doc: dict, agent: str, remove: bool) -> bool:
    if remove and not any(owns_event(doc, event) for event in HOOK_MARKERS):
        return False
    hooks = hook_object(path, doc)
    if "hooks" not in doc:
        doc["hooks"] = hooks
        hooks = doc["hooks"]
    for event in HOOK_MARKERS:
        place_hook(path, hooks, event, agent, remove)
    if not hooks:
        del doc["hooks"]
    return True


def hook_text(path: Path, agent: str, remove: bool, doc: dict) -> str | None:
    if update_hooks(path, doc, agent, remove):
        return json_text(doc)
    return current_text(path)


def codex_integration(
    server: Path, hooks: Path, remove: bool
) -> dict[Path, str | None]:
    config = codex_server_text(server, remove)
    toml = tomllib.loads(config or "")
    inline = any(
        groups
        for event, groups in hook_object(server, toml).items()
        if event != "state"
    )
    standalone = json_object(hooks)
    if not remove and inline and any(hook_object(hooks, standalone).values()):
        raise ValueError(
            f"{server} and {hooks} both define Codex hooks. "
            "Keep the hook definitions in one file before installing."
        )

    if inline:
        doc = tomlkit.parse(config or "")
        if update_hooks(server, doc, "codex", remove):
            updated = doc.as_string()
            if tomllib.loads(updated) != toml:
                config = updated if updated.strip() else None

    files = {server: config}
    if remove or not inline:
        files[hooks] = hook_text(hooks, "codex", remove, standalone)
    return files


def unchanged(path: Path, text: str | None) -> bool:
    if not path.exists():
        return text is None
    if text is None:
        return False
    old = path.read_text()
    if old == text or path.suffix != ".json":
        return old == text
    try:
        return json.loads(old) == json.loads(text)
    except ValueError:
        return False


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
        if name == "codex":
            files.update(codex_integration(server, hooks, remove))
        else:
            files[server] = claude_server_text(server, remove)
            files[hooks] = hook_text(hooks, name, remove, json_object(hooks))
    return {path: text for path, text in files.items() if not unchanged(path, text)}


def installation_status(root: Path, agent: str) -> tuple[bool, str | None]:
    """Report whether install has changes to make and why a check failed."""
    try:
        return not integration(root, agents=(agent,)), None
    except (ValueError, OSError) as error:
        return False, str(error)


def agent_files(agent: str) -> tuple[str, str]:
    return AGENT_FILES[agent].hook_file, AGENT_FILES[agent].server_file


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
    if path.name == ".mcp.json":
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
        if path and not stale and Path(path).is_dir():
            roots.append(Path(path))
    return roots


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


# The console scripts that --link-command links: the full name and the short name.
# The first name is the "link" result field.
COMMAND_NAMES = ("mem-construct", "memc")


def cli_command() -> str:
    """Return the command that runs this harness, for the user to type."""
    script = Path(sys.executable).parent / COMMAND_NAMES[0]
    if script.exists():
        return str(script)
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


# The reminder hook prints what waits for the user after a pull, after a branch
# change, and before a push. It reads the store and the catalog only. It never runs
# a check. It never blocks the push, because the store does not go with the push.
HOOK_SIGNATURE = "# mem-construct reminder hook"
GIT_HOOKS = ("post-merge", "post-checkout", "pre-push")


def hooks_folder(project: str | Path) -> tuple[Path, bool]:
    """Return the hooks folder, and whether it is in the Git folder of the repository.

    Outside it, core.hooksPath points into the worktree, where the hooks are team
    files, or to a folder that other repositories share. Install never writes there.
    """
    folder = Path(
        git(project, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    )
    common = Path(
        git(project, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    return folder, folder.resolve().is_relative_to(common.resolve())


def hook_script(name: str) -> str:
    # post-checkout gets 1 as its third argument for a branch change, 0 for files.
    guard = '[ "$3" = "1" ] || exit 0\n' if name == "post-checkout" else ""
    command = shlex.join([sys.executable, "-m", "mem_construct.cli"])
    return (
        "#!/bin/sh\n"
        f"{HOOK_SIGNATURE}. `mem-construct uninstall` removes it.\n"
        + guard
        + f'{command} --project "$(git rev-parse --show-toplevel)" remind || true\n'
    )


# Install adds the Git hooks by default, so each refusal names the way to skip them.
SKIP_GIT_HOOKS = "Or use --no-git-hooks to skip the reminder hooks."


def hook_writes(project: str | Path, remove: bool) -> list[tuple[Path, str | None]]:
    """Plan the hook files. Refuse to replace a hook that install did not write."""
    folder, owned_folder = hooks_folder(project)
    if not owned_folder:
        if remove:
            # Install never writes outside the Git folder, so there is nothing to remove.
            return []
        raise ValueError(
            f"core.hooksPath points to {folder}. Add the reminder there yourself. "
            + SKIP_GIT_HOOKS
        )
    writes: list[tuple[Path, str | None]] = []
    for name in GIT_HOOKS:
        path = folder / name
        current = path.read_text(errors="replace") if path.is_file() else ""
        owned = HOOK_SIGNATURE in current
        if path.exists() and not owned:
            if remove:
                continue
            raise ValueError(
                f"{path} exists. Add the reminder to it yourself. " + SKIP_GIT_HOOKS
            )
        text = None if remove else hook_script(name)
        if not unchanged(path, text):
            writes.append((path, text))
    return writes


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
            if current and key in current["settings"]:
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
