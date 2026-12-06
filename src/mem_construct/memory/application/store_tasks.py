"""Start, label, dismiss, and delete tasks, and record their host turns and reminders."""

import hashlib
import json
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any, TypedDict

from mem_construct.classification.domain.catalog import (
    classify,
    path_scopes,
)
from mem_construct.memory.domain.labels import (
    changed_files_label,
)
from mem_construct.memory.infrastructure.database import (
    DISMISSED_TASKS,
)
from mem_construct.workspace.infrastructure.project import (
    changed_files,
    git,
    is_ancestor,
    record_project,
    WorktreeContent,
    worktree_content,
)
from mem_construct.workspace.infrastructure.settings import (
    FIXED_SETTINGS,
    catalog_setting,
)
from mem_construct.memory.application.store_catalog import CatalogStore


# A task that changed more files than this gets no label from them. A large change,
# such as a rename across the project, names too many domains.
MAX_CHANGED_FILES = 50


# Every new task uses this mode. Older stores can hold tasks of other modes.
MODE = FIXED_SETTINGS["MEMORY_MODE"]


# Tables whose rows belong to one task. Deletion clears them in this order.
TASK_OWNED_TABLES = (
    "verdict_contexts",
    "change_reviews",
    "review_turns",
    "verdict_history",
    "proposed_outcomes",
    "outcomes",
    "events",
    "lookup_coverage",
    "costs",
    "host_turns",
    "alias_proposals",
    "submit_reminders",
    "verdict_reminders",
    "dismissed_tasks",
    "restored_tasks",
    "task_stops",
    "task_worktrees",
    "task_summaries",
    "task_domains",
    "domain_reviews",
    "milestone_assessments",
    "task_heads",
    "summary_drafts",
    "summary_pushes",
)


class TaskDeletionPreview(TypedDict):
    task: str
    title: str
    dismissed: bool
    # Other tasks whose summary push names this task as its review.
    referenced_by: list[str]
    allowed: bool
    preserved_records: list[int]
    effects: list[str]
    owned_counts: dict[str, int]
    effects_version: str


class TasksDeletionPreview(TypedDict):
    tasks: list[str]
    blocked: list[str]
    # Tasks that a summary push of an unselected task names as its review.
    referenced: list[str]
    allowed: bool
    preserved_records: list[int]
    effects_version: str


# The task list shows the start of the first query. The full text stays in the store.
FIRST_QUERY_PREVIEW = 300


# Claude Code wraps pasted text in these tags. The preview shows only the pasted text.
PASTED_CONTENT_TAG = re.compile(r"</?pasted_content\b[^>]*>")


def query_preview(query: str) -> str:
    """Return the start of a query without the wrapper tags of pasted text."""
    return PASTED_CONTENT_TAG.sub("", query).strip()[:FIRST_QUERY_PREVIEW]


class TaskStore(CatalogStore):
    def record_host_turn(
        self, task: str, session: str, turn: str, transcript: str | None
    ) -> None:
        """Record the prompt turn of a host session. A retried turn writes nothing."""
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO host_turns(task,session,turn,transcript)
                VALUES(?,?,?,?)""",
                (task, session, turn, transcript),
            )

    def host_turns(self, task: str) -> list[tuple[str, str, str | None]]:
        """Return the session, turn, and transcript path of each hook turn of the task."""
        return [
            (row["session"], row["turn"], row["transcript"])
            for row in self.db.execute(
                "SELECT session,turn,transcript FROM host_turns WHERE task=?", (task,)
            )
        ]

    def start(
        self, task: str, prompt: str, *, scopes: list[str] | None = None
    ) -> dict[str, Any]:
        if not task or not prompt.strip():
            raise ValueError("Supply a task and a prompt.")

        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            labels = classify(prompt, self.nodes, explicit=scopes)
            # Read Git before the write transaction.
            head = self.head()
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO tasks VALUES(?,?,?)",
                    (task, json.dumps(labels), MODE),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO task_heads(task,head) VALUES(?,?)",
                    (task, head),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO task_worktrees VALUES(?,?)",
                    (task, str(self.root)),
                )
            try:
                record_project(self.root, self.folder)
            except (OSError, ValueError, subprocess.CalledProcessError):
                # The record only names the store in the UI. Recall works without it.
                pass

        return self.task_labels(task)

    def task_labels(self, task: str) -> dict[str, Any]:
        """Return the stored labels of a task."""
        return json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )

    def has_task_commits(self, task: str) -> bool:
        """Return whether HEAD has new commits on top of the HEAD where the task started.

        A task from a store older than the task_heads table has no start, so it has no
        known commits. A checkout of an unrelated branch is not a commit of the task.
        """
        row = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return False

        start, current = row["head"], self.head()
        if current in (start, "unborn"):
            return False
        if start == "unborn":
            return True
        try:
            git(self.root, "merge-base", "--is-ancestor", start, current)
        except subprocess.CalledProcessError:
            return False
        return True

    def label_from_changes(self, task: str) -> None:
        """Label the task from the files that it changed.

        Write nothing for an unknown task, when the task changed more than
        MAX_CHANGED_FILES files, when the files name no domain, or when the label
        does not change. A task from a store without its start HEAD uses only the
        worktree changes.
        """
        row = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        # Read Git before the write transaction.
        paths = changed_files(self.root, row["head"] if row else None)
        if len(paths) > MAX_CHANGED_FILES:
            return
        scopes = path_scopes(paths, self.nodes)
        if not scopes:
            return

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT labels FROM tasks WHERE id=?", (task,)
            ).fetchone()
            if row is None:
                return
            labels = json.loads(row["labels"])
            updated = changed_files_label(labels, scopes)
            if updated != labels:
                self.db.execute(
                    "UPDATE tasks SET labels=? WHERE id=?", (json.dumps(updated), task)
                )

    def claim_submit_reminder(self, task: str) -> bool:
        """Record one submit reminder for the task, and return whether to send it.

        Send no reminder for an unknown task, for a task that submitted a record, or for
        a task that already got one. A retry of the same stop event sends nothing.
        """
        with self.db:
            if (
                self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
                is None
            ):
                return False
            if self.db.execute(
                "SELECT 1 FROM memories WHERE task=?", (task,)
            ).fetchone():
                return False
            added = self.db.execute(
                "INSERT OR IGNORE INTO submit_reminders(task) VALUES(?)", (task,)
            )
            return added.rowcount == 1

    def claim_verdict_reminder(self, task: str) -> bool:
        """Record one verdict request for the task, and return whether to send it.

        Send no request for an unknown task, for a task with a verdict or a proposed
        verdict, or for a task that already got one.
        """
        with self.db:
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                return False
            judged = self.db.execute(
                """SELECT 1 FROM outcomes WHERE task=?
                UNION SELECT 1 FROM proposed_outcomes WHERE task=?""",
                (task, task),
            ).fetchone()
            if judged:
                return False
            added = self.db.execute(
                "INSERT OR IGNORE INTO verdict_reminders(task) VALUES(?)", (task,)
            )
            return added.rowcount == 1

    def record_review_turn(self, task: str, session: str, turn: str) -> None:
        """Capture the contents and the review summary revision that precede a prompt.

        This happens once per turn. A task without a summary has revision 0.
        """
        if self.db.execute(
            "SELECT 1 FROM review_turns WHERE session=? AND turn=?", (session, turn)
        ).fetchone():
            return
        content = self.read_worktree()
        review = self.latest_review_task(task)
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO review_turns
                (task,session,turn,head,committed_tree,tree,tree_without_catalog,summary_revision)
                VALUES(?,?,?,?,?,?,?,
                COALESCE((SELECT revision FROM task_summaries WHERE task=?),0))""",
                (
                    task,
                    session,
                    turn,
                    content.head,
                    content.committed_tree,
                    content.tree,
                    content.tree_without_excluded,
                    review,
                ),
            )

    def summary_updated_in_turn(self, review: str, task: str, session: str) -> bool:
        """Return whether the summary of a review changed in the latest turn.

        A summary that the agent saved in the turn makes a summary request redundant.
        A new review has no summary, and an older turn has no recorded revision.
        """
        before = self._latest_review_turn(task, session)
        if before is None or before["summary_revision"] is None:
            return False
        row = self.db.execute(
            "SELECT revision FROM task_summaries WHERE task=?", (review,)
        ).fetchone()
        return row is not None and row["revision"] > before["summary_revision"]

    def _latest_review_turn(self, task: str, session: str) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT h.rowid AS revision,h.turn,r.head,r.committed_tree,r.tree,r.requested,
            r.summary_revision FROM host_turns h LEFT JOIN review_turns r ON r.session=h.session AND r.turn=h.turn
            WHERE h.task=? AND h.session=? ORDER BY h.rowid DESC LIMIT 1""",
            (task, session),
        ).fetchone()

    def read_worktree(self) -> WorktreeContent:
        """Read the contents of the worktree. A caller passes them to the claims.

        The contents also hold the tree without the domain catalog.
        """
        return worktree_content(self.root, self._catalog_in(self.root))

    def _catalog_in(self, root: Path) -> str | None:
        """Return the catalog path relative to a worktree, or None outside it."""
        catalog = (root / catalog_setting()).resolve()
        try:
            return catalog.relative_to(root.resolve()).as_posix()
        except ValueError:
            return None

    def claim_change_review(
        self, task: str, session: str, turn: str | None, after: WorktreeContent
    ) -> str | None:
        """Request one assessment at the end of a turn that committed a changed tree.

        A turn that adds no commit requests nothing. Its changes wait for the turn
        that commits them. A commit of the contents that preceded the task, or of
        the reviewed contents, requests nothing.
        """
        before = self._latest_review_turn(task, session)
        if before is not None and turn is not None and before["turn"] != turn:
            return None
        if before is None or before["tree"] is None:
            # An older client records no turn contents. The task commits stand in.
            if not self.has_task_commits(task):
                return None
            return task if self.claim_verdict_reminder(task) else None
        if before["requested"]:
            return None

        if after.head == before["head"] or not self._head_follows(
            before["head"], after.head
        ):
            return None

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self._latest_review_turn(task, session)
            if current != before:
                return None
            latest = self.db.execute(
                "SELECT * FROM change_reviews WHERE source_task=? ORDER BY rowid DESC LIMIT 1",
                (task,),
            ).fetchone()

            if latest and latest["turn_revision"] >= before["revision"]:
                return None
            committed = None
            if latest:
                committed = latest["commit_hash"]
                if not committed:
                    if latest["tree"] == before["committed_tree"]:
                        committed = before["head"]
                    elif latest["tree"] == after.committed_tree:
                        committed = after.head
                    if committed:
                        self.db.execute(
                            "UPDATE change_reviews SET commit_hash=? WHERE task=?",
                            (committed, latest["task"]),
                        )

            first = None if latest else self._first_turn_tree(task, session)
            reviewed_tree = latest["tree"] if latest else first and first["tree"]
            if reviewed_tree == after.tree:
                return None

            # A chat keeps one review until the user decides it. Later changes,
            # also after a commit, refine that review instead of opening another.
            if latest:
                review = (
                    self._create_followup_review(task, before["head"])
                    if self._review_decided(latest["task"])
                    else latest["task"]
                )
            else:
                proposal = self.db.execute(
                    """SELECT c.turn_revision FROM proposed_outcomes p
                    LEFT JOIN verdict_contexts c ON c.task=p.task WHERE p.task=?""",
                    (task,),
                ).fetchone()
                # An older client can propose before the stop hook asks.
                if proposal and proposal["turn_revision"] == before["revision"]:
                    return None
                review = (
                    self._create_followup_review(task, before["head"])
                    if self._review_decided(task)
                    else task
                )

            self.db.execute(
                """INSERT INTO change_reviews(task,source_task,tree,turn_revision,commit_hash)
                VALUES(?,?,?,?,?) ON CONFLICT(task) DO UPDATE SET
                tree=excluded.tree,turn_revision=excluded.turn_revision,commit_hash=excluded.commit_hash""",
                (
                    review,
                    task,
                    after.tree,
                    before["revision"],
                    after.head if after.tree == after.committed_tree else None,
                ),
            )
            self.db.execute(
                "UPDATE review_turns SET requested=1 WHERE session=? AND turn=?",
                (session, before["turn"]),
            )
        return review

    def _first_turn_tree(self, task: str, session: str) -> sqlite3.Row | None:
        """Return the contents that preceded the first recorded turn of the task."""
        return self.db.execute(
            """SELECT r.tree,r.tree_without_catalog FROM host_turns h
            JOIN review_turns r ON r.session=h.session AND r.turn=h.turn
            WHERE h.task=? AND h.session=? ORDER BY h.rowid LIMIT 1""",
            (task, session),
        ).fetchone()

    def has_task_changes(
        self, task: str, session: str, content: WorktreeContent | None
    ) -> bool:
        """Return whether the contents differ from those that preceded the task.

        Edits that existed before the first turn are not work of the task. A task
        without recorded contents, or a caller without current contents, counts any
        change of the worktree. An edit of the domain catalog is not work of the
        task: MemConstruct writes it when an alias is accepted.
        """
        catalog = self._catalog_in(self.root)
        first = self._first_turn_tree(task, session)
        if first is None or content is None:
            outside = ["--", ".", f":(exclude,literal){catalog}"] if catalog else []
            status = git(
                self.root, "status", "--porcelain", "--untracked-files=normal", *outside
            )
            return bool(status)
        if content.tree == first["tree"]:
            return False
        # A turn from an older store has no contents without the catalog.
        if first["tree_without_catalog"] is None:
            return True
        return content.tree_without_excluded != first["tree_without_catalog"]

    def claim_commit_summary(
        self, task: str, session: str, turn: str | None
    ) -> str | None:
        """Request one summary update for a turn that added commits.

        Return the task of the latest change review, or the task itself.
        """
        before = self._latest_review_turn(task, session)
        if before is None or before["head"] is None or before["requested"]:
            return None
        if turn is not None and before["turn"] != turn:
            return None
        head = self.head()
        if head in (before["head"], "unborn") or not self._head_follows(
            before["head"], head
        ):
            return None

        with self.db:
            claimed = self.db.execute(
                "UPDATE review_turns SET requested=1 WHERE session=? AND turn=? AND requested=0",
                (session, before["turn"]),
            )
            if claimed.rowcount != 1:
                return None
        return self.latest_review_task(task)

    def latest_review_task(self, task: str) -> str:
        """Return the review that covers the latest work of a conversation.

        A conversation without a change review is its own review.
        """
        review = self.db.execute(
            "SELECT task FROM change_reviews WHERE source_task=? ORDER BY rowid DESC LIMIT 1",
            (task,),
        ).fetchone()
        return review["task"] if review else task

    def has_task(self, task: str) -> bool:
        return (
            self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
            is not None
        )

    def _review_decided(self, review: str) -> bool:
        """Whether the user decided a review: a verdict, or a proposal not pending."""
        return bool(
            self.db.execute(
                """SELECT EXISTS(SELECT 1 FROM outcomes WHERE task=?)
                OR EXISTS(SELECT 1 FROM proposed_outcomes WHERE task=? AND status!='pending')""",
                (review, review),
            ).fetchone()[0]
        )

    def _head_follows(self, start: str, head: str) -> bool:
        """Whether HEAD at the end of a turn descends from HEAD at its start.

        A checkout of an unrelated branch does not. An unborn start has no history.
        """
        return start in (head, "unborn") or is_ancestor(self.root, start, head)

    def _create_followup_review(self, task: str, head: str) -> str:
        """Create a review task inside the caller transaction."""
        review = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO tasks SELECT ?,labels,mode FROM tasks WHERE id=?",
            (review, task),
        )
        self.db.execute("INSERT INTO task_heads VALUES(?,?)", (review, head))
        self.db.execute(
            "INSERT INTO task_worktrees VALUES(?,?)", (review, str(self.root))
        )
        self.db.execute("INSERT INTO task_stops VALUES(?,1)", (review,))
        return review

    def head(self) -> str:
        try:
            return git(self.root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            return "unborn"

    def _dismissed_tasks(self) -> set[str]:
        """Return the tasks that need no verdict.

        The user dismissed them, or they are chat-only. A chat-only task is dismissed
        until the user restores it.
        """
        return {row[0] for row in self.db.execute(DISMISSED_TASKS)}

    def _chat_only_tasks(self) -> set[str]:
        """Return the tasks that ended turns and never changed or committed files."""
        return {
            row[0]
            for row in self.db.execute("SELECT task FROM task_stops WHERE worked=0")
        }

    def record_stop(self, task: str, worked: bool) -> None:
        """Record that a turn of the task ended, and whether the task changed files.

        A task that worked once stays a task that worked. An unknown task is ignored.
        """
        with self.db:
            self.db.execute(
                """INSERT INTO task_stops(task,worked)
                SELECT id,? FROM tasks WHERE id=?
                ON CONFLICT(task) DO UPDATE SET worked=max(worked,excluded.worked)""",
                (int(worked), task),
            )

    def dismiss_task(self, task: str, dismissed: bool) -> None:
        """Hide a task that needs no verdict, or show it again. Its data stays.

        A restore also shows a chat-only task, which is dismissed by default.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            if dismissed:
                self.db.execute(
                    "INSERT OR IGNORE INTO dismissed_tasks(task) VALUES(?)", (task,)
                )
                self.db.execute("DELETE FROM restored_tasks WHERE task=?", (task,))
            else:
                self.db.execute("DELETE FROM dismissed_tasks WHERE task=?", (task,))
                self.db.execute(
                    "INSERT OR IGNORE INTO restored_tasks(task) VALUES(?)", (task,)
                )

    def task_deletion_preview(self, task: str) -> TaskDeletionPreview:
        """Describe permanent deletion without changing the task or its records."""
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        owned = {}
        for table in TASK_OWNED_TABLES:
            owned[table] = sorted(
                (
                    dict(item)
                    for item in self.db.execute(
                        f"SELECT * FROM {table} WHERE task=?", (task,)
                    )
                ),
                key=lambda item: json.dumps(item, sort_keys=True),
            )
        memories = [
            dict(item)
            for item in self.db.execute(
                "SELECT * FROM memories WHERE task=? ORDER BY id", (task,)
            )
        ]
        title = task
        if owned["events"]:
            first = min(owned["events"], key=lambda item: item["seq"])
            title = query_preview(json.loads(first["result"]).get("query", "")) or task
        if owned["task_summaries"]:
            title = (
                json.loads(owned["task_summaries"][0]["content"]).get("title") or title
            )
        dismissed = task in self._dismissed_tasks()
        referenced_by = [
            row[0]
            for row in self.db.execute(
                "SELECT task FROM summary_pushes WHERE review=? AND task!=? ORDER BY task",
                (task, task),
            )
        ]
        preserved_records = [item["id"] for item in memories]
        counts = {table: len(rows) for table, rows in owned.items()}
        bound = {
            "task": dict(row),
            "owned": owned,
            "memories": memories,
            "referenced_by": referenced_by,
        }
        version = hashlib.sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
        effects = ["Permanently delete this task and its stored task data."]
        if not dismissed:
            effects.append("Dismiss this task before permanent deletion.")
        if referenced_by:
            effects.append(
                "Delete the tasks whose summary push this task reviews first."
            )
        if preserved_records:
            effects.append(
                "Keep the memory records and remove their links to this task."
            )
        effects.append("Keep other tasks and the trained recall policy.")
        effects.append("External transcripts, files, and backups remain unchanged.")
        return {
            "task": task,
            "title": title,
            "dismissed": dismissed,
            "referenced_by": referenced_by,
            "allowed": dismissed and not referenced_by,
            "preserved_records": preserved_records,
            "effects": effects,
            "owned_counts": counts,
            "effects_version": version,
        }

    def delete_task(
        self, task: str, *, expected_effects_version: str
    ) -> dict[str, Any]:
        """Delete a dismissed task and keep its memory records."""
        if not expected_effects_version:
            raise ValueError("Supply the confirmed task deletion effect version.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            preview = self.task_deletion_preview(task)
            if preview["effects_version"] != expected_effects_version:
                raise ValueError(
                    "The task or deletion effects changed. Review a new deletion preview."
                )
            if not preview["dismissed"]:
                raise ValueError("Dismiss this task before permanent deletion.")
            if preview["referenced_by"]:
                raise ValueError(
                    "Delete the tasks whose summary push this task reviews first."
                )
            self._remove_task_data(task)
            self.db.execute("DELETE FROM tasks WHERE id=?", (task,))
        return {"task": task, "deleted": True}

    def tasks_deletion_preview(self, tasks: list[str]) -> TasksDeletionPreview:
        """Describe the permanent deletion of several tasks without a change."""
        previews = [self.task_deletion_preview(task) for task in sorted(set(tasks))]
        blocked = [p["task"] for p in previews if not p["dismissed"]]
        selected = [p["task"] for p in previews]
        referenced = [
            p["task"] for p in previews if not set(p["referenced_by"]) <= set(selected)
        ]
        versions = {p["task"]: p["effects_version"] for p in previews}
        version = hashlib.sha256(
            json.dumps(versions, sort_keys=True).encode()
        ).hexdigest()
        return {
            "tasks": selected,
            "blocked": blocked,
            "referenced": referenced,
            "allowed": bool(previews) and not blocked and not referenced,
            "preserved_records": sorted(
                record for p in previews for record in p["preserved_records"]
            ),
            "effects_version": version,
        }

    def delete_tasks(
        self, tasks: list[str], *, expected_effects_version: str
    ) -> dict[str, Any]:
        """Delete several dismissed tasks in one transaction and keep their records."""
        if not expected_effects_version:
            raise ValueError("Supply the confirmed task deletion effect version.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            preview = self.tasks_deletion_preview(tasks)
            if preview["effects_version"] != expected_effects_version:
                raise ValueError(
                    "The tasks or deletion effects changed. Review a new deletion preview."
                )
            if preview["blocked"]:
                raise ValueError("Dismiss each task before permanent deletion.")
            if preview["referenced"]:
                raise ValueError(
                    "Another task reviews its summary push in a selected task."
                    " Select that task too."
                )
            # A summary push of one selected task can name another as its review.
            # Remove all owned rows before any task row.
            for task in preview["tasks"]:
                self._remove_task_data(task)
            for task in preview["tasks"]:
                self.db.execute("DELETE FROM tasks WHERE id=?", (task,))
        return {"tasks": preview["tasks"], "deleted": True}

    def _remove_task_data(self, task: str) -> None:
        """Delete the owned rows of a task inside the open transaction of the caller."""
        self.db.execute("UPDATE memories SET task=NULL WHERE task=?", (task,))
        for table in TASK_OWNED_TABLES:
            self.db.execute(f"DELETE FROM {table} WHERE task=?", (task,))
