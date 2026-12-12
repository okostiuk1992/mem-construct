"""Keep the summaries, the milestones, the assessment context, and the code snapshots of tasks."""

import json
import math
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path
from typing import cast

from mem_construct.classification.infrastructure.catalog_files import catalog_write_lock
from mem_construct.memory.domain.tasks import (
    AssessmentContext,
    DomainSuggestion,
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
    tree_without,
    worktree_content,
)
from mem_construct.memory.application.store_reports import ReportStore


# Each attempt can make two judge calls of up to 600 seconds each.
SUMMARY_DRAFT_ATTEMPTS = 2
SUMMARY_DRAFT_TIMEOUT_SECONDS = SUMMARY_DRAFT_ATTEMPTS * 1200 + 300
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

    def summary_updated_in_turn(self, review: str, task: str, session: str) -> bool:
        """Return whether the agent saved the summary of a review after its last commit.

        The summary must change in the latest turn, at the HEAD that the worktree has
        now. Then a summary request is redundant. A commit after the summary, a new
        review, an older turn, and an older summary keep the request.
        """
        before = self._latest_review_turn(task, session)
        if before is None or before["summary_revision"] is None:
            return False
        row = self.db.execute(
            """SELECT s.revision,h.head FROM task_summaries s
            LEFT JOIN summary_heads h ON h.task=s.task WHERE s.task=?""",
            (review,),
        ).fetchone()
        if row is None or row["revision"] <= before["summary_revision"]:
            return False
        return row["head"] is not None and row["head"] == self._task_head(review)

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
        head = self._task_head(task)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._write_task_summary(
                task, summary, covered_turn, expected_revision, head, reassessment_root
            )

    def _write_task_summary(
        self,
        task: str,
        summary: TaskSummaryContent,
        covered_turn: str | None,
        expected_revision: int | None,
        head: str | None,
        reassessment_root: Path | None = None,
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
        if reassessment_root is not None:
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
        saved = self.db.execute(
            """INSERT INTO task_summaries(task,revision,content,covered_turn)
            VALUES(?,1,?,?) ON CONFLICT(task)
            DO UPDATE SET revision=task_summaries.revision+1, content=excluded.content,
            covered_turn=excluded.covered_turn
            WHERE task_summaries.content!=excluded.content
            OR task_summaries.covered_turn IS NOT excluded.covered_turn""",
            (task, content, covered_turn),
        )
        # A new revision gets the current HEAD. Without one, it gets no stale HEAD.
        if saved.rowcount:
            self.db.execute("DELETE FROM summary_heads WHERE task=?", (task,))
            if head is not None:
                self.db.execute("INSERT INTO summary_heads VALUES(?,?)", (task, head))
        if reassessment_root is not None:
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

    def _code_snapshot(
        self, root: Path, tree: bool, commit: str | None, catalog: str | None
    ) -> str:
        """Return the code snapshot of a worktree. The snapshot ignores the catalog path."""
        if commit:
            committed = git(root, "rev-parse", f"{commit}^{{tree}}")
            return f"tree:{tree_without(root, committed, catalog)}"
        if tree:
            return f"tree:{worktree_content(root, catalog).tree_without_excluded}"
        return code_snapshot(root, catalog)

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
        full, without_catalog = self._assessed_snapshots(
            root, bool(review), review["commit_hash"] if review else None
        )
        return AssessmentContext(
            summary_revision=summary["revision"] if summary else 0,
            code_snapshot=full,
            code_snapshot_without_catalog=without_catalog,
            turn_revision=turn,
            worktree_root=str(root),
        )

    def _assessed_snapshots(
        self, root: Path, tree: bool, commit: str | None
    ) -> tuple[str, str]:
        """Return the full and the catalog-free snapshot from one read of a worktree."""
        catalog = self._catalog_in(root)
        if commit:
            committed = git(root, "rev-parse", f"{commit}^{{tree}}")
            return f"tree:{committed}", f"tree:{tree_without(root, committed, catalog)}"
        if tree:
            content = worktree_content(root, catalog)
            return f"tree:{content.tree}", f"tree:{content.tree_without_excluded}"
        return code_snapshot(root), code_snapshot(root, catalog)

    def _current_code(self, task: str | None = None) -> dict[str, bool | None]:
        """Tell for each pending proposal whether its assessed code is current.

        The value is None when the worktree is unavailable. A catalog edit does not
        count. Identical code is current, so the catalog-free snapshot is read only
        when the full snapshot differs. Older contexts without it compare the full
        snapshot.
        """
        cache: dict[tuple[str, bool, str | None, bool], str | None] = {}

        def snapshot(
            root_text: str, tree: bool, commit: str | None, without_catalog: bool
        ) -> str | None:
            key = (root_text, tree, commit, without_catalog)
            if key not in cache:
                try:
                    root = Path(root_text)
                    self._validate_worktree(root)
                    catalog = self._catalog_in(root) if without_catalog else None
                    cache[key] = self._code_snapshot(root, tree, commit, catalog)
                except (OSError, ValueError, subprocess.CalledProcessError):
                    cache[key] = None
            return cache[key]

        current: dict[str, bool | None] = {}
        rows = self.db.execute(
            """SELECT c.task,c.code_snapshot,c.code_snapshot_without_catalog,
            coalesce(c.root,?) AS root,r.commit_hash
            FROM verdict_contexts c JOIN proposed_outcomes p ON p.task=c.task
            LEFT JOIN change_reviews r ON r.task=c.task
            WHERE p.status='pending' AND (? IS NULL OR c.task=?)""",
            (str(self.root), task, task),
        )
        for row in rows:
            tree = row["code_snapshot"].startswith("tree:")
            commit = row["commit_hash"] if tree else None
            full = snapshot(row["root"], tree, commit, False)
            stored = row["code_snapshot_without_catalog"]
            if full is None:
                current[row["task"]] = None
            elif full == row["code_snapshot"] or stored is None:
                current[row["task"]] = full == row["code_snapshot"]
            else:
                without_catalog = snapshot(row["root"], tree, commit, True)
                current[row["task"]] = (
                    None if without_catalog is None else without_catalog == stored
                )
        return current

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
        return row["turn"] if row else None

    def summary_draft_stale(
        self, task: str, base_revision: int, covered_turn: str | None
    ) -> bool:
        current = self.task_summary(task)
        if base_revision != (current["revision"] if current else 0):
            return True
        turn = self._evidence_turn(task)
        return turn is not None and turn != covered_turn

    def claim_summary_draft(
        self, task: str, *, push_from: str | None = None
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
                """INSERT OR REPLACE INTO summary_drafts(task,status,started)
                VALUES(?,'running',?)""",
                (task, now),
            )
        return now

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
        domain_suggestions: list[DomainSuggestion],
    ) -> None:
        """Keep the result of a run until the user applies or discards it.

        A later run replaces the row, so the result of an older run is dropped.
        """
        with self.db:
            self.db.execute(
                """UPDATE summary_drafts SET status='ready',proposal=?,base_revision=?,
                covered_turn=?,domain_suggestions=?
                WHERE task=? AND started=? AND status='running'""",
                (
                    json.dumps(proposal, ensure_ascii=False),
                    base_revision,
                    covered_turn,
                    json.dumps(domain_suggestions, ensure_ascii=False),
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
        status: SummaryDraftStatus = row["status"]
        error = row["error"]
        if (
            status == "running"
            and row["started"] <= time.time() - SUMMARY_DRAFT_TIMEOUT_SECONDS
        ):
            status, error = "failed", SUMMARY_DRAFT_STOPPED
        stale = status == "ready" and self.summary_draft_stale(
            task, row["base_revision"], row["covered_turn"]
        )
        return SummaryDraft(
            status=status,
            started=row["started"],
            proposal=json.loads(row["proposal"]) if row["proposal"] else None,
            domain_suggestions=json.loads(row["domain_suggestions"])
            if row["domain_suggestions"]
            else None,
            error=error,
            stale=stale,
        )

    def record_summary_push(self, task: str) -> None:
        """Remember that a conversation pushed, so its turn end starts a draft."""
        with self.db:
            self.db.execute(
                """INSERT INTO summary_pushes(task) VALUES(?)
                ON CONFLICT(task) DO UPDATE SET review=NULL""",
                (task,),
            )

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

    def apply_summary_draft(
        self, task: str, run: float, domains: list[str] | None = None
    ) -> TaskSummary:
        """Save the reviewed draft and any selected domains in one transaction."""
        head = self._task_head(task)
        lock = catalog_write_lock(self.folder) if domains else nullcontext()
        with lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._apply_summary_draft(task, run, domains, head)

    def _apply_summary_draft(
        self, task: str, run: float, domains: list[str] | None, head: str | None
    ) -> TaskSummary:
        """Apply the draft inside the caller's transaction and catalog lock."""
        row = self.db.execute(
            """DELETE FROM summary_drafts
            WHERE task=? AND started=? AND status='ready' RETURNING *""",
            (task, run),
        ).fetchone()
        if row is None:
            raise SummaryChangedError(
                "This summary draft is no longer current. Review the current draft."
            )
        if self.summary_draft_stale(task, row["base_revision"], row["covered_turn"]):
            raise SummaryChangedError("The task changed. Generate a new summary draft.")
        summary = self._write_task_summary(
            task,
            json.loads(row["proposal"]),
            row["covered_turn"],
            row["base_revision"],
            head,
        )
        if domains:
            suggestions = json.loads(row["domain_suggestions"] or "[]")
            if set(domains) - {item["id"] for item in suggestions}:
                raise ValueError("Select only domains from this summary draft.")
            self._write_task_domains(task, domains)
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
            (task,success,evidence,check_command,status,decision_evidence,summary_revision,code_snapshot,turn_revision,root,reason)
            SELECT p.task,p.success,p.evidence,p.check_command,coalesce(?,p.status),?,c.summary_revision,c.code_snapshot,c.turn_revision,c.root,p.reason
            FROM proposed_outcomes p LEFT JOIN verdict_contexts c ON c.task=p.task WHERE p.task=?""",
            (status, decision_evidence, task),
        )
