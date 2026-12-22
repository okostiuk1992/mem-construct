"""Run the stale checks of a project in the background, and keep the progress for the page.

A run starts when the user confirms the listed commands, or when the project preference
autoStaleChecks is on. Only commands that memc check saved run.
"""

import fcntl
import os
import sqlite3
import subprocess
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from http import HTTPStatus
from pathlib import Path
from typing import IO, TypedDict

from mem_construct.memory.application.store import Store
from mem_construct.memory.infrastructure.check_process import (
    UnattendedRun,
    run_saved_check,
)
from mem_construct.memory.interface.review import (
    CheckCommand,
    CheckPlan,
    plan_stale_checks,
)
from mem_construct.ui.infrastructure.projects import view_preferences
from mem_construct.ui.interface.requests import HTTPProblem
from mem_construct.workspace.infrastructure.project import git

# A check that hangs must not block the later checks.
CHECK_TIMEOUT_SECONDS = 900
# The longest wait for the active check when the server stops.
STOP_SECONDS = 5
# The file in the store folder that locks a run and holds the commits that had an automatic run.
RUN_LOCK_FILE = "check-run.lock"


class CheckRun(TypedDict):
    running: bool
    automatic: bool
    commands: int
    finished: int
    passed: int
    failed: int
    # Commands without a result, and the reason of a run that stopped early.
    problems: list[str]


def has_changes(root: Path) -> bool:
    """Whether tracked files differ from the commit."""
    # An index refresh here could block a Git command of the user.
    return bool(
        git(
            root,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "--untracked-files=no",
        )
    )


def require_reviewed_source(root: Path, head: str, *, automatic: bool) -> None:
    """Refuse a source that differs from the commit of the plan."""
    if git(root, "rev-parse", "HEAD") != head:
        raise ValueError("The commit changed during the run, so it stopped.")
    if automatic and has_changes(root):
        raise ValueError(
            "Tracked files changed during the automatic run, so it stopped."
        )


def automatic_heads(folder: Path) -> list[str]:
    """Read the commits that had an automatic run."""
    try:
        return (folder / RUN_LOCK_FILE).read_text().splitlines()
    except FileNotFoundError:
        return []


def new_run(*, automatic: bool, commands: int) -> CheckRun:
    return CheckRun(
        running=commands > 0,
        automatic=automatic,
        commands=commands,
        finished=0,
        passed=0,
        failed=0,
        problems=[],
    )


class CheckRuns:
    def __init__(
        self,
        open_store: Callable[[str], AbstractContextManager[Store]],
        store_lock: threading.Lock,
    ) -> None:
        self._open_store = open_store
        self._store_lock = store_lock
        # A signal can interrupt stop() on the same thread and call it again.
        self._lock = threading.RLock()
        self._runs: dict[str, CheckRun] = {}
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None

    def progress(self, digest: str) -> CheckRun | None:
        with self._lock:
            run = self._runs.get(digest)
            return CheckRun(**{**run, "problems": [*run["problems"]]}) if run else None

    def start(self, digest: str, version: str) -> CheckRun | None:
        """Run the stale checks that the user confirmed. A changed list needs a new confirmation."""
        with self._open_store(digest) as store:
            plan, root, folder = plan_stale_checks(store), store.root, store.folder
        if plan["version"] != version or not plan["commands"]:
            raise HTTPProblem(
                HTTPStatus.CONFLICT,
                "The stale checks changed. Reload the page and review the commands again.",
            )
        if not self._begin(digest, plan, root, folder, automatic=False):
            raise HTTPProblem(
                HTTPStatus.CONFLICT, "Other checks run now. Try again when they end."
            )
        return self.progress(digest)

    def start_automatic(self, digest: str, store: Store) -> None:
        """Start a run when the preference is on, the worktree is clean, and the commit is new.

        A check whose latest run failed waits for the user, so it does not fail again and again.
        A problem goes to the run of the project, so it does not hide the work counts.
        """
        try:
            if view_preferences(store.folder, None).get("autoStaleChecks") != "on":
                return
            if store.head() in automatic_heads(store.folder) or has_changes(store.root):
                return
            plan = plan_stale_checks(store, skip_failed=True)
            self._begin(digest, plan, store.root, store.folder, automatic=True)
        except (
            ValueError,
            sqlite3.Error,
            OSError,
            subprocess.CalledProcessError,
            RuntimeError,
        ) as exc:
            with self._lock:
                current = self._runs.get(digest)
                if current is None or not current["running"]:
                    run = new_run(automatic=True, commands=0)
                    run["problems"].append(f"The automatic run did not start: {exc}")
                    self._runs[digest] = run

    def stop(self) -> None:
        """End the active check and its processes before the server exits."""
        self._stopping.set()
        # A run that begins now either sees the stop, or has started its thread.
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(STOP_SECONDS)

    def _begin(
        self,
        digest: str,
        plan: CheckPlan,
        root: Path,
        folder: Path,
        *,
        automatic: bool,
    ) -> bool:
        """Start the thread of a run. Only one run is active, so checks do not compete.

        The menu bar app and memc ui can both serve a project. The file lock lets only one
        of them run its checks, and the file keeps the commits that had an automatic run.
        """
        # An empty plan runs nothing, so it does not use the automatic run of the commit.
        if not plan["commands"]:
            return False
        with self._lock:
            if self._stopping.is_set() or any(
                run["running"] for run in self._runs.values()
            ):
                return False
            lock = (folder / RUN_LOCK_FILE).open("a+")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if automatic and plan["head"] in automatic_heads(folder):
                    lock.close()
                    return False
            except BlockingIOError:
                lock.close()
                return False
            except BaseException:
                lock.close()
                raise
            run = new_run(automatic=automatic, commands=len(plan["commands"]))
            thread = threading.Thread(
                target=self._run, args=(digest, plan, root, run, lock), daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                lock.close()
                raise
            # The new thread waits for this lock before it changes the run.
            self._runs[digest] = run
            self._thread = thread
        return True

    def _run(
        self,
        digest: str,
        plan: CheckPlan,
        root: Path,
        run: CheckRun,
        lock: IO[str],
    ) -> None:
        try:
            # An open store puts the settings of its repository into the environment.
            with self._store_lock:
                environment = dict(os.environ)
            unattended = UnattendedRun(
                environment, CHECK_TIMEOUT_SECONDS, self._stopping
            )
            recorded = not run["automatic"]
            for item in plan["commands"]:
                result = None
                kept: list[int] = []
                problems: list[str] = []
                memories = self._runnable_memories(digest, plan, item, run)
                skipped = [f"#{m}" for m in item["memories"] if m not in memories]
                if skipped:
                    problems.append(
                        f"The check did not run for {', '.join(skipped)}, "
                        "because the memory or its check changed during the run."
                    )
                if not memories:
                    with self._lock:
                        run["finished"] += 1
                        run["problems"].extend(problems)
                    continue
                if not recorded:
                    # A run that stops before its first command leaves the commit for a later run.
                    lock.write(plan["head"] + "\n")
                    lock.flush()
                    recorded = True
                try:
                    result = run_saved_check(
                        item["command"], root, lambda _: None, unattended=unattended
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    # The check gave no result, so the store keeps the earlier one.
                    problems.append(f"{item['command'][0]} gave no result: {exc}")
                if result is not None:
                    kept = self._save(
                        digest, plan, memories, item["command"], result, run
                    )
                changed = [f"#{m}" for m in memories if m not in kept]
                if result is not None and changed:
                    problems.append(
                        f"The result was not saved for {', '.join(changed)}, "
                        "because the memory changed during the run."
                    )
                with self._lock:
                    run["finished"] += 1
                    run["problems"].extend(problems)
                    if result is not None and kept:
                        run["passed" if result[0] == 0 else "failed"] += 1
        except (
            HTTPProblem,
            ValueError,
            sqlite3.Error,
            OSError,
            subprocess.CalledProcessError,
            RuntimeError,
        ) as exc:
            # No request waits for the thread, so the page shows the reason.
            with self._lock:
                run["problems"].append(
                    exc.message
                    if isinstance(exc, HTTPProblem)
                    else str(exc) or type(exc).__name__
                )
        finally:
            lock.close()
            with self._lock:
                run["running"] = False

    def _runnable_memories(
        self, digest: str, plan: CheckPlan, item: CheckCommand, run: CheckRun
    ) -> list[int]:
        """Return the memories whose check still needs the command of the plan.

        An earlier command takes minutes. The user can edit, remove, or run a later check then.
        """
        with self._open_store(digest) as store:
            current = plan_stale_checks(store, skip_failed=run["automatic"])
            # An earlier command or the user can change the source.
            require_reviewed_source(
                store.root, plan["head"], automatic=run["automatic"]
            )
        eligible = {
            memory
            for command in current["commands"]
            if command["command"] == item["command"]
            for memory in command["memories"]
        }
        versions = current["record_versions"]
        return [
            memory
            for memory in item["memories"]
            if memory in eligible
            and versions[memory] == plan["record_versions"][memory]
        ]

    def _save(
        self,
        digest: str,
        plan: CheckPlan,
        memories: list[int],
        command: list[str],
        result: tuple[int, str],
        run: CheckRun,
    ) -> list[int]:
        """Keep a result only for the commit that the check read. Return the updated memories."""
        with self._open_store(digest) as store:
            require_reviewed_source(
                store.root, plan["head"], automatic=run["automatic"]
            )
            code, output = result
            return [
                memory
                for memory in memories
                if store.record_recheck(
                    memory,
                    command,
                    plan["record_versions"][memory],
                    exit_code=code,
                    output=output,
                    revision=plan["head"],
                )
            ]
