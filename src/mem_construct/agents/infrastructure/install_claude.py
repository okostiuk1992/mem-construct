"""Install the MCP server entry of Claude Code in .mcp.json.

server_text also writes the server of the Antigravity plugin.
"""

import sys
from pathlib import Path


from mem_construct.agents.infrastructure.install_common import (
    SERVER,
    MCP_ARGS,
    json_object,
    current_text,
    json_text,
)


# Claude Code may start the server without the parent environment. The marker names
# the .mcp.json entry that install owns. An empty MEMORY_STATE selects the default store.
INSTALL_MARK = "MEM_CONSTRUCT_INSTALL"


CLAUDE_SERVER_ENV = {"MEMORY_STATE": "${MEMORY_STATE:-}", INSTALL_MARK: "managed"}


def is_managed_server(entry: object) -> bool:
    env = entry.get("env") if isinstance(entry, dict) else None
    return isinstance(env, dict) and env.get(INSTALL_MARK) == "managed"


def claude_server_text(path: Path, remove: bool) -> str | None:
    entry: dict[str, object] = {
        "command": sys.executable,
        "args": MCP_ARGS,
        "env": dict(CLAUDE_SERVER_ENV),
    }
    return server_text(path, remove, entry)


def server_text(path: Path, remove: bool, entry: dict[str, object]) -> str | None:
    """Put the server entry in the mcpServers object of the file.

    Install owns only the entries with its marker. Another entry with the server name
    is a conflict on install. An entry without the marker stays on removal.
    """
    doc = json_object(path)
    servers = doc.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path} has an invalid mcpServers object.")

    owned = [name for name in (SERVER,) if is_managed_server(servers.get(name))]
    if remove and not owned:
        return current_text(path)
    if SERVER in servers and SERVER not in owned:
        raise ValueError(f"{path} has another {SERVER} MCP server.")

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
