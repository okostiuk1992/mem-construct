"""Keep the summaries, the milestones, the assessment context, and the code snapshots of tasks."""

import json
import math
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import cast

from mem_construct.memory.domain.records import SharedRecord, check_shared_record
from mem_construct.memory.domain.sharing import privacy_findings
from mem_construct.memory.domain.tasks import (
    AssessmentContext,
    AutomaticSummary,
    SummaryDraft,
    SummaryDraftStatus,
    TASK_SUMMARY_MAX_CHARS,
    TASK_COVERED_TURN_MAX_CHARS,
    Milestone,
    TaskSummary,
    TaskSummaryContent,
    SummaryChangedError,
)
from mem_construct.workspace.infrastructure.project import (
    code_snapshot,
    git,
    git_common_dir,
    worktree_content,
)
from mem_construct.memory.application.store_reports import ReportStore


# A push can request one more assessment after the summary and domains.
SUMMARY_DRAFT_ATTEMPTS = 2
CAPTURE_WARNING = "Automatic memory extraction failed. Review the evidence before submitting a memory."
SUMMARY_DRAFT_TIMEOUT_SECONDS = SUMMARY_DRAFT_ATTEMPTS * 1200 + 900
SUMMARY_DRAFT_STOPPED = (
    "The draft run stopped without a result. Push again or use Update summary."
)


class SummaryStore(ReportStore):
    def task_summary(self, task: str) -> TaskSummary | None:
        row = self.db.execute(
            "SELECT * FROM task_summaries WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return None
        return self._summary_from_row(row)

    @staticmethod
    def _summary_from_row(row: sqlite3.Row) -> TaskSummary:
        return cast(
            TaskSummary,
            {
                **json.loads(row["content"]),
                "revision": row["revision"],
                "covered_turn": row["covered_turn"],
            },
        )

    def _task_head(self, task: str) -> str | None:
        """Return HEAD of the task worktree, or None when Git cannot read it."""
        try:
            return git(self._task_worktree(task), "rev-parse", "HEAD")
        except (OSError, subprocess.CalledProcessError):
            return None

    def update_task_summary(
        self,
        task: str,
        summary: TaskSummaryContent,
        covered_turn: str | None = None,
        *,
        expected_revision: int | None = None,
    ) -> TaskSummary:
        """Replace the task summary without creating a retrieval record."""
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("Supply a nonnegative expected summary revision.")
        head = self._task_head(task)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._write_task_summary(
                task, summary, covered_turn, expected_revision, head
            )

    def _write_task_summary(
        self,
        task: str,
        summary: TaskSummaryContent,
        covered_turn: str | None,
        expected_revision: int | None,
        head: str | None,
    ) -> TaskSummary:
        """Validate and save the summary inside the caller's transaction."""
        text_fields = ("title", "goal", "current_state")
        list_fields = ("decisions", "changes", "validation", "remaining")
        if set(summary) != {*text_fields, *list_fields}:
            raise ValueError("Supply all task summary fields.")
        for key in text_fields:
            value = summary[key]  # type: ignore[literal-required]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Supply nonempty text for {key}.")
        for key in list_fields:
            value = summary[key]  # type: ignore[literal-required]
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise ValueError(f"Supply a list of nonempty strings for {key}.")
        if covered_turn is not None and (
            not isinstance(covered_turn, str) or not covered_turn.strip()
        ):
            raise ValueError("Supply a nonempty covered turn identifier.")
        if covered_turn is not None and len(covered_turn) > TASK_COVERED_TURN_MAX_CHARS:
            raise ValueError(
                f"Limit the covered turn identifier to {TASK_COVERED_TURN_MAX_CHARS} characters."
            )
        content = json.dumps(summary, sort_keys=True)
        if not self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone():
            raise ValueError(f"Task {task} does not exist.")
        previous = self.task_summary(task)
        revision = previous["revision"] if previous else 0
        if expected_revision is not None and expected_revision != revision:
            raise SummaryChangedError(
                "The task summary changed. Generate a new summary proposal."
            )
        unchanged = (
            previous is not None
            and all(previous.get(key) == value for key, value in summary.items())
            and previous["covered_turn"] == covered_turn
        )
        if previous:
            next_revision = revision + int(not unchanged)
        else:
            # An undo can remove the first summary. Its revision never names another one.
            removed = self.db.execute(
                "SELECT revision FROM automatic_summaries WHERE task=?", (task,)
            ).fetchone()
            next_revision = 1 + (abs(removed["revision"]) if removed else 0)
        serialized = json.dumps(
            {**summary, "revision": next_revision, "covered_turn": covered_turn},
            sort_keys=True,
            ensure_ascii=False,
        )
        if len(serialized) > TASK_SUMMARY_MAX_CHARS:
            raise ValueError(
                f"Limit the serialized task summary to {TASK_SUMMARY_MAX_CHARS} characters."
            )
        saved = self.db.execute(
            """INSERT INTO task_summaries(task,revision,content,covered_turn)
            VALUES(?,?,?,?) ON CONFLICT(task)
            DO UPDATE SET revision=task_summaries.revision+1, content=excluded.content,
            covered_turn=excluded.covered_turn
            WHERE task_summaries.content!=excluded.content
            OR task_summaries.covered_turn IS NOT excluded.covered_turn""",
            (task, next_revision, content, covered_turn),
        )
        # A new revision gets the current HEAD. Without one, it gets no stale HEAD.
        if saved.rowcount:
            self.db.execute("DELETE FROM summary_heads WHERE task=?", (task,))
            if head is not None:
                self.db.execute("INSERT INTO summary_heads VALUES(?,?)", (task, head))
        result = self.task_summary(task)
        assert result is not None
        return result

    def _task_worktree(self, task: str) -> Path:
        row = self.db.execute(
            "SELECT root FROM task_worktrees WHERE task=?", (task,)
        ).fetchone()
        return Path(row["root"]) if row else self.root

    def _validate_worktree(self, root: Path) -> None:
        if not root.is_absolute() or git_common_dir(root) != git_common_dir(self.root):
            raise ValueError("The assessment worktree belongs to another repository.")

    def assessment_context(self, task: str) -> AssessmentContext:
        summary = self.task_summary(task)
        root = self._task_worktree(task)
        self._validate_worktree(root)
        review = self.db.execute(
            # Only separate legacy reviews assess a pinned turn. Live tasks assess current edits.
            """SELECT turn_revision,commit_hash FROM change_reviews
            WHERE task=? AND source_task IS NOT task""",
            (task,),
        ).fetchone()
        if review:
            turn = review["turn_revision"]
        else:
            turn = self.db.execute(
                "SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?", (task,)
            ).fetchone()[0]
        if review and review["commit_hash"]:
            tree = git(root, "rev-parse", f"{review['commit_hash']}^{{tree}}")
            snapshot = f"tree:{tree}"
        elif review:
            snapshot = f"tree:{worktree_content(root).tree}"
        else:
            snapshot = code_snapshot(root)
        return AssessmentContext(
            summary_revision=summary["revision"] if summary else 0,
            code_snapshot=snapshot,
            turn_revision=turn,
        )

    def _evidence_turn(self, task: str) -> str | None:
        """Use the pinned review turn or the latest turn of an ordinary task."""
        row = self.db.execute(
            """SELECT h.turn FROM tasks t
            LEFT JOIN change_reviews r ON r.task=t.id
            JOIN host_turns h ON h.task=coalesce(r.source_task,t.id)
            AND (r.source_task IS NULL OR h.rowid=r.turn_revision)
            WHERE t.id=? ORDER BY h.rowid DESC LIMIT 1""",
            (task,),
        ).fetchone()
        return row[0] if row else None

    def summary_draft_stale(
        self, task: str, base_revision: int, covered_turn: str | None
    ) -> bool:
        current = self.task_summary(task)
        turn = self._evidence_turn(task)
        return base_revision != (current["revision"] if current else 0) or (
            turn is not None and turn != covered_turn
        )

    def claim_summary_draft(
        self, task: str, *, push_from: str | None = None, push_head: str | None = None
    ) -> float | None:
        """Consume a push and replace any older run. Manual runs wait for active runs."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.has_task(task):
                raise ValueError(f"Task {task} does not exist.")
            now = time.time()
            previous = self.db.execute(
                "SELECT started,status FROM summary_drafts WHERE task=?", (task,)
            ).fetchone()
            if push_from is not None:
                if self.pushed_review(push_from) != task:
                    return None
                self.db.execute("DELETE FROM summary_pushes WHERE task=?", (push_from,))
            elif previous and previous["status"] == "running":
                if previous["started"] > now - SUMMARY_DRAFT_TIMEOUT_SECONDS:
                    return None

            # Two starts can share a clock tick. Each run needs a distinct ID.
            if previous and now <= previous["started"]:
                now = math.nextafter(previous["started"], math.inf)
            self.db.execute(
                """INSERT OR REPLACE INTO summary_drafts(task,status,started,push_head)
                VALUES(?,'running',?,?)""",
                (task, now, push_head if push_from else None),
            )
        return now

    def push_range(self, task: str, run: float) -> tuple[str, str] | None:
        row = self.db.execute(
            """SELECT h.head,d.push_head FROM summary_drafts d
            JOIN task_heads h USING(task) WHERE d.task=? AND d.started=?
            AND d.status='running' AND d.push_head IS NOT NULL""",
            (task, run),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def _save_push_candidate(
        self, task: str, head: str, candidate: SharedRecord
    ) -> None:
        check_shared_record(candidate)
        if privacy_findings(candidate):
            raise ValueError("The proposed memory contains private information.")

        def normalized(text: str) -> str:
            return " ".join(text.casefold().split()).rstrip(".")

        claim = normalized(candidate["text"])
        if any(
            normalized(row[0]) == claim
            for row in self.db.execute("SELECT text FROM memories")
        ):
            return
        if candidate["scopes"] == ["unknown"]:
            candidate = {
                **candidate,
                "scopes": self._claim_domains(candidate["text"], candidate["example"]),
            }
        memory = self._insert_shared_candidate(candidate, head, task)
        self.db.execute("INSERT INTO push_candidates(memory) VALUES(?)", (memory,))

    def summary_draft_running(self, task: str, run: float) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM summary_drafts WHERE task=? AND started=? AND status='running'",
                (task, run),
            ).fetchone()
            is not None
        )

    def save_summary_draft(
        self,
        task: str,
        run: float,
        proposal: TaskSummaryContent,
        base_revision: int,
        covered_turn: str | None,
        candidate: SharedRecord | None = None,
        capture_error: str | None = None,
    ) -> None:
        """Save the result of a run as the task summary, unless the task changed.

        A later run replaces the row, so the result of an older run is dropped.
        """
        head = self._task_head(task)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            saved = self.db.execute(
                """UPDATE summary_drafts SET status='ready',error=?,proposal=?,base_revision=?,
                covered_turn=? WHERE task=? AND started=? AND status='running' RETURNING *""",
                (
                    capture_error,
                    json.dumps(proposal, ensure_ascii=False),
                    base_revision,
                    covered_turn,
                    task,
                    run,
                ),
            ).fetchone()
            if saved is None or not self._apply_summary_draft(saved, head):
                return
            if candidate and saved["push_head"]:
                self.db.execute("SAVEPOINT candidate")
                try:
                    self._save_push_candidate(task, saved["push_head"], candidate)
                except (ValueError, sqlite3.Error):
                    if not self.db.in_transaction:
                        raise
                    self.db.execute("ROLLBACK TO candidate")
                    self._keep_draft_warning(task, run, CAPTURE_WARNING)
                self.db.execute("RELEASE candidate")

    def fail_summary_draft(self, task: str, run: float, error: str) -> None:
        with self.db:
            self.db.execute(
                """UPDATE summary_drafts SET status='failed',error=?
                WHERE task=? AND started=? AND status='running'""",
                (error, task, run),
            )

    def summary_draft(self, task: str) -> SummaryDraft | None:
        row = self.db.execute(
            "SELECT * FROM summary_drafts WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return None
        return self._draft_from_row(row)

    @staticmethod
    def _draft_from_row(row: sqlite3.Row) -> SummaryDraft:
        status: SummaryDraftStatus = row["status"]
        error = row["error"]
        if (
            status == "running"
            and row["started"] <= time.time() - SUMMARY_DRAFT_TIMEOUT_SECONDS
        ):
            status, error = "failed", SUMMARY_DRAFT_STOPPED
        return SummaryDraft(status=status, started=row["started"], error=error)

    def record_summary_push(
        self, task: str, *, session: str = "", event: str | None = None
    ) -> bool:
        """Ignore duplicate deliveries of the same host tool event."""
        with self.db:
            if event is not None:
                added = self.db.execute(
                    "INSERT OR IGNORE INTO summary_push_events VALUES(?,?,?)",
                    (task, session, event),
                )
                if not added.rowcount:
                    return False
            self.db.execute(
                """INSERT INTO summary_pushes(task) VALUES(?)
                ON CONFLICT(task) DO UPDATE SET review=NULL""",
                (task,),
            )
            return True

    def pin_summary_push(self, task: str, review: str) -> None:
        """Keep the review of the turn that pushed. A later turn can open another."""
        with self.db:
            self.db.execute(
                "UPDATE summary_pushes SET review=? WHERE task=? AND review IS NULL",
                (review, task),
            )

    def pushed_review(self, task: str) -> str | None:
        """Return the review whose summary a push waits for, or None without a push.

        A push without a pinned review goes to the latest review.
        """
        row = self.db.execute(
            "SELECT review FROM summary_pushes WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return None
        return row["review"] or self.latest_review_task(task)

    def apply_waiting_drafts(self) -> None:
        """Save or drop the drafts that an earlier version left for the user."""
        waiting = [
            (row["task"], self._task_head(row["task"]))
            for row in self.db.execute(
                "SELECT task FROM summary_drafts WHERE status='ready'"
            ).fetchall()
        ]
        for task, head in waiting:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute(
                    "SELECT * FROM summary_drafts WHERE task=? AND status='ready'",
                    (task,),
                ).fetchone()
                if row is not None:
                    self._apply_summary_draft(row, head)

    def _apply_summary_draft(self, row: sqlite3.Row, head: str | None) -> bool:
        """Save a ready draft inside the caller's transaction. Return whether it is saved.

        Drop the draft of a changed task. A draft that is no valid summary fails.
        """
        task = row["task"]
        if self.summary_draft_stale(task, row["base_revision"], row["covered_turn"]):
            self.db.execute("DELETE FROM summary_drafts WHERE task=?", (task,))
            return False
        previous = self.task_summary(task)
        try:
            summary = self._write_task_summary(
                task,
                json.loads(row["proposal"]),
                row["covered_turn"],
                row["base_revision"],
                head,
            )
        except ValueError as exc:
            self.db.execute(
                "UPDATE summary_drafts SET status='failed',error=? WHERE task=?",
                (str(exc), task),
            )
            return False

        if previous and summary["revision"] == previous["revision"]:
            # An equal result replaces nothing, so an earlier undo stays.
            self.db.execute(
                """UPDATE automatic_summaries SET run=?,warning=NULL
                WHERE task=? AND revision=?""",
                (row["started"], task, summary["revision"]),
            )
        else:
            self.db.execute(
                """INSERT OR REPLACE INTO automatic_summaries(task,run,revision,previous)
                VALUES(?,?,?,?)""",
                (
                    task,
                    row["started"],
                    summary["revision"],
                    json.dumps(previous, ensure_ascii=False) if previous else None,
                ),
            )
        self.db.execute("DELETE FROM summary_drafts WHERE task=?", (task,))
        if row["error"]:
            self._keep_draft_warning(task, row["started"], row["error"])
        return True

    def _keep_draft_warning(self, task: str, run: float, warning: str) -> None:
        """Show the warning on the saved summary, or as a failed draft when the run saved none."""
        shown = self.db.execute(
            "UPDATE automatic_summaries SET warning=? WHERE task=? AND run=?",
            (warning, task, run),
        )
        if not shown.rowcount:
            self.db.execute(
                """INSERT OR REPLACE INTO summary_drafts(task,status,started,error)
                VALUES(?,'failed',?,?)""",
                (task, run, warning),
            )

    @staticmethod
    def _automatic_from_row(row: sqlite3.Row) -> AutomaticSummary:
        return AutomaticSummary(
            run=row["run"],
            previous=json.loads(row["previous"]) if row["previous"] else None,
            warning=row["warning"],
        )

    def undo_automatic_summary(self, task: str, run: float) -> None:
        """Restore the summary that a draft replaced, or remove a first summary."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                """SELECT * FROM automatic_summaries WHERE task=? AND run=? AND revision=
                (SELECT revision FROM task_summaries WHERE task=?)""",
                (task, run, task),
            ).fetchone()
            if row is None:
                raise SummaryChangedError(
                    "The task summary changed. Review the current summary."
                )
            previous = self._automatic_from_row(row)["previous"]
            if previous is None:
                # The row keeps the last revision for the next summary. The negative value
                # matches no summary, also when an earlier version starts again with 1.
                self.db.execute(
                    "UPDATE automatic_summaries SET revision=-revision WHERE task=?",
                    (task,),
                )
                for table in ("summary_heads", "task_summaries"):
                    self.db.execute(f"DELETE FROM {table} WHERE task=?", (task,))
                return
            self.db.execute("DELETE FROM automatic_summaries WHERE task=?", (task,))
            content = {
                key: value
                for key, value in previous.items()
                if key not in ("revision", "covered_turn")
            }
            self._write_task_summary(
                task,
                cast(TaskSummaryContent, content),
                previous["covered_turn"],
                row["revision"],
                None,
            )

    def discard_summary_draft(self, task: str, run: float) -> None:
        """Delete the failed draft of a run. A later run of the task stays."""
        with self.db:
            self.db.execute(
                "DELETE FROM summary_drafts WHERE task=? AND started=?", (task, run)
            )

    def task_milestones(self, task: str) -> list[Milestone]:
        return [
            cast(Milestone, dict(row))
            for row in self.db.execute(
                "SELECT * FROM milestone_assessments WHERE task=? ORDER BY id", (task,)
            )
        ]

    def record_milestone(
        self, task: str, title: str, evidence: str, status: str
    ) -> Milestone:
        """Record an immutable milestone."""
        if (
            not title.strip()
            or not evidence.strip()
            or status not in ("passed", "partial", "blocked")
        ):
            raise ValueError(
                "Supply a title, evidence, and a passed, partial, or blocked status."
            )
        context = self.assessment_context(task)
        values = (
            task,
            title,
            evidence,
            status,
            context["summary_revision"],
            context["code_snapshot"],
            context["turn_revision"],
        )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            self.db.execute(
                """INSERT OR IGNORE INTO milestone_assessments
                (task,title,evidence,status,summary_revision,code_snapshot,turn_revision) VALUES(?,?,?,?,?,?,?)""",
                values,
            )
            row = self.db.execute(
                """SELECT * FROM milestone_assessments WHERE
                task=? AND title=? AND evidence=? AND status=? AND summary_revision=? AND code_snapshot=? AND turn_revision=?""",
                values,
            ).fetchone()
        return cast(Milestone, dict(row))

    def commits_since(
        self, start: str, *, worktree_root: str | None = None, end: str = "HEAD"
    ) -> str:
        """Return the subjects and changed files of the commits on top of start."""
        root = Path(worktree_root) if worktree_root else self.root
        self._validate_worktree(root)
        try:
            return git(root, "log", "--stat", "--format=%h %s", f"{start}..{end}")
        except subprocess.CalledProcessError:
            return ""
