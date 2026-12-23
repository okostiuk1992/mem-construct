"""Verify a record with a check command that the user chose or allowed."""

import shlex
import subprocess
from collections.abc import Callable, Mapping

from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_approvals import AUTOMATIC_CHECK_SECONDS
from mem_construct.memory.domain.records import (
    AUTOMATIC_PROOF,
    RecordChangedError,
    ran_no_test,
)
from mem_construct.memory.infrastructure.check_process import run_saved_check
from mem_construct.workspace.infrastructure.project import (
    non_portable_check_argument,
)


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
    automatic: bool = False,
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
    if automatic:
        proof = AUTOMATIC_PROOF + proof
    record = store.edit(
        memory,
        "verify",
        proof,
        example=example,
        expect=expect,
        expected_version=expected_version,
        retire=retire,
        guard=store.require_automatic_candidate if automatic else None,
    )
    store.save_check(memory, command)
    return record


# uv and pnpm must not install packages or change a lock file without the user.
AUTOMATIC_CHECK_ENVIRONMENT = {
    "UV_NO_SYNC": "1",
    "npm_config_verify_deps_before_run": "false",
    "pnpm_config_verify_deps_before_run": "false",
}


def approve_checked_candidates(
    store: Store, task: str, refresh_settings: Callable[[], None]
) -> list[int]:
    """Run the allowed checks of a task, and approve each candidate whose check passes.

    A check counts only when it ran on the files of the commit. Uncommitted work can still
    change, so the candidates wait for a later stop. A check can take minutes, so each one
    reads the settings again before the approval.
    """
    approved: list[int] = []
    for record in store.automatic_candidates(task):
        memory, command, head = record["id"], record["proposed_check"], store.head()
        if store.repeats_active_memory(record["text"]):
            continue
        if not store.is_committed(head) or not store.claim_automatic_check(memory):
            break

        code: int | None = None
        try:
            code, output = run_saved_check(
                command,
                store.root,
                lambda _: None,
                timeout=AUTOMATIC_CHECK_SECONDS,
                environment=AUTOMATIC_CHECK_ENVIRONMENT,
            )
        except subprocess.TimeoutExpired:
            output = f"The check ran longer than {AUTOMATIC_CHECK_SECONDS} seconds."
        except OSError as exc:
            output = str(exc)
        if not store.is_committed(head):
            store.release_automatic_check(memory)
            break

        store.save_automatic_check(memory, code, output)
        refresh_settings()
        if code != 0 or ran_no_test(command, output):
            continue
        try:
            accept_check(
                store,
                memory,
                command,
                None,
                "candidate",
                expected_version=record["record_version"],
                retire={old["id"]: old["record_version"] for old in record["replaces"]},
                automatic=True,
            )
        except RecordChangedError:
            # The user or an agent changed the memory during the check, so it waits.
            continue
        approved.append(memory)
    return approved
