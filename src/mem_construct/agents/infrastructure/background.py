"""Start a memc command that a hook does not wait for."""

import subprocess
import sys


def start_in_background(project: str, *arguments: str) -> None:
    """Run a memc command for the project in a detached process without output."""
    subprocess.Popen(
        [sys.executable, "-m", "mem_construct.cli", "--project", project, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
