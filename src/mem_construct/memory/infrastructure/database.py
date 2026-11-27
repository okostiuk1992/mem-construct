"""Hold the SQLite schema of the memory store, and read a store without opening it."""

import sqlite3
from pathlib import Path
from typing import TypedDict

from mem_construct.embedding.infrastructure.embedder import EMBEDDING_DIM
from mem_construct.memory.domain.records import STATUSES
from mem_construct.workspace.infrastructure.project import STORE_FILE


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, labels TEXT NOT NULL, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 text TEXT NOT NULL, evidence TEXT NOT NULL, revision TEXT NOT NULL, scopes TEXT NOT NULL,
 kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'candidate', pinned INTEGER NOT NULL DEFAULT 0,
 previous TEXT, replaced_by INTEGER REFERENCES memories(id), proof TEXT, UNIQUE(task,text));
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), event TEXT NOT NULL,
 state TEXT NOT NULL, action TEXT NOT NULL, records TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(task,event));
CREATE TABLE IF NOT EXISTS outcomes(seq INTEGER PRIMARY KEY, task TEXT UNIQUE REFERENCES tasks(id),
 success INTEGER NOT NULL, evidence TEXT NOT NULL, steps INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS policy(state TEXT, action TEXT, q REAL, PRIMARY KEY(state,action));
CREATE TABLE IF NOT EXISTS examples(memory INTEGER PRIMARY KEY REFERENCES memories(id), proposed TEXT, verified TEXT);
CREATE TABLE IF NOT EXISTS costs(task TEXT PRIMARY KEY REFERENCES tasks(id), uncached INTEGER NOT NULL CHECK(uncached>=0));
CREATE TABLE IF NOT EXISTS checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_turns(task TEXT REFERENCES tasks(id),session TEXT,turn TEXT,transcript TEXT,
 PRIMARY KEY(session,turn));
CREATE TABLE IF NOT EXISTS proposed_checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alias_proposals(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 domain TEXT NOT NULL, alias TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', UNIQUE(domain,alias));
CREATE TABLE IF NOT EXISTS submit_reminders(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS verdict_reminders(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS dismissed_tasks(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS restored_tasks(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS task_stops(task TEXT PRIMARY KEY REFERENCES tasks(id),
 worked INTEGER NOT NULL CHECK(worked IN (0,1)));
CREATE TABLE IF NOT EXISTS proposed_outcomes(task TEXT PRIMARY KEY REFERENCES tasks(id),
 success INTEGER NOT NULL, evidence TEXT NOT NULL, check_command TEXT,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','changed','rejected')));
CREATE TABLE IF NOT EXISTS proposed_reviews(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 accept INTEGER NOT NULL CHECK(accept IN (0,1)), evidence TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_heads(task TEXT PRIMARY KEY REFERENCES tasks(id), head TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lookup_coverage(task TEXT REFERENCES tasks(id), event TEXT NOT NULL,
 in_scope_records INTEGER NOT NULL CHECK(in_scope_records>=0), PRIMARY KEY(task,event));
CREATE TABLE IF NOT EXISTS record_sources(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 source TEXT NOT NULL, part INTEGER NOT NULL CHECK(part>=0));
CREATE INDEX IF NOT EXISTS record_sources_source ON record_sources(source,part);
CREATE INDEX IF NOT EXISTS events_task_seq ON events(task,seq);
CREATE INDEX IF NOT EXISTS events_state ON events(state);
CREATE TRIGGER IF NOT EXISTS index_new_example AFTER INSERT ON examples WHEN new.verified IS NOT NULL BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||char(10)||new.verified WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS index_changed_example AFTER UPDATE OF verified ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||coalesce(char(10)||new.verified,'') WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS unindex_example AFTER DELETE ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=old.memory) WHERE rowid=old.memory;
END;
"""


# The tasks that need no verdict. The user dismissed them, or they are chat-only.
# A chat-only task ended turns and never changed or committed files. It stays
# dismissed until the user restores it.
DISMISSED_TASKS = """SELECT task FROM dismissed_tasks
UNION SELECT task FROM task_stops
 WHERE worked=0 AND task NOT IN (SELECT task FROM restored_tasks)"""
DISMISSAL_TABLES = {"dismissed_tasks", "task_stops", "restored_tasks"}

# The vector index is derived from active records. sources holds the digest of the text
# that each vector encodes, so a changed example or embedder triggers a new vector.
VECTOR_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS vector_model(id INTEGER PRIMARY KEY CHECK(id=1), model TEXT NOT NULL)",
    f"""CREATE VIRTUAL TABLE IF NOT EXISTS vectors USING vec0(memory INTEGER PRIMARY KEY,
 embedding float[{EMBEDDING_DIM}] distance_metric=cosine)""",
    """CREATE TABLE IF NOT EXISTS vector_sources(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 digest TEXT NOT NULL)""",
)


class StoreSummary(TypedDict):
    by_status: dict[str, int]
    pending_aliases: int
    pending_verdicts: int


def store_summary(folder: Path) -> StoreSummary:
    """Count the records of each status, the pending alias proposals, and pending verdicts.

    A pending verdict proposal of a dismissed task does not count.

    Read without the Store class, because a store without a project record has no
    known repository. The read creates no file.
    """
    summary = StoreSummary(
        by_status={s: 0 for s in STATUSES},
        pending_aliases=0,
        pending_verdicts=0,
    )

    path = folder / STORE_FILE
    if not path.exists():
        return summary

    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=15)
    try:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "memories" in tables:
            for status, n in db.execute(
                "SELECT status,count(*) FROM memories GROUP BY status"
            ):
                summary["by_status"][status] = n
        if "alias_proposals" in tables:
            summary["pending_aliases"] = db.execute(
                "SELECT count(*) FROM alias_proposals WHERE status='pending'"
            ).fetchone()[0]
        if "proposed_outcomes" in tables:
            # A dismissed task needs no verdict, so its proposal waits for no one.
            # An older store has no dismissal tables and no dismissed task.
            dismissal = (
                f" AND task NOT IN ({DISMISSED_TASKS})"
                if DISMISSAL_TABLES <= tables
                else ""
            )
            summary["pending_verdicts"] = db.execute(
                "SELECT count(*) FROM proposed_outcomes WHERE status='pending'"
                + dismissal
            ).fetchone()[0]
    finally:
        db.close()
    return summary
