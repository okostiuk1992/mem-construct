"""Run the judge in the background for the memories or the modules of each project."""

import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypedDict

from mem_construct.agents.application.suggest_task_domains import (
    JudgeFailures,
    OpenStore,
    Proceed,
    judge_waiting_modules,
    revalidate_catalog_change,
)
from mem_construct.agents.application.apply_tidy_plan import apply_safe_items
from mem_construct.agents.application.keep_tidy_plan import (
    tidy_plan_due,
    unanswered_part,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import (
    CatalogChanged,
    CATALOG_QUIET_SECONDS,
)
from mem_construct.ui.infrastructure.projects import view_preferences
from mem_construct.ui.interface.requests import HTTPProblem
from mem_construct.agents.application.prepare_tidy_plan import prepare_tidy_plan
from mem_construct.workspace.infrastructure.settings import judge_agent_setting

# A background check of a project starts at most once in this time.
CHECK_RETRY_SECONDS = 60
# After a check that stopped early, the next one waits this long, so a broken judge is not
# asked each minute. A later catalog change ends the wait.
CHECK_ERROR_RETRY_SECONDS = 3600
# Why a check ended that the user stopped. It then waits as after an early stop.
CHECK_STOPPED = (
    "You stopped it. It starts again after "
    f"{CHECK_ERROR_RETRY_SECONDS // 60} minutes, or after the next catalog change."
)
# The same for a run of the user when no check in the background can follow it.
CHECK_STOPPED_BY_REQUEST = "You stopped it."
# The background plan of the catalog is old after this many new tasks. Each plan asks the
# judge, so one new task is no reason for a plan.
TIDY_NEW_TASKS = 20
CHECK_RUNS = "MemConstruct does this now. Try again later."
# What a store or its repository can report when the server opens and reads it.
STORE_ERRORS = (
    ValueError,
    sqlite3.Error,
    OSError,
    subprocess.CalledProcessError,
    RuntimeError,
)

# Runs the judge for one project, and returns why it stopped early, or None.
JudgeRun = Callable[[OpenStore, Proceed], str | None]
# Returns the seconds until a check can run, or None when nothing waits for one.
FindWait = Callable[[Store], float | None]


class BackgroundRun(TypedDict):
    # The seconds until the catalog counts as quiet, or 0.
    wait: float
    running: bool
    # Why the latest background check stopped early, or None.
    error: str | None
    # The progress of the judge in a running check. total is 0 before the judge starts.
    done: int
    total: int
    stopping: bool


@dataclass
class BackgroundCheck:
    """The background check of one project."""

    running: threading.Thread | None = None
    # The time.monotonic() value at the end of the latest check.
    ended: float | None = None
    # Why the latest check stopped early.
    error: str | None = None
    # The items that the judge finished in this run, and all items of the run.
    done: int = 0
    total: int = 0
    # The user asked the run to stop. It ends after the item that the judge reads now.
    stopping: bool = False
    # The run that the user asked for while another one ran, and why it ends after a stop.
    # It starts when the other run ends.
    following: tuple[JudgeRun, str] | None = None

    def describe_run(self, wait: float | None = None) -> BackgroundRun:
        """Describe the check for the page.

        A running check has no wait and no earlier error. An idle check has no progress.
        """
        if self.running is None:
            return BackgroundRun(
                wait=wait or 0,
                running=False,
                error=self.error,
                done=0,
                total=0,
                stopping=False,
            )
        return BackgroundRun(
            wait=0,
            running=True,
            error=None,
            done=self.done,
            total=self.total,
            stopping=self.stopping,
        )


class RequestedRun:
    """The run that a request of the user makes while it holds the check of a project."""

    def __init__(self, proceed: Proceed) -> None:
        self.proceed = proceed
        # Why the run ended early, or None.
        self.error: str | None = None


class BackgroundChecks:
    """The background checks of one kind, with at most one running check for each project.

    The page and each poll of the project list ask for a check, so it needs no open page
    while the menu bar app polls.
    """

    def __init__(
        self,
        store_opener: Callable[[str], OpenStore],
        find_wait: FindWait,
        judge: JudgeRun,
    ) -> None:
        self.store_opener = store_opener
        self.find_wait = find_wait
        self.judge = judge
        self.checks: dict[str, BackgroundCheck] = {}
        # Never open a store under this lock. A caller can hold the store lock.
        self.lock = threading.Lock()

    def latest_error(self, digest: str) -> str | None:
        with self.lock:
            check = self.checks.get(digest)
            return check.describe_run()["error"] if check else None

    def start(self, digest: str) -> BackgroundRun:
        """Start the check of a project when one is due."""
        with self.lock:
            check = self.checks.get(digest)
            if check is not None and check.running is not None:
                return check.describe_run()
        with self.store_opener(digest)(False) as store:
            wait = self.find_wait(store)
        return self.start_due(digest, wait)

    def start_due(self, digest: str, wait: float | None) -> BackgroundRun:
        """Start the check when the store reports no wait and no check ended recently."""
        with self.lock:
            check = self.checks.setdefault(digest, BackgroundCheck())
            if check.running is not None:
                return check.describe_run()
            now = time.monotonic()
            if wait is not None and wait > 0:
                changed = now - (CATALOG_QUIET_SECONDS - wait)
                if check.error and check.ended is not None and changed < check.ended:
                    # The user can save a module and then stop the run. The pause stays.
                    return check.describe_run()
                # The catalog changed after the latest check, so its early stop is over.
                check.ended, check.error = None, None
                return check.describe_run(wait)
            pause = CHECK_ERROR_RETRY_SECONDS if check.error else CHECK_RETRY_SECONDS
            recent = check.ended is not None and now - check.ended < pause
            if wait is None or recent:
                return check.describe_run()
            self._start_run(digest, check, self.judge, CHECK_STOPPED)
            return check.describe_run()

    def start_requested(
        self, digest: str, judge: JudgeRun, stopped: str
    ) -> BackgroundRun:
        """Start a run that the user asks for, without a wait. It follows a run that goes on.

        stopped is the error of a run that the user stops.
        """
        with self.lock:
            check = self.checks.setdefault(digest, BackgroundCheck())
            if check.running is None:
                self._start_run(digest, check, judge, stopped)
            else:
                check.following = judge, stopped
            return check.describe_run()

    def _start_run(
        self, digest: str, check: BackgroundCheck, judge: JudgeRun, stopped: str
    ) -> None:
        """Start the thread of a run. The caller holds the lock."""
        check.done, check.total, check.stopping = 0, 0, False
        check.running = threading.Thread(
            target=self._run, args=(digest, check, judge, stopped), daemon=True
        )
        check.running.start()

    def describe(self, digest: str) -> BackgroundRun:
        """Describe the check of a project without starting one."""
        with self.lock:
            return self.checks.get(digest, BackgroundCheck()).describe_run()

    @contextmanager
    def run_now(self, digest: str) -> Iterator[RequestedRun]:
        """Hold the check of a project for a run that a request of the user makes.

        A check in the background cannot start meanwhile. Two runs would ask the judge
        twice, and the later one would replace the result of the other.
        The run calls proceed as a check in the background does, and it sets error when
        it ends early. A run that ends is the latest check, so the next one waits as after
        a check in the background. A run that raises leaves the earlier end and error.
        """
        with self.lock:
            check = self.checks.setdefault(digest, BackgroundCheck())
            if check.running is not None:
                raise ValueError(CHECK_RUNS)
            check.done, check.total, check.stopping = 0, 0, False
            check.running = threading.current_thread()
        run = RequestedRun(self._count_progress(check))
        try:
            yield run
        except BaseException:
            with self.lock:
                check.running, check.stopping = None, False
            raise
        with self.lock:
            check.running, check.stopping = None, False
            check.ended, check.error = time.monotonic(), run.error

    def stop(self, digest: str) -> BackgroundRun:
        """Ask the running check of a project to stop after its current item."""
        with self.lock:
            # Only a project that asked for a check has one, so an unknown ID keeps nothing.
            check = self.checks.get(digest)
            if check is None:
                return BackgroundCheck().describe_run()
            check.stopping = check.running is not None
            check.following = None
            return check.describe_run()

    def end_pause(self, digest: str) -> None:
        """Forget the end and the error of the latest check, so the next one can start."""
        with self.lock:
            check = self.checks.get(digest)
            if check is not None and check.running is None:
                del self.checks[digest]

    def _count_progress(self, check: BackgroundCheck) -> Proceed:
        def proceed(done: int, total: int) -> bool:
            with self.lock:
                check.done, check.total = done, total
                return not check.stopping

        return proceed

    def _run(
        self, digest: str, check: BackgroundCheck, judge: JudgeRun, stopped: str
    ) -> None:
        error = None
        try:
            error = judge(self.store_opener(digest), self._count_progress(check))
        except HTTPProblem as exc:
            error = exc.message
        except STORE_ERRORS as exc:
            error = str(exc) or type(exc).__name__
        finally:
            with self.lock:
                # A stop during the last item left nothing to check.
                if check.stopping and error is None and check.done < check.total:
                    error = stopped
                check.running, check.ended, check.error = None, time.monotonic(), error
                check.stopping = False
                following, check.following = check.following, None
                if following:
                    self._start_run(digest, check, *following)


def judge_memories(open_store: OpenStore, proceed: Proceed) -> str | None:
    """Clear the catalog flag of each memory that a change cannot affect.

    If the project allows it, the judge then reads the affected memories.
    """
    with open_store(False) as store:
        preferences = view_preferences(store.folder, None)
    return revalidate_catalog_change(
        open_store,
        preferences["autoDomainCheck"] == "on",
        preferences.get("autoDomainApply") == "on",
        proceed,
    )


def allows_module_check(store: Store) -> bool:
    """Whether the user let the judge read the modules of the project in the background."""
    return view_preferences(store.folder, None).get("autoModuleCheck") == "on"


def module_check_wait(store: Store) -> float | None:
    return store.module_check_wait() if allows_module_check(store) else None


def judge_modules(open_store: OpenStore, proceed: Proceed) -> str | None:
    """Ask the judge about the modules while the project allows it."""
    with open_store(False):
        # An invalid setting ends the run with its reason, not each module in silence.
        judge = judge_agent_setting()

    def allowed(done: int, total: int) -> bool:
        # Each module sends source code. The user can turn the setting off or select
        # another judge during the run. The next run then starts with that judge.
        with open_store(False) as store:
            if not allows_module_check(store) or judge_agent_setting() != judge:
                return False
        return proceed(done, total)

    return judge_waiting_modules(open_store, allowed, JudgeFailures(), judge)


def allows_tidy_plan(store: Store) -> bool:
    """Whether the project lets the server prepare the plan of the catalog by itself."""
    return view_preferences(store.folder, None).get("autoTidyPlan") == "on"


def allows_tidy_apply(store: Store) -> bool:
    """Whether the project lets the server save the safe changes of its own plan."""
    allowed = view_preferences(store.folder, None).get("autoTidyApply") == "on"
    return allowed and allows_tidy_plan(store)


def tidy_plan_wait(store: Store) -> float | None:
    """Return the seconds until the plan of the catalog is due, or None when no plan waits.

    The project must allow the plan. It is due without an earlier plan, after a change
    of the catalog, and after TIDY_NEW_TASKS new tasks. It waits for a quiet catalog.
    """
    if not allows_tidy_plan(store) or not tidy_plan_due(store, TIDY_NEW_TASKS):
        return None
    wait = store.catalog_quiet_wait()
    # A wait of the catalog ends the pause of an earlier error, so report it first. The plan
    # takes the suggestions of the module check, so it then starts after that check.
    if wait == 0 and allows_module_check(store) and store.modules_to_judge():
        return None
    return wait


def prepare_plan(open_store: OpenStore, proceed: Proceed) -> str | None:
    """Prepare the plan of the catalog with the judge of the project. A plan has no steps to stop at.

    If the project allows it, the safe changes of the new plan are then saved.
    The plan sends no source code. Only the module check does, and the user can stop it.
    A part that the judge did not answer ends the run as a failure, so the next plan
    waits as after each failure of the judge.
    """
    with open_store(False):
        # The settings of the repository name the judge while its store is open.
        judge = judge_agent_setting()
    try:
        plan = prepare_tidy_plan(open_store, judge)
        with open_store(False) as store:
            # The user can turn a setting off while the judge reads.
            if allows_tidy_apply(store):
                apply_safe_items(store, plan["token"])
    except CatalogChanged:
        # A change of the catalog during the run is no failure of the judge. The plan
        # for the new catalog is due after the quiet time, without the pause of an error.
        return None
    return unanswered_part(plan)
