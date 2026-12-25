"""Serve a local web UI that manages the stores of the repositories on this machine.

The server binds to 127.0.0.1. Each session has a random token in the URL path, and
each request must carry it. The server refuses a request whose Host or Origin header
names another server. The server never runs the check of a record.
"""

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict

from mem_construct.workspace.infrastructure.project import (
    STORE_DIGEST,
)
from mem_construct.workspace.infrastructure.settings import (
    apply_settings,
)
from mem_construct.memory.application.store import (
    Store,
)

from mem_construct.memory.application.store_modules import maintenance_count
from mem_construct.agents.application.suggest_task_domains import (
    revalidate_catalog_change,
)
from mem_construct.ui.infrastructure.projects import (
    Project,
    WorkCounts,
    describe_project,
    view_preferences,
)
from mem_construct.ui.interface.handler import Handler
from mem_construct.ui.interface.agent_sessions import Companion
from mem_construct.ui.interface.requests import HTTPProblem
from mem_construct.ui.interface.pending import (
    CONFIRMATION_SECONDS,
    ConfirmationState,
    PendingDelete,
    PendingJudge,
    PendingRecordAssistance,
    PendingSummary,
    PendingSourceBatch,
    PendingTaskDelete,
    PendingTasksDelete,
    ProposalState,
)

CONFIRMATIONS_MAX = 64
# The oldest open review count that the project list shows.
OPEN_REVIEWS_SECONDS = 60
# A background catalog check of a project starts at most once in this time.
CATALOG_RETRY_SECONDS = 60
# After a check that stopped early, the next one waits this long, so a broken judge is not
# asked each minute. A later catalog change ends the wait.
CATALOG_ERROR_RETRY_SECONDS = 3600
# Why a check ended that the user stopped. It then waits as after an early stop.
CATALOG_STOPPED = (
    "You stopped it. It starts again after "
    f"{CATALOG_ERROR_RETRY_SECONDS // 60} minutes, or after the next catalog change."
)
# What a store or its repository can report when the server opens and reads it.
STORE_ERRORS = (
    ValueError,
    sqlite3.Error,
    OSError,
    subprocess.CalledProcessError,
    RuntimeError,
)
# The stdin watcher reads and drops at most this many bytes at a time.
STDIN_READ_SIZE = 4096


@dataclass
class CatalogCheck:
    """The background catalog check of one project."""

    running: threading.Thread | None = None
    # The time.monotonic() value at the end of the latest check.
    ended: float | None = None
    # Why the latest check stopped early.
    error: str | None = None
    # The memories that the judge finished in this run, and all memories of the run.
    done: int = 0
    total: int = 0
    # The user asked the run to stop. It ends after the memory that the judge reads now.
    stopping: bool = False

    def describe_run(self, wait: float | None = None) -> "CatalogRun":
        """Describe the check for the page.

        A running check has no wait and no earlier error. An idle check has no progress.
        """
        if self.running is None:
            return CatalogRun(
                wait=wait or 0,
                running=False,
                error=self.error,
                done=0,
                total=0,
                stopping=False,
            )
        return CatalogRun(
            wait=0,
            running=True,
            error=None,
            done=self.done,
            total=self.total,
            stopping=self.stopping,
        )


class CatalogRun(TypedDict):
    # The seconds until the catalog counts as quiet, or 0.
    wait: float
    running: bool
    # Why the latest background check stopped early, or None.
    error: str | None
    # The progress of the judge in a running check. total is 0 before the judge starts.
    done: int
    total: int
    stopping: bool


def count_work(store: Store, project: Project) -> WorkCounts:
    reviews = [r for r in store.overview_reviews() if r["review"] != "candidate"]
    # The version changes when a review changes, also when the count stays.
    version = json.dumps([[r["id"], r["review"], r["created"]] for r in reviews])
    return {
        "open_reviews": len(reviews),
        "open_reviews_version": hashlib.sha256(version.encode()).hexdigest()[:16],
        "unshared_aliases": len(store.local_aliases()),
        # Without a memory, a domain has nothing to select.
        "maintenance": maintenance_count(store.module_gaps())
        if project["records"]["active"]
        else 0,
        "automatic_domains": len(store.automatic_domain_changes()),
    }


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        state: Path,
        *,
        port: int = 0,
        benchmark_report: Path | None = None,
        quiet: bool = True,
    ) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.state = state
        self.token = secrets.token_urlsafe(32)
        self.companion = Companion(state, self.url())
        self.benchmark_report = benchmark_report
        self.quiet = quiet
        # Repository settings go into the process environment while a store is open.
        # One store is open at a time.
        self.store_lock = threading.Lock()
        self.pending_judges: dict[str, PendingJudge] = {}
        self.pending_deletions: dict[str, PendingDelete] = {}
        self.pending_task_deletions: dict[str, PendingTaskDelete] = {}
        self.pending_tasks_deletions: dict[str, PendingTasksDelete] = {}
        self.pending_sources: dict[str, PendingSourceBatch] = {}
        self.pending_summaries: dict[str, PendingSummary] = {}
        self.pending_record_assistance: dict[str, PendingRecordAssistance] = {}
        self.pending_lock = threading.Lock()
        # The work counts of each project: the store change and the count time they belong to.
        self.project_work_counts: dict[str, tuple[float, float, WorkCounts]] = {}
        self.catalog_checks: dict[str, CatalogCheck] = {}
        self.catalog_lock = threading.Lock()
        port = self.server_address[1]
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{host}" for host in self.hosts}

    def url(self, digest: str | None = None) -> str:
        page = f"http://127.0.0.1:{self.server_address[1]}/{self.token}/"
        return page + (f"#/{digest}/overview" if digest else "")

    def count_project_work(self, project: Project) -> None:
        """Set the work counts of a project: its open reviews, its unshared aliases,
        and its module names to change in the catalog.

        The open reviews are the memories in Needs attention. Each poll of the project
        list asks. The counts stay until the store changes, or until OPEN_REVIEWS_SECONDS
        pass, because a commit or a catalog edit writes no store.
        A failed count is not kept, so the next poll tries again.
        """
        digest, changed = project["digest"], project["changed"]
        with self.catalog_lock:
            check = self.catalog_checks.get(digest)
            project["catalog_check_error"] = (
                check.describe_run()["error"] if check else None
            )
        cached = self.project_work_counts.get(digest)
        now = time.monotonic()
        if cached and cached[0] == changed and now - cached[1] < OPEN_REVIEWS_SECONDS:
            project.update(cached[2])
            return
        try:
            with self.open_store(digest, vectors=False) as store:
                counts = count_work(store, project)
                # Keep the counts under the store lock. A promotion then cannot clear
                # the cache before older counts fill it.
                self.project_work_counts[digest] = (changed, now, counts)
                wait = store.catalog_check_wait()
            self.start_due_catalog_check(digest, wait)
        except HTTPProblem as exc:
            project["open_reviews_error"] = exc.message
            return
        except STORE_ERRORS as exc:
            project["open_reviews_error"] = str(exc) or type(exc).__name__
            return
        project.update(counts)

    def start_catalog_check(self, digest: str) -> CatalogRun:
        """Start the background catalog check of a project when one is due.

        The check clears the catalog flag of each memory that the change cannot affect.
        If the project allows it, the judge then reads the affected memories. The page
        and each poll of the project list ask, so the check needs no open page.
        """
        with self.catalog_lock:
            check = self.catalog_checks.get(digest)
            if check is not None and check.running is not None:
                return check.describe_run()
        with self.open_store(digest, vectors=False) as store:
            wait = store.catalog_check_wait()
        return self.start_due_catalog_check(digest, wait)

    def start_due_catalog_check(self, digest: str, wait: float | None) -> CatalogRun:
        """Start the check when the store reports no wait and no check ended recently."""
        with self.catalog_lock:
            check = self.catalog_checks.setdefault(digest, CatalogCheck())
            if check.running is not None:
                return check.describe_run()
            if wait is not None and wait > 0:
                # The catalog changed after the latest check, so its early stop is over.
                check.ended, check.error = None, None
                return check.describe_run(wait)
            pause = (
                CATALOG_ERROR_RETRY_SECONDS if check.error else CATALOG_RETRY_SECONDS
            )
            recent = check.ended is not None and time.monotonic() - check.ended < pause
            if wait is None or recent:
                return check.describe_run()
            check.done, check.total, check.stopping = 0, 0, False
            check.running = threading.Thread(
                target=self._check_catalog, args=(digest, check), daemon=True
            )
            check.running.start()
            return check.describe_run()

    def stop_catalog_check(self, digest: str) -> CatalogRun:
        """Ask the running check of a project to stop after its current memory."""
        with self.catalog_lock:
            # Only a project that asked for a check has one, so an unknown ID keeps nothing.
            check = self.catalog_checks.get(digest)
            if check is None:
                return CatalogCheck().describe_run()
            check.stopping = check.running is not None
            return check.describe_run()

    def _check_catalog(self, digest: str, check: CatalogCheck) -> None:
        def proceed(done: int, total: int) -> bool:
            with self.catalog_lock:
                check.done, check.total = done, total
                return not check.stopping

        error = None
        try:
            with self.open_store(digest, vectors=False) as store:
                preferences = view_preferences(store.folder, None)
            error = revalidate_catalog_change(
                lambda vectors: self.open_store(digest, vectors=vectors),
                preferences.get("autoDomainCheck") == "on",
                preferences.get("autoDomainApply") == "on",
                proceed,
            )
        except HTTPProblem as exc:
            error = exc.message
        except STORE_ERRORS as exc:
            error = str(exc) or type(exc).__name__
        finally:
            with self.catalog_lock:
                # A stop during the last memory left nothing to check.
                if check.stopping and error is None and check.done < check.total:
                    error = CATALOG_STOPPED
                check.running, check.ended, check.error = None, time.monotonic(), error
                check.stopping = False

    @contextmanager
    def changed_catalog(self, digest: str) -> Iterator[Store]:
        """Open a store to change its catalog file."""
        with self.open_store(digest, vectors=False) as store:
            yield store
            # The change writes no store, so the cached counts are old. Clear them under
            # the store lock, so an older count cannot return.
            self.project_work_counts.pop(digest, None)

    @contextmanager
    def open_store(self, digest: str, *, vectors: bool) -> Iterator[Store]:
        """Open the store of a project with the settings of its repository."""
        if not STORE_DIGEST.fullmatch(digest) or not (self.state / digest).is_dir():
            raise HTTPProblem(HTTPStatus.NOT_FOUND, "This project does not exist.")

        project = describe_project(self.state / digest)
        if not project["available"] or project["root"] is None:
            raise HTTPProblem(
                HTTPStatus.CONFLICT, project["problem"] or "Not available."
            )

        root = Path(project["root"])
        with self.store_lock:
            applied = apply_settings(root, self.state)
            try:
                store = Store(root, self.state, vectors=vectors)
                try:
                    if store.folder.name != digest:
                        raise HTTPProblem(
                            HTTPStatus.CONFLICT,
                            f"The repository at {root} uses another store now.",
                        )
                    yield store
                finally:
                    store.close()
            finally:
                for key in applied:
                    os.environ.pop(key, None)

    def _keep_confirmation(
        self, confirmations: dict[str, ConfirmationState], pending: ConfirmationState
    ) -> str:
        token = secrets.token_urlsafe(24)
        with self.pending_lock:
            now = time.monotonic()
            for key in [
                key for key, item in confirmations.items() if item["expires"] < now
            ]:
                del confirmations[key]
            while len(confirmations) >= CONFIRMATIONS_MAX:
                del confirmations[next(iter(confirmations))]
            confirmations[token] = pending
        return token

    def confirm_judge_later(
        self,
        digest: str,
        memory: int,
    ) -> str:
        """Return a one-time confirmation for a judge run that the user sees now."""
        return self._keep_confirmation(
            self.pending_judges,
            PendingJudge(
                digest=digest,
                memory=memory,
                expires=time.monotonic() + CONFIRMATION_SECONDS,
            ),
        )

    def confirm_deletion_later(
        self, digest: str, memory: int, version: str, effects_version: str
    ) -> str:
        """Bind a separate deletion confirmation to the displayed record and effects."""
        return self._keep_confirmation(
            self.pending_deletions,
            PendingDelete(
                digest=digest,
                memory=memory,
                record_version=version,
                effects_version=effects_version,
                expires=time.monotonic() + CONFIRMATION_SECONDS,
            ),
        )

    def take_deletion_confirmation(self, token: object) -> PendingDelete:
        with self.pending_lock:
            pending = (
                self.pending_deletions.pop(token, None)
                if isinstance(token, str)
                else None
            )
        if pending is None or pending["expires"] < time.monotonic():
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Preview the deletion again. A confirmation permits one deletion attempt.",
            )
        return pending

    def take_judge_confirmation(
        self,
        confirmation: object,
        digest: str,
        memory: int,
    ) -> None:
        with self.pending_lock:
            found = (
                self.pending_judges.pop(confirmation, None)
                if isinstance(confirmation, str)
                else None
            )
        if (
            found is None
            or found["expires"] < time.monotonic()
            or (found["digest"], found["memory"]) != (digest, memory)
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Confirm the judge run again. Each confirmation applies to one run for one record.",
            )

    def _keep_proposal(
        self,
        proposals: dict[str, ProposalState],
        pending: ProposalState,
        capacity_message: str,
    ) -> str:
        token = secrets.token_urlsafe(24)
        with self.pending_lock:
            now = time.monotonic()
            expired = [
                key
                for key, item in proposals.items()
                if item["expires"] < now and not item["busy"]
            ]
            for key in expired:
                del proposals[key]
            if len(proposals) >= CONFIRMATIONS_MAX:
                raise HTTPProblem(HTTPStatus.CONFLICT, capacity_message)
            proposals[token] = pending
        return token

    @contextmanager
    def _claim_proposal(
        self,
        proposals: dict[str, ProposalState],
        token: object,
        matches: Callable[[ProposalState], bool],
        invalid_message: str,
        busy_message: str,
    ) -> Iterator[ProposalState]:
        with self.pending_lock:
            pending = proposals.get(token) if isinstance(token, str) else None
            if pending is None or not matches(pending):
                raise HTTPProblem(
                    HTTPStatus.FORBIDDEN,
                    invalid_message,
                    code="proposal_expired",
                    recover="regenerate",
                )
            if pending["busy"]:
                raise HTTPProblem(HTTPStatus.CONFLICT, busy_message)
            if pending["expires"] < time.monotonic():
                raise HTTPProblem(
                    HTTPStatus.FORBIDDEN,
                    invalid_message,
                    code="proposal_expired",
                    recover="regenerate",
                )
            pending["busy"] = True
        try:
            yield pending
        finally:
            with self.pending_lock:
                pending["busy"] = False

    def keep_summary_preview(self, pending: PendingSummary) -> str:
        return self._keep_proposal(
            self.pending_summaries,
            pending,
            "Too many summary proposals are open. Try again later.",
        )

    @contextmanager
    def claim_summary(
        self, token: object, digest: str, task: str
    ) -> Iterator[PendingSummary]:
        with self._claim_proposal(
            self.pending_summaries,
            token,
            lambda pending: (pending["digest"], pending["task"]) == (digest, task),
            "Generate a new summary proposal for this task.",
            "This summary request is still running.",
        ) as pending:
            yield pending

    def keep_source_batch(self, pending: PendingSourceBatch) -> str:
        return self._keep_proposal(
            self.pending_sources,
            pending,
            "Too many source reviews are open. Try again later.",
        )

    @contextmanager
    def claim_source_batch(
        self, token: object, digest: str
    ) -> Iterator[PendingSourceBatch]:
        with self._claim_proposal(
            self.pending_sources,
            token,
            lambda pending: pending["digest"] == digest,
            "Prepare another source review for this project.",
            "This source review is still running.",
        ) as pending:
            yield pending

    def keep_record_preview(self, pending: PendingRecordAssistance) -> str:
        return self._keep_proposal(
            self.pending_record_assistance,
            pending,
            "Too many record proposals are open. Try again later.",
        )

    @contextmanager
    def claim_record_assistance(
        self, token: object, digest: str, memory: int
    ) -> Iterator[PendingRecordAssistance]:
        with self._claim_proposal(
            self.pending_record_assistance,
            token,
            lambda pending: (pending["digest"], pending["memory"]) == (digest, memory),
            "Request a new judge proposal for this record.",
            "This record request is still running.",
        ) as pending:
            yield pending


def stop_at_end_of_stdin(server: UIServer, failed: threading.Event) -> None:
    """Stop the server at the end of stdin.

    The parent holds the write end of the stdin pipe. When the parent exits, the kernel
    closes that end, also after a crash. Then the read gets the end of the input.

    An unbuffered read holds no lock of sys.stdin, so the interpreter can exit while
    the read waits. A read error also stops the server. The thread reports its
    traceback, and serve returns status 1.
    """
    try:
        while os.read(0, STDIN_READ_SIZE):
            pass
    except OSError:
        failed.set()
        raise
    finally:
        server.shutdown()


def serve(
    state: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
    benchmark_report: Path | None = None,
    digest: str | None = None,
    stop_with_stdin: bool = False,
) -> int:
    """Serve the UI until the user stops it with Ctrl+C, or until stdin closes.

    Return the exit status: 1 after a read error of stdin, otherwise 0.
    """
    server = UIServer(state, port=port, benchmark_report=benchmark_report)
    # A shutdown() before serve_forever() makes it return at once.
    stdin_failed = threading.Event()
    if stop_with_stdin:
        threading.Thread(
            target=stop_at_end_of_stdin, args=(server, stdin_failed), daemon=True
        ).start()
    url = server.url(digest)
    # The menu bar app in macos/MemConstructTray.swift reads the address from this line.
    print(f"MemConstruct UI: {url}", flush=True)
    print("The address holds the session token. Press Ctrl+C to stop.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        with server.companion.running():
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 1 if stdin_failed.is_set() else 0
