"""The default state folder, and the move of the folders of earlier versions."""

import os
from pathlib import Path


def state_root() -> Path:
    return Path.home() / ".local/state/mem-construct"


def legacy_state_roots() -> tuple[Path, ...]:
    """Return the state folders of earlier versions, newest first."""
    state = Path.home() / ".local/state"
    # The package was named pebbletrail before mem-construct. Versions up to 0.1.0
    # used project-memory.
    return (state / "pebbletrail", state / "project-memory")


def legacy_folder() -> Path | None:
    """Return the newest earlier folder that holds stores, not a link to another one."""
    for legacy in legacy_state_roots():
        if legacy.is_dir() and not legacy.is_symlink():
            return legacy
    return None


def default_state_root(*, move: bool = True) -> Path:
    """Return the default state folder. Move the folder of an earlier version into it once.

    With move=False, return the folder that holds the stores now, and move nothing.

    A move keeps one copy of each store, so no process can write to a stale copy. A link
    at the earlier path sends earlier installs and running processes to the new folder.
    A link of an older version that points to the moved folder keeps working too.
    If the move fails, the stores stay where they are and this function returns that folder.
    """
    root = state_root()
    legacy = None if root.exists() else legacy_folder()
    if legacy is None:
        return root
    if not move:
        return legacy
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
    """Report each folder of an earlier version that still holds stores beside the new one."""
    root = state_root()
    if os.getenv("MEMORY_STATE") or not root.exists():
        return []
    return [
        f"{legacy} is the state folder of an earlier version, and mem-construct uses "
        f"{root}. Move the store folders that you need from {legacy} into {root}."
        for legacy in legacy_state_roots()
        if legacy.is_dir() and not legacy.is_symlink()
    ]
