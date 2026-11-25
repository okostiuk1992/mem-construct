"""Verify a record with a check command that the user chose to run."""

import shlex
import subprocess

from mem_construct.memory.application.store import Store


def run_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
) -> tuple[int, dict | None]:
    """Run a check in the worktree. If it passes, verify the record and keep the check.

    The command runs outside any store transaction. It inherits the terminal, so the
    user sees its output.
    """
    checked = subprocess.run(command, cwd=store.root)
    if checked.returncode:
        return checked.returncode, None
    return 0, accept_check(store, memory, command, example, expect)


def accept_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
) -> dict:
    """Verify a record after its check passed, and keep the check for recheck."""
    proof = f"Exit code 0 from {shlex.join(command)}"
    record = store.edit(memory, "verify", proof, example=example, expect=expect)
    store.save_check(memory, command)
    return record
