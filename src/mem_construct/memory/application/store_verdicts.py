"""List tasks, collect judge evidence, and decide task verdicts and outcomes."""

import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any, TypedDict, cast

from mem_construct.classification.infrastructure.catalog_files import (
    catalog_version,
    catalog_write_lock,
)
from mem_construct.memory.domain.tasks import (
    DomainReview,
    AssessmentContext,
    SummaryDraft,
    VerdictHistoryItem,
    Milestone,
    TaskSummary,
    check_uncached_tokens,
)
from mem_construct.memory.application.store_tasks import query_preview
from mem_construct.memory.application.store_records import (
    PRODUCED_MEMORY_PREVIEW,
    _record_snapshot,
    record_preview,
)
from mem_construct.memory.application.store_summaries import SummaryStore


class TaskVerdict(TypedDict):
    success: bool
    evidence: str


class ProposedVerdict(TypedDict):
    snapshot_unavailable: bool
    stale: bool
    summary_revision: int | None
    code_snapshot: str | None
    turn_revision: int | None
    success: bool
    # None for a proposal from an earlier version, which had no reason.
    reason: str | None
    evidence: str
    check: list[str] | None
    status: str


# What the user can do with a verdict that the judge agent proposed.
VERDICT_DECISIONS = ("confirm", "change", "reject")


class ProducedMemory(TypedDict):
    id: int
    status: str
    preview: str


class TaskListItem(TypedDict):
    id: str
    kind: str
    scopes: list[str]
    scope_source: str | None
    confirmed_domains: list[str] | None
    # The catalog changed after the user confirmed the domains, or the version is unknown.
    domains_catalog_changed: bool
    # A judge domain check that waits for the user. A check of an older catalog is left out.
    domain_review: DomainReview | None
    original_lookup_domains: list[str] | None
    first_query: str | None
    lookups: int
    delivered: list[int]
    verdict: TaskVerdict | None
    proposed_verdict: ProposedVerdict | None
    summary: TaskSummary | None
    # A judge summary that a push started. It waits for the user to apply it.
    summary_draft: SummaryDraft | None
    milestones: list[Milestone]
    verdict_history: list[VerdictHistoryItem]
    # The task needs no verdict, so the Tasks page hides it. The data stays.
    dismissed: bool
    # The stop hook saw the task end turns, and it never changed or committed files.
    chat_only: bool


class VerdictStore(SummaryStore):
    def _proposed_verdict(
        self, row: sqlite3.Row, current_code: dict[str, bool | None] | None = None
    ) -> ProposedVerdict:
        context = self.db.execute(
            """SELECT c.task,c.summary_revision,c.code_snapshot,c.turn_revision,coalesce(c.root,?) AS root,
            r.turn_revision AS review_revision
            FROM verdict_contexts c LEFT JOIN change_reviews r ON r.task=c.task WHERE c.task=?""",
            (str(self.root), row["task"]),
        ).fetchone()
        stale = False
        unavailable = False
        if context is not None and row["status"] == "rejected":
            root = Path(context["root"])
            unavailable = not root.is_dir() or not (root / ".git").exists()
        if context is not None and row["status"] == "pending":
            if current_code is None:
                current_code = self._current_code(row["task"])
            current = current_code.get(row["task"])
            unavailable = current is None
            stale = not current
            if context["code_snapshot"].startswith("tree:"):
                stale = stale or context["turn_revision"] != context["review_revision"]
            else:
                summary = self.task_summary(row["task"])
                turn = self.db.execute(
                    "SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?",
                    (row["task"],),
                ).fetchone()[0]
                stale = (
                    stale
                    or context["summary_revision"]
                    != (summary["revision"] if summary else 0)
                    or context["turn_revision"] != turn
                )
        return ProposedVerdict(
            success=bool(row["success"]),
            reason=row["reason"],
            evidence=row["evidence"],
            check=json.loads(row["check_command"]) if row["check_command"] else None,
            status=row["status"],
            stale=stale,
            snapshot_unavailable=unavailable,
            summary_revision=context["summary_revision"] if context else None,
            code_snapshot=context["code_snapshot"] if context else None,
            turn_revision=context["turn_revision"] if context else None,
        )

    def list_produced_memories(self, task: str) -> list[ProducedMemory]:
        """Return previews of the memories submitted by a task."""
        produced = []
        for memory, status, text in self.db.execute(
            "SELECT id,status,substr(text,1,?) FROM memories WHERE task=? ORDER BY id",
            (PRODUCED_MEMORY_PREVIEW + 1, task),
        ):
            produced.append(
                ProducedMemory(id=memory, status=status, preview=record_preview(text))
            )
        return produced

    def task_list(self) -> list[TaskListItem]:
        """Return each task with its first query, lookups, deliveries, and verdict.

        The task with the latest lookup comes first. A task without a lookup comes last.
        """
        delivered: dict[str, set[int]] = {}
        for task, memory in self.db.execute(
            "SELECT e.task,j.value FROM events e,json_each(e.records) j"
        ):
            delivered.setdefault(task, set()).add(memory)

        current_code = self._current_code()
        proposals = {
            row["task"]: self._proposed_verdict(row, current_code)
            for row in self.db.execute("SELECT * FROM proposed_outcomes")
        }

        dismissed = self._dismissed_tasks()
        chat_only = self._chat_only_tasks()
        current_catalog = catalog_version(self.nodes)

        items = []
        for row in self.db.execute(
            """SELECT t.id,t.labels,o.success,o.evidence,d.domains AS confirmed_domains,
            d.catalog_version,
            dr.status AS review_status,dr.suggestions AS review_suggestions,
            dr.error AS review_error,dr.checked AS review_checked,
            dr.catalog_version AS review_catalog,
            (SELECT json_object('query',json_extract(result,'$.query'),
                                'scopes',json_extract(result,'$.scopes')) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)
             ORDER BY seq LIMIT 1) AS first_lookup,
            (SELECT count(*) FROM events WHERE task=t.id) AS lookups,
            (SELECT max(seq) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)) AS last_seq
            FROM tasks t LEFT JOIN outcomes o ON o.task=t.id
            LEFT JOIN task_domains d ON d.task=t.id
            LEFT JOIN domain_reviews dr ON dr.task=t.id
            LEFT JOIN change_reviews r ON r.task=t.id AND r.source_task!=t.id
            LEFT JOIN host_turns h ON h.rowid=r.turn_revision AND h.task=r.source_task
            ORDER BY last_seq IS NULL,last_seq DESC,t.id"""
        ):
            labels = json.loads(row["labels"])
            first_lookup = (
                json.loads(row["first_lookup"]) if row["first_lookup"] else {}
            )
            first_query = first_lookup.get("query")
            verdict = (
                None
                if row["success"] is None
                else TaskVerdict(success=bool(row["success"]), evidence=row["evidence"])
            )
            items.append(
                TaskListItem(
                    id=row["id"],
                    kind=labels["kind"],
                    scopes=labels["scopes"],
                    scope_source=labels.get("scope_source"),
                    confirmed_domains=json.loads(row["confirmed_domains"])
                    if row["confirmed_domains"] is not None
                    else None,
                    domains_catalog_changed=row["confirmed_domains"] is not None
                    and row["catalog_version"] != current_catalog,
                    domain_review=DomainReview(
                        status=row["review_status"],
                        suggestions=json.loads(row["review_suggestions"]),
                        error=row["review_error"],
                        checked=row["review_checked"],
                    )
                    if row["review_catalog"] == current_catalog
                    else None,
                    original_lookup_domains=first_lookup.get("scopes"),
                    first_query=query_preview(first_query) if first_query else None,
                    lookups=row["lookups"],
                    delivered=sorted(delivered.get(row["id"], ())),
                    verdict=verdict,
                    proposed_verdict=proposals.get(row["id"]),
                    summary=self.task_summary(row["id"]),
                    summary_draft=self.summary_draft(row["id"]),
                    milestones=self.task_milestones(row["id"]),
                    verdict_history=self.task_verdict_history(row["id"]),
                    dismissed=row["id"] in dismissed,
                    chat_only=row["id"] in chat_only,
                )
            )
        return items

    def judge_evidence(self, task: str) -> dict[str, Any]:
        """Return what a judge reads for a task: its queries, labels, transcripts, and start.

        Refuse a task that has a verdict or a pending proposed verdict.
        """
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        if self.db.execute("SELECT 1 FROM outcomes WHERE task=?", (task,)).fetchone():
            raise ValueError(f"Task {task} already has a verdict.")
        pending = self.db.execute(
            "SELECT * FROM proposed_outcomes WHERE task=? AND status='pending'", (task,)
        ).fetchone()
        if pending and not self._proposed_verdict(pending)["stale"]:
            raise ValueError(f"Task {task} already has a pending proposed verdict.")

        summary = self.task_summary(task)
        context = self._assessment_context(task, summary)
        evidence = self._task_evidence(task, json.loads(row["labels"]), summary)
        evidence["assessment_context"] = context
        return evidence

    def summary_evidence(self, task: str) -> dict[str, Any]:
        """Return summary inputs without judging the task or accessing its worktree."""
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        return self._task_evidence(
            task, json.loads(row["labels"]), self.task_summary(task)
        )

    def _task_evidence(
        self, task: str, labels: dict[str, Any], summary: TaskSummary | None
    ) -> dict[str, Any]:
        turn = self.db.execute(
            "SELECT turn FROM host_turns WHERE task=? ORDER BY rowid DESC LIMIT 1",
            (task,),
        ).fetchone()
        queries = [
            row[0]
            for row in self.db.execute(
                "SELECT json_extract(result,'$.query') FROM events WHERE task=? ORDER BY seq",
                (task,),
            )
        ]
        source = self.db.execute(
            "SELECT source_task,turn_revision,commit_hash FROM change_reviews WHERE task=?",
            (task,),
        ).fetchone()
        transcript_task = task
        if source and source["source_task"]:
            transcript_task = source["source_task"]
            turn = self.db.execute(
                "SELECT turn FROM host_turns WHERE task=? AND rowid=?",
                (transcript_task, source["turn_revision"]),
            ).fetchone()
            if turn:
                queries = [
                    row[0]
                    for row in self.db.execute(
                        "SELECT json_extract(result,'$.query') FROM events WHERE task=? AND event=?",
                        (transcript_task, turn["turn"]),
                    )
                ]
        return {
            "task": task,
            "summary": summary,
            "worktree_root": str(self._task_worktree(task)),
            "covered_turn": turn["turn"]
            if turn
            else summary["covered_turn"]
            if summary
            else None,
            "milestones": self.task_milestones(task),
            "labels": labels,
            "queries": queries,
            "transcripts": self._task_transcripts(transcript_task),
            "transcript_task": transcript_task,
            "start_head": self._task_start_head(task),
            "review_commit": source["commit_hash"] if source else None,
        }

    def _task_transcripts(self, task: str | None) -> list[str]:
        """Return the transcript paths of a task, in the order of their first turn."""
        return [
            r[0]
            for r in self.db.execute(
                """SELECT transcript FROM host_turns WHERE task=? AND transcript IS NOT NULL
                GROUP BY transcript ORDER BY min(rowid)""",
                (task,),
            )
        ]

    def _task_start_head(self, task: str | None) -> str | None:
        head = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        return head["head"] if head else None

    def review_evidence(
        self, memory: int, *, allow_active: bool = False
    ) -> dict[str, Any]:
        """Return current candidate evidence for an initial or repeated recommendation."""
        record = self.inspect(memory)
        if record["status"] != "candidate" and not (
            allow_active and record["status"] == "active"
        ):
            raise ValueError(f"Record {memory} is not a candidate.")
        task = record["task"]
        return {
            "record": record,
            "record_version": record["record_version"],
            "record_snapshot": _record_snapshot(record),
            "task_summary": self.task_summary(task) if task else None,
            "transcripts": self._task_transcripts(task),
            "start_head": self._task_start_head(task),
            "worktree_root": str(self._task_worktree(task)) if task else str(self.root),
        }

    def propose_outcome(
        self,
        task: str,
        success: bool,
        evidence: str,
        check: list[str] | None = None,
        *,
        reason: str | None = None,
        assessment_context: AssessmentContext | None = None,
    ) -> dict[str, object]:
        """Record the verdict that the judge agent proposes for a task.

        The proposal trains no recall policy. The user confirms, changes, or rejects it.
        A new judge run can replace the proposal until the user decides.
        """
        if not evidence.strip() or type(success) is not bool:
            raise ValueError("Supply a verdict and the evidence for it.")
        if check is not None and (
            not check or not all(isinstance(part, str) for part in check)
        ):
            raise ValueError("Supply the check command as a list of strings.")

        context = assessment_context or self.assessment_context(task)
        assessment_root = Path(context.get("worktree_root", str(self.root)))
        self._validate_worktree(assessment_root)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            review = self.db.execute(
                "SELECT tree,turn_revision,commit_hash FROM change_reviews WHERE task=?",
                (task,),
            ).fetchone()
            if review:
                snapshot = context["code_snapshot"]
                if (
                    not snapshot.startswith("tree:")
                    or context["turn_revision"] != review["turn_revision"]
                ):
                    raise ValueError(
                        "The change set changed. Review the current files again."
                    )
                if snapshot != f"tree:{review['tree']}":
                    if review["commit_hash"]:
                        raise ValueError("The assessment must use the reviewed commit.")
                    self.db.execute(
                        "UPDATE change_reviews SET tree=? WHERE task=?",
                        (snapshot.removeprefix("tree:"), task),
                    )
            previous = self.db.execute(
                "SELECT status FROM proposed_outcomes WHERE task=?", (task,)
            ).fetchone()
            if previous and previous["status"] == "rejected":
                archived = self.db.execute(
                    "SELECT 1 FROM verdict_history WHERE task=? LIMIT 1", (task,)
                ).fetchone()
                if not archived:
                    self._archive_verdict(task, None)
            written = self.db.execute(
                """INSERT INTO proposed_outcomes(task,success,evidence,check_command,reason)
                VALUES(?,?,?,?,?) ON CONFLICT(task) DO UPDATE SET success=excluded.success,
                evidence=excluded.evidence,check_command=excluded.check_command,
                reason=excluded.reason,status='pending'
                WHERE proposed_outcomes.status IN ('pending','rejected')""",
                (task, success, evidence, json.dumps(check) if check else None, reason),
            )
            if written.rowcount != 1:
                raise ValueError(
                    f"The user already decided the verdict of task {task}."
                )
            self.db.execute(
                """INSERT INTO verdict_contexts
                (task,summary_revision,code_snapshot,code_snapshot_without_catalog,turn_revision,root)
                VALUES(?,?,?,?,?,?) ON CONFLICT(task)
                DO UPDATE SET summary_revision=excluded.summary_revision,
                code_snapshot=excluded.code_snapshot,
                code_snapshot_without_catalog=excluded.code_snapshot_without_catalog,
                turn_revision=excluded.turn_revision,root=excluded.root""",
                (
                    task,
                    context["summary_revision"],
                    context["code_snapshot"],
                    context.get("code_snapshot_without_catalog"),
                    context["turn_revision"],
                    str(assessment_root),
                ),
            )
        return {"task": task, "success": success, "status": "pending"}

    def task_verdict_history(self, task: str) -> list[VerdictHistoryItem]:
        history = []
        for row in self.db.execute(
            "SELECT * FROM verdict_history WHERE task=? ORDER BY seq", (task,)
        ):
            item = dict(row)
            item["success"] = bool(item["success"])
            command = item.pop("check_command")
            item["check"] = json.loads(command) if command else None
            history.append(cast(VerdictHistoryItem, item))
        return history

    def verdict_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        current_code = self._current_code() if status == "pending" else {}
        return [
            {"task": row["task"], **self._proposed_verdict(row, current_code)}
            for row in self.db.execute(
                "SELECT * FROM proposed_outcomes WHERE status=? ORDER BY task",
                (status,),
            )
        ]

    def decide_verdict(
        self,
        task: str,
        decision: str,
        evidence: str | None = None,
        uncached_tokens: int | None = None,
        *,
        expected_proposal: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Confirm, change, or reject the verdict that the judge agent proposed.

        Confirm records the proposed verdict. Change records the opposite verdict and
        needs the evidence of the user. Reject records no verdict and no cost.
        The outcome, its cost, and the proposal decision commit in one transaction.
        """
        if decision not in VERDICT_DECISIONS:
            raise ValueError(f"Select one of {', '.join(VERDICT_DECISIONS)}.")
        if decision == "change" and not (evidence and evidence.strip()):
            raise ValueError("Give your evidence for the changed verdict.")
        check_uncached_tokens(uncached_tokens)

        current_code = self._current_code(task) if decision != "reject" else {}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM proposed_outcomes WHERE task=?",
                (task,),
            ).fetchone()
            if row is None or row["status"] != "pending":
                raise ValueError(f"Task {task} has no pending proposed verdict.")

            if decision != "reject":
                proposal = self._proposed_verdict(row, current_code)
                if proposal["stale"]:
                    raise ValueError(
                        "The proposed verdict is stale. Request a new assessment."
                    )
                if expected_proposal is not None and proposal != expected_proposal:
                    raise ValueError(
                        "The proposal changed. Review the current proposal."
                    )

            success = bool(row["success"])
            if decision != "reject":
                self._write_cost(task, uncached_tokens)
            if decision == "confirm":
                self._write_outcome(
                    task, success, (evidence or "").strip() or row["evidence"]
                )
            if decision == "change":
                success = not success
                self._write_outcome(task, success, evidence or "")

            status = {"confirm": "confirmed", "change": "changed", "reject": "rejected"}
            self.db.execute(
                "UPDATE proposed_outcomes SET status=? WHERE task=? AND status='pending'",
                (status[decision], task),
            )
            self._archive_verdict(task, evidence)

        return {"task": task, "decision": decision, "success": success}

    def outcome(
        self,
        task: str,
        success: bool,
        evidence: str,
        uncached_tokens: int | None = None,
        *,
        draft_started: float | None = None,
        domains: list[str] | None = None,
    ) -> dict[str, object]:
        if not evidence.strip() or type(success) is not bool:
            raise ValueError("Supply a verified verdict and evidence.")
        check_uncached_tokens(uncached_tokens)

        if domains and draft_started is None:
            raise ValueError("Select a summary draft before you confirm domains.")
        head = self._task_head(task) if draft_started is not None else None
        lock = catalog_write_lock(self.folder) if domains else nullcontext()
        with lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if draft_started is not None:
                if self.db.execute(
                    """SELECT 1 FROM outcomes WHERE task=?
                    UNION ALL SELECT 1 FROM proposed_outcomes
                    WHERE task=? AND status='pending'""",
                    (task, task),
                ).fetchone():
                    raise ValueError("The verdict changed. Reload the task.")
                self._apply_summary_draft(task, draft_started, domains, head)
            self._write_cost(task, uncached_tokens)
            self._write_outcome(task, success, evidence)

        return {"task": task, "success": success}

    def _write_cost(self, task: str, uncached_tokens: int | None) -> None:
        """Write the task cost inside the caller transaction. None keeps the stored cost."""
        if uncached_tokens is None:
            return
        self.db.execute(
            """INSERT INTO costs(task,uncached) VALUES(?,?)
            ON CONFLICT(task) DO UPDATE SET uncached=excluded.uncached""",
            (task, uncached_tokens),
        )

    def _write_outcome(self, task: str, success: bool, evidence: str) -> None:
        """Write an outcome inside the caller transaction."""
        steps = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))["n"]
        self.db.execute(
            """INSERT INTO outcomes(task,success,evidence,steps) VALUES(?,?,?,?)
            ON CONFLICT(task) DO UPDATE SET success=excluded.success,evidence=excluded.evidence""",
            (task, success, evidence, steps),
        )
