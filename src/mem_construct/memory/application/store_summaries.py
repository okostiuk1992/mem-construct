"""Keep the summaries, the milestones, the assessment context, and the code snapshots of tasks."""

import json
import subprocess
import time
from pathlib import Path
from typing import cast

from mem_construct.memory.domain.tasks import (
    AssessmentContext,
    SummaryDraft,
    CodeSnapshots,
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
    tree_without,
    worktree_content,
)
from mem_construct.workspace.infrastructure.settings import catalog_setting
from mem_construct.memory.application.store_reports import ReportStore


# A draft run that takes longer than this stopped. The Codex timeout is 600 seconds.
SUMMARY_DRAFT_TIMEOUT_SECONDS = 900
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
        return cast(
            TaskSummary,
            {
                **json.loads(row["content"]),
                "revision": row["revision"],
                "covered_turn": row["covered_turn"],
            },
        )

    def update_task_summary(
        self,
        task: str,
        summary: TaskSummaryContent,
        covered_turn: str | None = None,
        *,
        expected_revision: int | None = None,
        supersede_pending: bool = False,
    ) -> TaskSummary:
        """Replace the task summary without creating a retrieval record."""
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("Supply a nonnegative expected summary revision.")
        if type(supersede_pending) is not bool:
            raise ValueError("Supply a boolean pending-assessment option.")
        reassessment_root = self._task_worktree(task) if supersede_pending else None
        if reassessment_root is not None:
            try:
                self._validate_worktree(reassessment_root)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ValueError("The assessment worktree is unavailable.") from exc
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
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            previous = self.task_summary(task)
            revision = previous["revision"] if previous else 0
            if expected_revision is not None and expected_revision != revision:
                raise SummaryChangedError(
                    "The task summary changed. Generate a new summary proposal."
                )
            if supersede_pending:
                if self.db.execute(
                    "SELECT 1 FROM outcomes WHERE task=?", (task,)
                ).fetchone():
                    raise ValueError(f"Task {task} already has a verdict.")
                if self._task_worktree(task) != reassessment_root:
                    raise ValueError(
                        "The assessment worktree changed. Generate a new summary proposal."
                    )
            unchanged = (
                previous is not None
                and all(previous.get(key) == value for key, value in summary.items())
                and previous["covered_turn"] == covered_turn
            )
            next_revision = previous["revision"] + int(not unchanged) if previous else 1
            serialized = json.dumps(
                {**summary, "revision": next_revision, "covered_turn": covered_turn},
                sort_keys=True,
                ensure_ascii=False,
            )
            if len(serialized) > TASK_SUMMARY_MAX_CHARS:
                raise ValueError(
                    f"Limit the serialized task summary to {TASK_SUMMARY_MAX_CHARS} characters."
                )
            self.db.execute(
                """INSERT INTO task_summaries VALUES(?,1,?,?) ON CONFLICT(task)
                DO UPDATE SET revision=task_summaries.revision+1, content=excluded.content,
                covered_turn=excluded.covered_turn
                WHERE task_summaries.content!=excluded.content
                OR task_summaries.covered_turn IS NOT excluded.covered_turn""",
                (task, content, covered_turn),
            )
            if supersede_pending:
                self._supersede_pending_verdict(task)
            result = self.task_summary(task)
            assert result is not None
        return result

    def _supersede_pending_verdict(self, task: str) -> None:
        """Archive a pending assessment inside the summary transaction."""
        pending = self.db.execute(
            "SELECT 1 FROM proposed_outcomes WHERE task=? AND status='pending'", (task,)
        ).fetchone()
        if not pending:
            return
        self._archive_verdict(
            task, "Superseded by an applied task summary.", status="superseded"
        )
        self.db.execute(
            "INSERT OR IGNORE INTO task_worktrees VALUES(?,?)",
            (task, str(self._task_worktree(task))),
        )
        self.db.execute("DELETE FROM verdict_contexts WHERE task=?", (task,))
        self.db.execute("DELETE FROM proposed_outcomes WHERE task=?", (task,))

    def _task_worktree(self, task: str) -> Path:
        row = self.db.execute(
            "SELECT root FROM task_worktrees WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            row = self.db.execute(
                "SELECT root FROM verdict_contexts WHERE task=? AND root IS NOT NULL",
                (task,),
            ).fetchone()
        return Path(row["root"]) if row else self.root

    def _validate_worktree(self, root: Path) -> None:
        if not root.is_absolute() or git_common_dir(root) != git_common_dir(self.root):
            raise ValueError("The assessment worktree belongs to another repository.")

    def assessment_context(self, task: str) -> AssessmentContext:
        return self._assessment_context(task, self.task_summary(task))

    def _catalog_in(self, root: Path) -> str | None:
        """Return the catalog path relative to a worktree, or None outside it."""
        catalog = (root / catalog_setting()).resolve()
        try:
            return catalog.relative_to(root.resolve()).as_posix()
        except ValueError:
            return None

    def _code_snapshots(
        self, root: Path, tree: bool, commit: str | None
    ) -> CodeSnapshots:
        """Return the code snapshot of a worktree, with and without the catalog."""
        catalog = self._catalog_in(root)
        if commit:
            full = git(root, "rev-parse", f"{commit}^{{tree}}")
            return CodeSnapshots(
                full=f"tree:{full}",
                without_catalog=f"tree:{tree_without(root, full, catalog)}",
            )
        if tree:
            content = worktree_content(root, catalog)
            return CodeSnapshots(
                full=f"tree:{content.tree}",
                without_catalog=f"tree:{content.tree_without_excluded}",
            )
        return CodeSnapshots(
            full=code_snapshot(root), without_catalog=code_snapshot(root, catalog)
        )

    def _assessment_context(
        self, task: str, summary: TaskSummary | None
    ) -> AssessmentContext:
        root = self._task_worktree(task)
        self._validate_worktree(root)
        review = self.db.execute(
            "SELECT turn_revision,commit_hash FROM change_reviews WHERE task=?", (task,)
        ).fetchone()
        if review:
            turn = review["turn_revision"]
        else:
            turn = self.db.execute(
                "SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?", (task,)
            ).fetchone()[0]
        snapshots = self._code_snapshots(
            root, review is not None, review["commit_hash"] if review else None
        )
        return AssessmentContext(
            summary_revision=summary["revision"] if summary else 0,
            code_snapshot=snapshots["full"],
            code_snapshot_without_catalog=snapshots["without_catalog"],
            turn_revision=turn,
            worktree_root=str(root),
        )

    def _verdict_snapshots(
        self, task: str | None = None
    ) -> dict[str, CodeSnapshots | None]:
        snapshots: dict[str, CodeSnapshots | None] = {}
        cache: dict[tuple[str, bool, str | None], CodeSnapshots | None] = {}
        rows = self.db.execute(
            """SELECT c.task,c.code_snapshot,coalesce(c.root,?) AS root,r.commit_hash
            FROM verdict_contexts c JOIN proposed_outcomes p ON p.task=c.task
            LEFT JOIN change_reviews r ON r.task=c.task
            WHERE p.status='pending' AND (? IS NULL OR c.task=?)""",
            (str(self.root), task, task),
        )
        for row in rows:
            tree = row["code_snapshot"].startswith("tree:")
            commit = row["commit_hash"] if tree else None
            key = (row["root"], tree, commit)
            if key not in cache:
                try:
                    root = Path(row["root"])
                    self._validate_worktree(root)
                    cache[key] = self._code_snapshots(root, tree, commit)
                except (OSError, ValueError, subprocess.CalledProcessError):
                    cache[key] = None
            snapshots[row["task"]] = cache[key]
        return snapshots

    def claim_summary_draft(self, task: str) -> float | None:
        """Start a summary draft run of a task, and return its start time.

        The start time identifies the run. Return None while another run is active.
        """
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            active = self.db.execute(
                "SELECT 1 FROM summary_drafts WHERE task=? AND status='running' AND started>?",
                (task, now - SUMMARY_DRAFT_TIMEOUT_SECONDS),
            ).fetchone()
            if active:
                return None
            self.db.execute(
                """INSERT OR REPLACE INTO summary_drafts(task,status,started)
                VALUES(?,'running',?)""",
                (task, now),
            )
        return now

    def save_summary_draft(
        self,
        task: str,
        run: float,
        proposal: TaskSummaryContent,
        base_revision: int,
        covered_turn: str | None,
    ) -> None:
        """Keep the result of a run until the user applies or discards it.

        A later run replaces the row, so the result of an older run is dropped.
        """
        with self.db:
            self.db.execute(
                """UPDATE summary_drafts SET status='ready',proposal=?,base_revision=?,
                covered_turn=? WHERE task=? AND started=? AND status='running'""",
                (
                    json.dumps(proposal, ensure_ascii=False),
                    base_revision,
                    covered_turn,
                    task,
                    run,
                ),
            )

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
        status, error = row["status"], row["error"]
        if (
            status == "running"
            and row["started"] <= time.time() - SUMMARY_DRAFT_TIMEOUT_SECONDS
        ):
            status, error = "failed", SUMMARY_DRAFT_STOPPED
        return SummaryDraft(
            status=status,
            started=row["started"],
            proposal=json.loads(row["proposal"]) if row["proposal"] else None,
            error=error,
        )

    def apply_summary_draft(self, task: str, run: float) -> TaskSummary:
        """Save the reviewed draft as the task summary.

        Refuse a draft that another run replaced, or a summary that changed after it.
        """
        row = self.db.execute(
            "SELECT * FROM summary_drafts WHERE task=? AND started=? AND status='ready'",
            (task, run),
        ).fetchone()
        if row is None:
            raise ValueError(
                "This summary draft is no longer current. Review the current draft."
            )
        summary = self.update_task_summary(
            task,
            json.loads(row["proposal"]),
            covered_turn=row["covered_turn"],
            expected_revision=row["base_revision"],
        )
        self.discard_summary_draft(task, run)
        return summary

    def discard_summary_draft(self, task: str, run: float) -> None:
        """Delete the draft of a run. A later run of the task stays."""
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
        """Record an immutable assessment without training the recall policy."""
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

    def _archive_verdict(
        self, task: str, decision_evidence: str | None, *, status: str | None = None
    ) -> None:
        """Preserve an assessment and decision inside the caller transaction."""
        self.db.execute(
            """INSERT INTO verdict_history
            (task,success,evidence,check_command,status,decision_evidence,summary_revision,code_snapshot,turn_revision,root)
            SELECT p.task,p.success,p.evidence,p.check_command,coalesce(?,p.status),?,c.summary_revision,c.code_snapshot,c.turn_revision,c.root
            FROM proposed_outcomes p LEFT JOIN verdict_contexts c ON c.task=p.task WHERE p.task=?""",
            (status, decision_evidence, task),
        )
