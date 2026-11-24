"""The default state folder."""

from pathlib import Path


def default_state_root() -> Path:
    """Return the folder that holds the stores and the worker socket."""
    return Path.home() / ".local/state/mem-construct"
