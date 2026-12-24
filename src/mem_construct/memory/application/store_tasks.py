"""Start, label, dismiss, and delete tasks, and record their host turns and reminders."""

import hashlib
import html
import json
import re
import sqlite3
import subprocess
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
    code_snapshot,
    git,
    is_ancestor,
    own_committed_new_files,
    record_project,
    uncommitted_new_files,
    WorktreeContent,
    worktree_content,
)
from mem_construct.workspace.infrastructure.settings import (
    FIXED_SETTINGS,
    catalog_setting,
)
from mem_construct.memory.application.store_catalog import (
    CatalogStore,
)


# A task that changed more files than this gets no label from them. A large change,
# such as a rename across the project, names too many domains.
MAX_CHANGED_FILES = 50


# Every new task uses this mode. Older stores can hold tasks of other modes.
MODE = FIXED_SETTINGS["MEMORY_MODE"]


# Tables whose rows belong to one task. Deletion clears them in this order.
TASK_OWNED_TABLES = (
    "summary_reminders",
    "change_reviews",
    "review_turns",
    "events",
    "lookup_coverage",
    "host_turns",
    "alias_proposals",
    "module_suggestions",
    "task_earlier_files",
    "capture_skips",
    "submit_reminders",
    "dismissed_tasks",
    "restored_tasks",
    "task_stops",
    "task_worktrees",
    "task_summaries",
    "summary_heads",
    "task_domains",
    "domain_reviews",
    "milestone_assessments",
    "task_heads",
    "summary_drafts",
    "automatic_summaries",
    "summary_pushes",
    "summary_push_events",
)


SUBMISSIONS = """SELECT m.task FROM memories m
    LEFT JOIN push_candidates p ON p.memory=m.id
    LEFT JOIN confirmed_submissions a ON a.memory=m.id
    WHERE m.is_revision=0 AND (p.memory IS NULL OR a.memory IS NOT NULL)"""


PENDING_DECISION = f"""NOT EXISTS(SELECT 1 FROM capture_skips WHERE task=?1)
    AND NOT EXISTS({SUBMISSIONS} AND m.task=?1)"""


class TaskChat(TypedDict):
    agent: str
    session: str


# The state of a worktree before the work of a task. A move to another worktree replaces it.
WORKTREE_BASELINE_TABLES = (
    "task_worktrees",
    "task_heads",
    "task_earlier_files",
    "review_turns",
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


def query_title(query: str) -> str:
    """Extract a task label before attachment metadata can fill the preview."""
    text = html.unescape(PASTED_CONTENT_TAG.sub("", query)).strip()
    if text.startswith("# Files mentioned by the user:"):
        _, _, text = text.partition("## My request:")
    text = text.strip().removeprefix("## My request:").strip()
    if not text:
        return ""
    text = re.sub(r"^(?:fix\s+)?#{1,6}\s+", "", text, flags=re.IGNORECASE)
    line = text.splitlines()[0]
    line = re.split(
        r"\s+\*\*(?:Description|What happened|Expected):?\*\*", line, maxsplit=1
    )[0]
    line = line.strip()
    if line.startswith("**") and line.endswith("**"):
        line = line[2:-2].strip()
    return line[:FIRST_QUERY_PREVIEW]


class TaskStore(CatalogStore):
    def record_host_turn(
        self,
        task: str,
        session: str,
        turn: str,
        transcript: str | None,
        *,
        agent: str | None = None,
    ) -> None:
        """Record the prompt turn of a host session. A retried turn writes nothing."""
        with self.db:
            self.db.execute(
                """INSERT INTO host_turns(task,session,turn,transcript,agent)
                VALUES(?,?,?,?,?) ON CONFLICT(session,turn) DO UPDATE SET agent=excluded.agent
                WHERE host_turns.task=excluded.task AND host_turns.agent IS NULL
                AND excluded.agent IS NOT NULL""",
                (task, session, turn, transcript, agent),
            )

            if agent:
                self.db.execute(
                    """INSERT INTO task_origin(task,agent) VALUES(?,?)
                    ON CONFLICT(task) DO UPDATE SET agent=excluded.agent WHERE task_origin.agent IS NULL""",
                    (task, agent),
                )

    def start(
        self, task: str, prompt: str, *, scopes: list[str] | None = None
    ) -> dict[str, Any]:
        if not task or not prompt.strip():
            raise ValueError("Supply a task and a prompt.")

        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            labels = classify(prompt, self.nodes, explicit=scopes)
            # Read Git before the write transaction.
            head, earlier = self._read_baseline()
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO tasks VALUES(?,?,?)",
                    (task, json.dumps(labels), MODE),
                )
                self._insert_baseline(task, head, earlier)
            try:
                record_project(self.root, self.folder)
            except (OSError, ValueError, subprocess.CalledProcessError):
                # The record only names the store in the UI. Recall works without it.
                pass

        return self.task_labels(task)

    def task_worktree(self, task: str) -> Path:
        """Return the worktree of the latest prompt of a task."""
        row = self.db.execute(
            "SELECT root FROM task_worktrees WHERE task=?", (task,)
        ).fetchone()
        return Path(row["root"]) if row else self.root

    def follow_worktree(self, task: str, session: str, turn: str) -> None:
        """Start the task again in this worktree when a new prompt comes from it.

        The commits and files that the worktree already has can belong to another task.
        A retry of an earlier prompt does not move the task back.
        """
        row = self.db.execute(
            "SELECT root FROM task_worktrees WHERE task=?", (task,)
        ).fetchone()
        # A task from an older store has no row.
        if row is not None and row["root"] == str(self.root):
            return
        if self.db.execute(
            "SELECT 1 FROM host_turns WHERE session=? AND turn=?", (session, turn)
        ).fetchone():
            return
        # Read Git before the write transaction.
        head, earlier = self._read_baseline()
        with self.db:
            for table in WORKTREE_BASELINE_TABLES:
                self.db.execute(f"DELETE FROM {table} WHERE task=?", (task,))
            # The requests name files of the previous worktree.
            self.db.execute(
                "DELETE FROM module_suggestions WHERE task=? AND suggestion IS NULL",
                (task,),
            )
            self._insert_baseline(task, head, earlier)

    def _read_baseline(self) -> tuple[str, list[str] | None]:
        """Return HEAD and the uncommitted new files, or no files without a catalog."""
        earlier = sorted(uncommitted_new_files(self.root)) if self.nodes else None
        return self.head(), earlier

    def _insert_baseline(self, task: str, head: str, earlier: list[str] | None) -> None:
        """Save the state that this worktree had before the work of the task."""
        self.db.execute(
            "INSERT OR IGNORE INTO task_heads(task,head) VALUES(?,?)", (task, head)
        )
        # Without a row, the stop hook asks the task about no module.
        if earlier is not None:
            self.db.execute(
                "INSERT OR IGNORE INTO task_earlier_files(task,paths) VALUES(?,?)",
                (task, json.dumps(earlier)),
            )
        self.db.execute(
            "INSERT OR IGNORE INTO task_worktrees VALUES(?,?)", (task, str(self.root))
        )

    def task_labels(self, task: str) -> dict[str, Any]:
        """Return the stored labels of a task."""
        return json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )

    def task_chat(self, task: str) -> TaskChat | None:
        """Return the latest chat of a task, or None.

        An older row has no agent. The folder of its transcript names the agent.
        """
        row = self.db.execute(
            """SELECT session,coalesce(agent,
            CASE WHEN transcript LIKE '%/.claude/%' THEN 'claude'
            WHEN transcript LIKE '%/.codex/%' THEN 'codex' END) AS agent
            FROM host_turns WHERE task=? AND session IS NOT NULL
            ORDER BY rowid DESC LIMIT 1""",
            (task,),
        ).fetchone()
        if row is None or row["agent"] is None:
            return None
        return TaskChat(agent=row["agent"], session=row["session"])

    def chat_transcript(self, session: str) -> str | None:
        """Return the latest transcript path of a chat, or None."""
        row = self.db.execute(
            """SELECT transcript FROM host_turns WHERE session=?
            AND transcript IS NOT NULL ORDER BY rowid DESC LIMIT 1""",
            (session,),
        ).fetchone()
        return row["transcript"] if row else None

    def task_title(self, task: str) -> str | None:
        """Return the summary title, or the start of the first query of a task."""
        row = self.db.execute(
            """SELECT (SELECT json_extract(content,'$.title') FROM task_summaries WHERE task=?1) AS title,
            (SELECT json_extract(result,'$.query') FROM events WHERE task=?1 ORDER BY seq LIMIT 1) AS query""",
            (task,),
        ).fetchone()
        return row["title"] or query_title(row["query"] or "") or None

    def _task_start_head(self, task: str | None) -> str | None:
        """Return the HEAD where a task started. A task from an older store has none."""
        row = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        return row["head"] if row else None

    def has_task_commits(self, task: str) -> bool:
        """Return whether HEAD has new commits on top of the HEAD where the task started.

        A task from a store older than the task_heads table has no start, so it has no
        known commits. A checkout of an unrelated branch is not a commit of the task.
        """
        start, current = self._task_start_head(task), self.head()
        if start is None or current in (start, "unborn"):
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
        does not change. Write nothing from another worktree than the one of the task.
        A task from a store without its start HEAD uses only the worktree changes.
        """
        if self.task_worktree(task) != self.root:
            return
        # Read Git before the write transaction.
        paths = changed_files(self.root, self._task_start_head(task))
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

    def _files_added_by_task(self, task: str) -> set[str]:
        row = self.db.execute(
            """SELECT o.started,f.paths FROM task_earlier_files f JOIN task_worktrees w USING(task)
            LEFT JOIN task_origin o USING(task) WHERE f.task=? AND w.root=?""",
            (task, str(self.root)),
        ).fetchone()
        if row is None:
            # Without the files from before the task in this worktree, its own are unknown.
            return set()
        added = uncommitted_new_files(self.root) | own_committed_new_files(
            self.root, self._task_start_head(task), row["started"]
        )
        return added - set(json.loads(row["paths"]))

    def skip_memory(self, task: str, reason: str) -> None:
        """Save the reason for an explicit decision after validation."""
        reason = reason.strip()
        if not reason or len(reason) > 500:
            raise ValueError("Give a reason with 1 to 500 characters.")
        with self.db:
            if not self.has_task(task):
                raise ValueError("Unknown task.")
            self.db.execute(
                """INSERT INTO capture_skips(task,reason) VALUES(?,?)
                ON CONFLICT(task) DO UPDATE SET reason=excluded.reason""",
                (task, reason),
            )

    def capture_counts(self) -> dict[str, int]:
        """Count agent decisions separately from proposals by the push judge."""
        row = self.db.execute(
            f"""WITH decisions AS (
                SELECT s.task, k.task IS NOT NULL AS skipped,
                    EXISTS({SUBMISSIONS} AND m.task=s.task) AS submitted,
                    EXISTS(SELECT 1 FROM memories m JOIN push_candidates p ON p.memory=m.id
                        WHERE m.task=s.task) AS extracted
                FROM task_stops s LEFT JOIN capture_skips k USING(task)
                WHERE s.worked=1)
            SELECT count(*) FILTER (WHERE submitted) AS submitted,
                count(*) FILTER (WHERE NOT submitted AND skipped) AS skipped,
                count(*) FILTER (WHERE NOT submitted AND NOT skipped) AS missing,
                count(*) FILTER (WHERE extracted) AS extracted FROM decisions"""
        ).fetchone()
        return dict(row)

    def claim_submit_reminder(
        self, task: str, *, after_validation: bool = False
    ) -> bool:
        """Send one reminder after a passing assessment or on a later prompt."""
        milestone = None
        if after_validation:
            row = self.db.execute(
                f"""SELECT id,status,code_snapshot FROM milestone_assessments
                WHERE task=?1 AND NOT EXISTS(SELECT 1 FROM submit_reminders WHERE task=?1)
                AND {PENDING_DECISION}
                ORDER BY id DESC LIMIT 1""",
                (task,),
            ).fetchone()
            if not row or row["status"] != "passed":
                return False
            snapshot = row["code_snapshot"]
            current = (
                f"tree:{self.read_worktree().tree}"
                if snapshot.startswith("tree:")
                else code_snapshot(self.root)
            )
            if snapshot != current:
                return False
            milestone = row["id"]

        with self.db:
            added = self.db.execute(
                f"""INSERT OR IGNORE INTO submit_reminders(task)
                SELECT task FROM task_stops WHERE task=?1 AND worked=1
                AND (?2 IS NULL OR ?2=(SELECT id FROM milestone_assessments
                    WHERE task=?1 AND id=(SELECT max(id) FROM milestone_assessments WHERE task=?1)
                    AND turn_revision=(SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?1)))
                AND {PENDING_DECISION}""",
                (task, milestone),
            )
            return added.rowcount == 1

    def record_review_turn(self, task: str, session: str, turn: str) -> None:
        """Capture the contents and the review summary revision that precede a prompt.

        This happens once per turn. A task without a summary has revision 0.
        A retry of an earlier prompt captures nothing, because later work can exist.
        """
        latest = self._latest_review_turn(task, session)
        if latest is not None and latest["turn"] != turn:
            return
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
        """Associate a changed commit with the turn that produced it.

        Skip commits that repeat the initial contents or the reviewed contents.
        """
        before = self._latest_review_turn(task, session)
        if before is not None and turn is not None and before["turn"] != turn:
            return None
        if before is None or before["tree"] is None:
            return None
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

            # Older conversations can have multiple reviews. Continue the latest one.
            review = latest["task"] if latest else task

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

    def _head_follows(self, start: str, head: str) -> bool:
        """Whether HEAD at the end of a turn descends from HEAD at its start.

        A checkout of an unrelated branch does not. An unborn start has no history.
        """
        return start in (head, "unborn") or is_ancestor(self.root, start, head)

    def head(self) -> str:
        try:
            return git(self.root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            return "unborn"

    def _dismissed_tasks(self, only: str | None = None) -> set[str]:
        """Return the dismissed tasks.

        The user dismissed them, or they are chat-only. A chat-only task is dismissed
        until the user restores it.
        """
        sql = (
            DISMISSED_TASKS
            if only is None
            else f"SELECT task FROM ({DISMISSED_TASKS}) WHERE task=?"
        )
        return {row[0] for row in self.db.execute(sql, () if only is None else (only,))}

    def _chat_only_tasks(self, only: str | None = None) -> set[str]:
        """Return the tasks that ended turns and never changed or committed files."""
        sql = "SELECT task FROM task_stops WHERE worked=0"
        if only is not None:
            sql += " AND task=?"
        return {row[0] for row in self.db.execute(sql, () if only is None else (only,))}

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
        """Hide a task or show it again. Its data stays.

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
            title = query_title(json.loads(first["result"]).get("query", "")) or task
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
        effects.append("Keep other tasks.")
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
