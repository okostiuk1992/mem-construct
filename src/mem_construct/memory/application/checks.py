"""Verify a record with a check command that the user chose to run."""

import shlex
import subprocess
from collections.abc import Mapping

from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import RecordChangedError
from mem_construct.workspace.infrastructure.project import non_portable_check_argument


def run_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
    *,
    expected_version: str | None = None,
    retire: Mapping[int, str] | None = None,
) -> tuple[int, dict | None]:
    """Run a check in the worktree. If it passes, verify the record and keep the check.

    The command runs outside any store transaction. It inherits the terminal, so the
    user sees its output.
    """
    captured_version = store.inspect(memory)["record_version"]
    if expected_version is not None and expected_version != captured_version:
        raise RecordChangedError(
            "The record changed. Review its current version before running the check."
        )
    offending = non_portable_check_argument(command, store.root)
    if offending is not None:
        raise ValueError(
            f"Use repository-relative paths in check commands, not {offending!r}."
        )
    checked = subprocess.run(command, cwd=store.root)
    if checked.returncode:
        return checked.returncode, None
    return 0, accept_check(
        store,
        memory,
        command,
        example,
        expect,
        expected_version=captured_version,
        retire=retire,
    )


def accept_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
    *,
    expected_version: str,
    retire: Mapping[int, str] | None = None,
) -> dict:
    """Verify a record after its check passed, and keep the check for recheck."""
    current = store.inspect(memory)
    if current["status"] == "active" and expect != "candidate":
        return store.save_active_check(
            memory,
            command,
            expected_version=expected_version,
        )
    proof = f"Exit code 0 from {shlex.join(command)}"
    record = store.edit(
        memory,
        "verify",
        proof,
        example=example,
        expect=expect,
        expected_version=expected_version,
        retire=retire,
    )
    store.save_check(memory, command)
    return record
