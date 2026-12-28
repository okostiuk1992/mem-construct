"""List tasks and collect evidence for summaries, domains, and memory reviews."""

import json
import re
from typing import Any, Literal, TypedDict, cast

from mem_construct.classification.infrastructure.catalog_files import (
    catalog_version,
)
from mem_construct.workspace.infrastructure.project import git
from mem_construct.memory.domain.tasks import (
    DomainReview,
    AutomaticSummary,
    SummaryDraft,
    Milestone,
    TaskSummary,
)
from mem_construct.memory.infrastructure.database import DISMISSED_TASKS, HELD_DRAFTS
from mem_construct.memory.application.store_tasks import query_preview, query_title
from mem_construct.memory.application.store_records import (
    CHECK_RUN_ACTIONS,
    PRODUCED_MEMORY_PREVIEW,
    _record_snapshot,
    record_preview,
)
from mem_construct.memory.application.store_summaries import (
    SummaryStore,
)


TASK_COMMIT_LIMIT = 50


class ProducedMemory(TypedDict):
    id: int
    status: str
    preview: str
    # The newer draft that the user decides on first.
    held_by: int | None


class TaskListItem(TypedDict):
    started: str | None
    agent: str | None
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
    query_title: str | None
    query_shortened: bool
    lookups: int
    delivered: list[int]
    created_count: int
    summary: TaskSummary | None
    # A judge summary that a push started. It runs, or it failed.
    summary_draft: SummaryDraft | None
    # Set while the summary is the one that a draft saved.
    automatic_summary: AutomaticSummary | None
    milestones: list[Milestone]
    dismissed: bool
    # The stop hook saw the task end turns, and it never changed or committed files.
    chat_only: bool
    skip_reason: str | None


RECENT_TASK_LIMIT = 5


class OverviewTask(TypedDict):
    id: str
    title: str
    started: str | None


# What waits for the user: a candidate, a contradicted memory, or a review of an active memory.
# These are the reasons of Needs attention.
ReviewKind = Literal[
    "candidate",
    "contradicted",
    "check",
    "domains",
    "domain_check_failed",
    "removed_domain",
    "source",
]


class OverviewReview(TypedDict):
    id: int
    text: str
    created: str | None
    review: ReviewKind


FIRST_TASK_QUERY = """(SELECT json_extract(result,'$.query') FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)
             ORDER BY seq LIMIT 1)"""


class EvidenceStore(SummaryStore):
    def first_task_query(self, task: str) -> str | None:
        """Read the original query for the task or its source turn."""
        row = self.db.execute(
            f"""SELECT {FIRST_TASK_QUERY} FROM tasks t
            LEFT JOIN change_reviews r ON r.task=t.id AND r.source_task!=t.id
            LEFT JOIN host_turns h ON h.rowid=r.turn_revision AND h.task=r.source_task
            WHERE t.id=?""",
            (task,),
        ).fetchone()
        return row[0] if row else None

    def overview_tasks(self) -> list[OverviewTask]:
        """Read only the titles and dates needed for the workspace overview."""
        rows = self.db.execute(
            f"""SELECT t.id, o.started, json_extract(s.content,'$.title') AS title,
            {FIRST_TASK_QUERY} AS prompt
            FROM tasks t LEFT JOIN task_origin o ON o.task=t.id
            LEFT JOIN task_summaries s ON s.task=t.id
            LEFT JOIN change_reviews r ON r.task=t.id AND r.source_task!=t.id
            LEFT JOIN host_turns h ON h.rowid=r.turn_revision AND h.task=r.source_task
            WHERE t.id NOT IN ({DISMISSED_TASKS})
            ORDER BY o.started DESC,t.rowid DESC LIMIT ?""",
            (RECENT_TASK_LIMIT,),
        )
        return [
            OverviewTask(
                id=row["id"],
                started=row["started"],
                title=row["title"] or query_title(row["prompt"] or "") or row["id"],
            )
            for row in rows
        ]

    def count_domain_decisions(self) -> int:
        """Count the active memories with a domain decision, whatever other review they have."""
        return len(self._domain_decisions())

    def _domain_decisions(self) -> set[int]:
        return {
            *self.open_domain_reviews("differs"),
            *self.open_domain_reviews("failed"),
            *self.records_with_removed_domains(),
        }

    def count_unsettled_domains(self) -> int:
        """Count the active memories that wait for a domain check or a domain decision."""
        return len(self._domain_decisions().union(self.outdated_memories()))

    def overview_reviews(self) -> list[OverviewReview]:
        """List open reviews without loading proofs, notes or review histories.

        A check or domain review is dated by its judge verdict, so a new review of an old memory is new.
        One read transaction keeps the review kinds and their rows consistent.
        """
        with self.db:
            self.db.execute("BEGIN")
            return self._overview_reviews()

    def _overview_reviews(self) -> list[OverviewReview]:
        # The order decides the kind of a memory with several reviews.
        active: dict[ReviewKind, set[int]] = {
            "check": set(self.open_check_reviews()),
            "domains": set(self.open_domain_reviews("differs")),
            "domain_check_failed": set(self.open_domain_reviews("failed")),
            "removed_domain": set(self.records_with_removed_domains()),
            "source": set(self.open_source_reviews()),
        }
        rows = self.db.execute(
            f"""SELECT m.id,m.status,substr(m.text,1,?) AS text,a.created,
            datetime(CAST(v.checked AS INTEGER),'unixepoch') AS check_opened,
            datetime(CAST(r.checked AS INTEGER),'unixepoch') AS domains_opened
            FROM memories m LEFT JOIN memory_activity a ON a.seq=(
                SELECT seq FROM memory_activity WHERE memory=m.id AND
                ((m.status='candidate' AND action='submitted') OR
                 (m.status='active' AND action='verified') OR
                 (m.status='contradicted' AND action='contradicted'))
                ORDER BY seq DESC LIMIT 1)
            LEFT JOIN check_verdicts v ON v.seq=(SELECT max(seq) FROM memory_activity
                WHERE memory=m.id AND action IN ({CHECK_RUN_ACTIONS}))
            LEFT JOIN record_domain_reviews r ON r.memory=m.id
            WHERE (m.status IN ('candidate','contradicted') AND
                m.id NOT IN (SELECT id FROM ({HELD_DRAFTS}))) OR (m.status='active' AND
                m.id IN (SELECT value FROM json_each(?)))""",
            (
                PRODUCED_MEMORY_PREVIEW + 1,
                json.dumps(sorted(set().union(*active.values()))),
            ),
        )
        reviews = []
        for row in rows:
            review = _review_kind(row["status"], row["id"], active)
            opened = {
                "check": row["check_opened"],
                "domains": row["domains_opened"],
                "domain_check_failed": row["domains_opened"],
            }
            reviews.append(
                OverviewReview(
                    id=row["id"],
                    text=record_preview(row["text"]),
                    created=opened.get(review) or row["created"],
                    review=review,
                )
            )
        return sorted(reviews, key=lambda r: (r["created"] or "", r["id"]))

    def review_commits(self, task: str) -> list[str]:
        """List recent commit subjects between the task start and its recorded review.

        A move to another worktree deletes the review turns before it, so a review of such
        a turn has no start.
        """
        row = self.db.execute(
            """SELECT h.head, r.commit_hash FROM change_reviews r
            JOIN task_heads h ON h.task=r.task WHERE r.task=? AND NOT EXISTS(
                SELECT 1 FROM host_turns t LEFT JOIN review_turns v USING(session,turn)
                WHERE t.rowid=r.turn_revision AND v.turn IS NULL)""",
            (task,),
        ).fetchone()
        if not row:
            return []
        start, end = row
        commit = r"(?:[a-f0-9]{40}|[a-f0-9]{64})"
        if not end or not re.fullmatch(commit, end):
            return []
        if start != "unborn" and not re.fullmatch(commit, start):
            return []
        if not self._head_follows(start, end):
            return []
        revision = end if start == "unborn" else f"{start}..{end}"
        return git(
            self.root, "log", f"-{TASK_COMMIT_LIMIT}", "--format=%h %s", revision, "--"
        ).splitlines()

    def delivered_previews(self, task: str) -> dict[int, str]:
        """Return the last saved delivery preview for each memory in this task."""
        rows = self.db.execute(
            """SELECT json_extract(r.value,'$.id'),substr(json_extract(r.value,'$.text'),1,?)
            FROM events e,json_each(e.result,'$.records') r
            WHERE e.task=? ORDER BY e.seq""",
            (PRODUCED_MEMORY_PREVIEW + 1, task),
        )
        return {memory: record_preview(text) for memory, text in rows if text}

    def list_produced_memories(self, task: str) -> list[ProducedMemory]:
        """Return previews of the memories submitted by a task."""
        held = self.held_drafts()
        produced = []
        for memory, status, text in self.db.execute(
            "SELECT id,status,substr(text,1,?) FROM memories WHERE task=? ORDER BY id",
            (PRODUCED_MEMORY_PREVIEW + 1, task),
        ):
            produced.append(
                ProducedMemory(
                    id=memory,
                    status=status,
                    preview=record_preview(text),
                    held_by=held.get(memory),
                )
            )
        return produced

    def task_item(self, task: str) -> TaskListItem:
        items = self.task_list(task)
        if not items:
            raise ValueError(f"Task {task} does not exist.")
        return items[0]

    def task_list(self, only: str | None = None) -> list[TaskListItem]:
        """Return each task with its first query, lookups, and deliveries.

        The task with the latest lookup comes first. A task without a lookup comes last.
        """
        params = () if only is None else (only,)
        condition = "" if only is None else " WHERE task=?"
        delivered: dict[str, set[int]] = {}
        for task, memory in self.db.execute(
            "SELECT e.task,j.value FROM events e,json_each(e.records) j" + condition,
            params,
        ):
            delivered.setdefault(task, set()).add(memory)

        dismissed = self._dismissed_tasks(only)
        chat_only = self._chat_only_tasks(only)
        current_catalog = catalog_version(self.nodes)
        summaries = {
            row["task"]: self._summary_from_row(row)
            for row in self.db.execute(
                "SELECT * FROM task_summaries" + condition, params
            )
        }
        drafts = {
            row["task"]: self._draft_from_row(row)
            for row in self.db.execute(
                "SELECT * FROM summary_drafts" + condition, params
            )
        }
        automatic = {
            row["task"]: self._automatic_from_row(row)
            for row in self.db.execute(
                "SELECT * FROM automatic_summaries" + condition, params
            )
            if row["task"] in summaries
            and row["revision"] == summaries[row["task"]]["revision"]
        }
        milestones: dict[str, list[Milestone]] = {}
        for row in self.db.execute(
            "SELECT * FROM milestone_assessments" + condition + " ORDER BY id", params
        ):
            milestones.setdefault(row["task"], []).append(cast(Milestone, dict(row)))

        items = []
        for row in self.db.execute(
            """SELECT t.id,t.labels,origin.started,coalesce(origin.agent,source.agent) AS agent,d.domains AS confirmed_domains,
            d.catalog_version, (SELECT reason FROM capture_skips WHERE task=t.id) AS skip_reason,
            dr.status AS review_status,dr.suggestions AS review_suggestions,
            dr.error AS review_error,dr.checked AS review_checked,
            dr.catalog_version AS review_catalog,
            (SELECT json_object('query',json_extract(result,'$.query'),
                                'scopes',json_extract(result,'$.scopes')) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)
             ORDER BY seq LIMIT 1) AS first_lookup,
            (SELECT count(*) FROM events WHERE task=t.id) AS lookups,
            (SELECT count(*) FROM memories WHERE task=t.id) AS created_count,
            (SELECT max(seq) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)) AS last_seq
            FROM tasks t
            LEFT JOIN task_domains d ON d.task=t.id
            LEFT JOIN domain_reviews dr ON dr.task=t.id
            LEFT JOIN change_reviews r ON r.task=t.id AND r.source_task!=t.id
            LEFT JOIN task_origin origin ON origin.task=t.id
            LEFT JOIN task_origin source ON source.task=r.source_task
            LEFT JOIN host_turns h ON h.rowid=r.turn_revision AND h.task=r.source_task
            """
            + (" WHERE t.id=?" if only is not None else "")
            + " ORDER BY last_seq IS NULL,last_seq DESC,t.id",
            params,
        ):
            labels = json.loads(row["labels"])
            first_lookup = (
                json.loads(row["first_lookup"]) if row["first_lookup"] else {}
            )
            first_query = first_lookup.get("query") or ""
            preview = query_preview(first_query)
            items.append(
                TaskListItem(
                    started=row["started"],
                    skip_reason=row["skip_reason"],
                    agent=row["agent"],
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
                    first_query=preview or None,
                    query_title=query_title(first_query) or None,
                    query_shortened=preview != first_query,
                    lookups=row["lookups"],
                    created_count=row["created_count"],
                    delivered=sorted(delivered.get(row["id"], ())),
                    summary=summaries.get(row["id"]),
                    summary_draft=drafts.get(row["id"]),
                    automatic_summary=automatic.get(row["id"]),
                    milestones=milestones.get(row["id"], []),
                    dismissed=row["id"] in dismissed,
                    chat_only=row["id"] in chat_only,
                )
            )
        return items

    def summary_evidence(self, task: str) -> dict[str, Any]:
        """Return summary inputs without judging the task or accessing its worktree."""
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        labels = json.loads(row["labels"])
        summary = self.task_summary(task)
        turn = self._evidence_turn(task)
        queries = [
            row[0]
            for row in self.db.execute(
                "SELECT json_extract(result,'$.query') FROM events WHERE task=? ORDER BY seq",
                (task,),
            )
        ]
        source = self.db.execute(
            "SELECT source_task,commit_hash FROM change_reviews WHERE task=?",
            (task,),
        ).fetchone()
        transcript_task = task
        if source and source["source_task"]:
            transcript_task = source["source_task"]
            if turn:
                queries = [
                    row[0]
                    for row in self.db.execute(
                        "SELECT json_extract(result,'$.query') FROM events WHERE task=? AND event=?",
                        (transcript_task, turn),
                    )
                ]
        return {
            "task": task,
            "summary": summary,
            "worktree_root": str(self.task_worktree(task)),
            "covered_turn": turn or (summary["covered_turn"] if summary else None),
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
        saved = self.db.execute(
            "SELECT command,revision FROM checks WHERE memory=?", (memory,)
        ).fetchone()
        related = self.related_memories(memory, record["text"])
        duplicate = self.read_possible_duplicate(memory)
        if duplicate and not any(item["id"] == duplicate["id"] for item in related):
            related.insert(
                0,
                {
                    "id": duplicate["id"],
                    "text": duplicate["text"],
                    "relation": "similar",
                },
            )
        return {
            "saved_check": {
                "command": json.loads(saved["command"]),
                "revision": saved["revision"],
            }
            if saved
            else None,
            "record": record,
            "record_version": record["record_version"],
            "record_snapshot": _record_snapshot(record),
            "related": related,
            "task_summary": self.task_summary(task) if task else None,
            "transcripts": self._task_transcripts(task),
            "start_head": self._task_start_head(task),
            "worktree_root": str(self.task_worktree(task)) if task else str(self.root),
        }


def _review_kind(
    status: str, memory: int, active: dict[ReviewKind, set[int]]
) -> ReviewKind:
    """Name the review of an overview row. The first kind of an active memory in active wins."""
    if status in ("candidate", "contradicted"):
        return cast(ReviewKind, status)
    return next(kind for kind, memories in active.items() if memory in memories)
