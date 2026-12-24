"""Install the MCP server and the hooks of Codex in .codex/config.toml and .codex/hooks.json."""

import json
import sys
import tomllib
from pathlib import Path

import tomlkit

from mem_construct.agents.infrastructure.install_common import (
    AGENT_FILES,
    FORWARDED,
    BEGIN,
    END,
    SERVER,
    MCP_ARGS,
    json_object,
    current_text,
    marked_blocks,
    hook_object,
    owns_event,
    update_hooks,
    hook_text,
)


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


def has_codex_prompt_hook(root: Path) -> bool:
    """Whether a readable Codex file of this folder holds the prompt hook."""
    files = AGENT_FILES["codex"]
    for name, parse in (
        (files.hook_file, json.loads),
        (files.server_file, tomllib.loads),
    ):
        try:
            doc = parse((root / name).read_text())
        except (ValueError, OSError):
            # The other file can still hold the hook.
            continue
        if isinstance(doc, dict) and owns_event(doc, "UserPromptSubmit"):
            return True
    return False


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
