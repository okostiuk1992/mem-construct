"""The default state folder, and the move of the folder of earlier versions."""

import os
from pathlib import Path


def state_root() -> Path:
    return Path.home() / ".local/state/pebbletrail"


def legacy_state_root() -> Path:
    # Versions up to 0.1.0 kept the stores and the worker socket here.
    return Path.home() / ".local/state/project-memory"


def default_state_root() -> Path:
    """Return the default state folder. Move the folder of an earlier version into it once.

    A move keeps one copy of each store, so no process can write to a stale copy. A link
    at the earlier path sends earlier installs and running processes to the new folder.
    If the move fails, the stores stay where they are and this function returns that folder.
    """
    root, legacy = state_root(), legacy_state_root()
    if root.exists() or legacy.is_symlink() or not legacy.is_dir():
        return root
    try:
        os.rename(legacy, root)
    except OSError:
        # Another process moved the folder first, or the move failed.
        if not root.exists():
            return legacy
    try:
        legacy.symlink_to(root, target_is_directory=True)
    except OSError:
        # Another process made the link, or the link cannot be made. The stores moved.
        pass
    return root


def state_warnings() -> list[str]:
    """Report a folder of an earlier version that still holds stores beside the new one."""
    root, legacy = state_root(), legacy_state_root()
    if os.getenv("MEMORY_STATE") or not root.exists():
        return []
    if legacy.is_dir() and not legacy.is_symlink():
        return [
            f"{legacy} is the state folder of an earlier version, and pebbletrail uses "
            f"{root}. Move the store folders that you need from {legacy} into {root}."
        ]
    return []
