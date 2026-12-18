"""Install the hooks and the MCP server of Antigravity in each worktree.

Antigravity names each hook at the top level of .agents/hooks.json. Install owns the
hook named mem-construct when each of its commands runs the memory hook. The server
comes from a workspace plugin, because Antigravity has no MCP file in a worktree.
"""

import shlex
import sys
from pathlib import Path


from mem_construct.agents.infrastructure.install_common import (
    AGENT_FILES,
    HOOK_COMMAND,
    SERVER,
    current_text,
    json_object,
    json_text,
)
from mem_construct.agents.infrastructure.install_claude import (
    INSTALL_MARK,
    server_text,
)


ANTIGRAVITY_FLAT_EVENTS = ("PreInvocation", "Stop")
ANTIGRAVITY_TOOL_EVENTS = ("PostToolUse",)
ANTIGRAVITY_TOOL_MATCHER = "run_command"
# PreInvocation runs before each model call. The hook answers only the first call of a turn.
ANTIGRAVITY_EVENTS = (*ANTIGRAVITY_FLAT_EVENTS, *ANTIGRAVITY_TOOL_EVENTS)


def antigravity_hook() -> dict[str, object]:
    command = [sys.executable, "-m", "mem_construct.cli", "hook"]
    handler = {
        "type": "command",
        "command": shlex.join([*command, *AGENT_FILES["antigravity"].hook_args]),
        "timeout": 15,
    }
    hook: dict[str, object] = {
        event: [dict(handler)] for event in ANTIGRAVITY_FLAT_EVENTS
    }
    for event in ANTIGRAVITY_TOOL_EVENTS:
        hook[event] = [{"matcher": ANTIGRAVITY_TOOL_MATCHER, "hooks": [dict(handler)]}]
    return hook


def is_antigravity_hook(entry: object) -> bool:
    """Whether each handler of the named hook runs the memory hook."""
    if not isinstance(entry, dict) or not entry:
        return False
    if any(key not in ANTIGRAVITY_EVENTS for key in entry):
        return False
    handlers: list[object] = []
    for event in ANTIGRAVITY_FLAT_EVENTS:
        if event not in entry:
            continue
        items = entry[event]
        if not isinstance(items, list) or not items:
            return False
        handlers.extend(items)
    for event in ANTIGRAVITY_TOOL_EVENTS:
        if event not in entry:
            continue
        groups = entry[event]
        if not isinstance(groups, list) or not groups:
            return False
        for group in groups:
            if (
                not isinstance(group, dict)
                or not isinstance(group.get("hooks"), list)
                or not group["hooks"]
            ):
                return False
            handlers.extend(group["hooks"])
    return bool(handlers) and all(
        isinstance(h, dict)
        and isinstance(h.get("command"), str)
        and HOOK_COMMAND in h["command"]
        for h in handlers
    )


def antigravity_hook_text(path: Path, remove: bool) -> str | None:
    """Replace or remove the mem-construct hook. Keep the other named hooks."""
    doc = json_object(path)
    owned = is_antigravity_hook(doc.get(SERVER))
    if remove and not owned:
        return current_text(path)
    if SERVER in doc and not owned:
        raise ValueError(f"{path} has another {SERVER} hook.")

    if remove:
        del doc[SERVER]
    else:
        doc[SERVER] = antigravity_hook()
    return json_text(doc)


# The manifest marks the folder as a plugin. Its name is the folder name.
ANTIGRAVITY_MANIFEST = {"name": SERVER}


def antigravity_server_text(path: Path, root: Path, remove: bool) -> str | None:
    """Write the server of the plugin. It names the worktree, because the folder
    where Antigravity starts it is not documented."""
    entry: dict[str, object] = {
        "command": sys.executable,
        "args": ["-m", "mem_construct.cli", "--project", str(root), "mcp"],
        "env": {INSTALL_MARK: "managed"},
    }
    return server_text(path, remove, entry)


def manifest_text(path: Path, server: str | None, remove: bool) -> str | None:
    """Keep the manifest while the plugin has a server. Keep a manifest of another plugin."""
    doc = json_object(path)
    if doc and doc != ANTIGRAVITY_MANIFEST:
        if remove:
            return current_text(path)
        raise ValueError(f"{path} belongs to another plugin.")
    return json_text(ANTIGRAVITY_MANIFEST) if server is not None else None


def antigravity_integration(root: Path, remove: bool) -> dict[Path, str | None]:
    agent = AGENT_FILES["antigravity"]
    assert agent.manifest_file is not None
    hooks, server = root / agent.hook_file, root / agent.server_file
    manifest = root / agent.manifest_file
    config = antigravity_server_text(server, root, remove)
    return {
        hooks: antigravity_hook_text(hooks, remove),
        server: config,
        manifest: manifest_text(manifest, config, remove),
    }
