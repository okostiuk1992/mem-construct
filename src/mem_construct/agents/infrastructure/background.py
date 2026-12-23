"""Start a memc command that a hook does not wait for."""

import os
import subprocess
import sys
from collections.abc import Collection


def start_in_background(
    project: str, *arguments: str, without: Collection[str] = ()
) -> None:
    """Run a memc command for the project in a detached process without output.

    The process does not get the variables in without.
    """
    subprocess.Popen(
        [sys.executable, "-m", "mem_construct.cli", "--project", project, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env={k: v for k, v in os.environ.items() if k not in without},
    )
