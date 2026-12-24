"""Read and write the agent files and the hook entries that install owns."""

import json
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path


from mem_construct.workspace.infrastructure.settings import (
    HOOK_SETTINGS,
    PROFILE_SETTINGS,
)


# The MCP process needs the same memory settings as the hook, because follow-up
# searches and verifications run there. It needs no setting that only hooks read.
FORWARDED = (
    "MEMORY_STATE",
    *(key for key in PROFILE_SETTINGS if key not in HOOK_SETTINGS),
)


BEGIN, END = "# BEGIN mem-construct\n", "# END mem-construct\n"


HOOK_MARKER = "Recall verified project memory"


STOP_MARKER = "Check for project memory to submit"


PUSH_MARKER = "Check for project memory to review"


# Older installations used a status message for Stop. Keep it for upgrades.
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


# The command of every hook that install writes contains this text.
HOOK_COMMAND = "mem_construct.cli hook"


def is_memory_hook(entry: object, event: str = "UserPromptSubmit") -> bool:
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    if not isinstance(command, str) or HOOK_COMMAND not in command:
        return False
    if "statusMessage" in entry:
        return entry["statusMessage"] == HOOK_MARKERS[event]
    if event != "Stop":
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (
        bool(args)
        and Path(args[0]).is_absolute()
        and args[1:]
        in (
            ["-m", "mem_construct.cli", "hook"],
            ["-m", "mem_construct.cli", "hook", "--host", "claude"],
        )
    )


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


@dataclass(frozen=True)
class Agent:
    hook_file: str
    server_file: str
    # Claude Code sends the shell folder as cwd. With --host claude, the hook uses
    # CLAUDE_PROJECT_DIR when that folder is in another repository.
    hook_args: tuple[str, ...] = ()
    # An Antigravity plugin needs a manifest beside its MCP configuration.
    manifest_file: str | None = None


AGENT_FILES = {
    "codex": Agent(".codex/hooks.json", ".codex/config.toml"),
    "claude": Agent(
        ".claude/settings.local.json",
        ".mcp.json",
        ("--host", "claude"),
    ),
    # Antigravity has no MCP file in a worktree. A workspace plugin brings the server.
    "antigravity": Agent(
        ".agents/hooks.json",
        f".agents/plugins/{SERVER}/mcp_config.json",
        ("--host", "antigravity"),
        manifest_file=f".agents/plugins/{SERVER}/plugin.json",
    ),
}


AGENTS = tuple(AGENT_FILES)


def memory_hook(agent: str, event: str) -> dict[str, object]:
    command = [sys.executable, "-m", "mem_construct.cli", "hook"]
    entry: dict[str, object] = {
        "type": "command",
        "command": shlex.join([*command, *AGENT_FILES[agent].hook_args]),
        "timeout": 15,
    }
    if event != "Stop":
        entry["statusMessage"] = HOOK_MARKERS[event]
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
