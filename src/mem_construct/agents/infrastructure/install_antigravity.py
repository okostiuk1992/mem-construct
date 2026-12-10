"""Install the prompt hook and the stop hook of Antigravity in .agents/hooks.json.

Antigravity names each hook at the top level of the file. Install owns the hook
named mem-construct when each of its commands runs the memory hook.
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


# PreInvocation runs before each model call. The hook answers only the first call of a turn.
ANTIGRAVITY_EVENTS = ("PreInvocation", "Stop")


def antigravity_hook() -> dict[str, object]:
    command = [sys.executable, "-m", "mem_construct.cli", "hook"]
    handler = {
        "type": "command",
        "command": shlex.join([*command, *AGENT_FILES["antigravity"].hook_args]),
        "timeout": 15,
    }
    return {event: [dict(handler)] for event in ANTIGRAVITY_EVENTS}


def is_antigravity_hook(entry: object) -> bool:
    """Whether each handler of the named hook runs the memory hook."""
    if not isinstance(entry, dict):
        return False
    handlers = [h for event in ANTIGRAVITY_EVENTS for h in entry.get(event) or []]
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
