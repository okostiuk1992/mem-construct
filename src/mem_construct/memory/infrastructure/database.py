"""Hold the SQLite schema of the memory store, and read a store without opening it."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, TypedDict

from mem_construct.embedding.infrastructure.embedder import EMBEDDING_DIM
from mem_construct.memory.domain.records import STATUSES
from mem_construct.workspace.infrastructure.project import STORE_FILE


MEMORIES_SCHEMA = """CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 text TEXT NOT NULL, evidence TEXT NOT NULL, revision TEXT NOT NULL, scopes TEXT NOT NULL,
 kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'candidate', pinned INTEGER NOT NULL DEFAULT 0,
 previous TEXT, replaced_by INTEGER REFERENCES memories(id), proof TEXT,
 revision_of INTEGER REFERENCES memories(id), revision_source_version TEXT,
 is_revision INTEGER NOT NULL DEFAULT 0 CHECK(is_revision IN (0,1)),
 CHECK((revision_of IS NULL) = (revision_source_version IS NULL)));"""

# A purge by an earlier version that still runs leaves this table alone. The cascade
# deletes the match of the purged candidate.
RECORD_DUPLICATES_SCHEMA = """CREATE TABLE IF NOT EXISTS record_duplicates(memory INTEGER PRIMARY KEY
 REFERENCES memories(id) ON DELETE CASCADE, duplicate INTEGER NOT NULL, similarity REAL NOT NULL);"""


# Each line that a claim depends on. HEAD at the time of the save limits the search for the
# commit that removed the line. The cascade serves an earlier version that still runs.
SOURCE_LINES_SCHEMA = """CREATE TABLE IF NOT EXISTS record_source_lines(
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 path TEXT NOT NULL, line TEXT NOT NULL, revision TEXT NOT NULL, PRIMARY KEY(memory,path,line));"""


# The memories that a candidate proposes to replace, and their versions at that time.
# The cascades serve an earlier version that still runs.
RECORD_REPLACEMENTS_SCHEMA = """CREATE TABLE IF NOT EXISTS record_replacements(
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 replaced INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 reason TEXT NOT NULL, record_version TEXT NOT NULL, PRIMARY KEY(memory,replaced));
CREATE INDEX IF NOT EXISTS record_replacements_replaced ON record_replacements(replaced);"""


# The test commands that can approve a candidate without the user, and the one automatic run
# of each candidate. A run without a result still runs or was stopped.
AUTOMATIC_CHECKS_SCHEMA = """CREATE TABLE IF NOT EXISTS approval_commands(command TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS automatic_checks(
 memory INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
 started REAL NOT NULL, exit_code INTEGER, output TEXT);"""


# Each draft that waits behind a newer draft, and the ID of the newest one. The user decides
# on the newer draft first. A rejection of the newer draft returns the older one to the queue.
HELD_DRAFTS = """SELECT r.replaced AS id,max(r.memory) AS held_by FROM record_replacements r
 JOIN memories n ON n.id=r.memory JOIN memories o ON o.id=r.replaced
 WHERE n.status='candidate' AND o.status='candidate' AND r.memory>r.replaced
 GROUP BY r.replaced"""


MEMORY_CHANGED_TRIGGER = """CREATE TRIGGER IF NOT EXISTS memory_changed AFTER UPDATE OF scopes,pinned,status ON memories
 WHEN (new.status!=old.status AND NOT (new.status='active' AND old.status='candidate'))
 OR new.scopes!=old.scopes OR new.pinned!=old.pinned BEGIN
 INSERT INTO memory_activity(memory,action) VALUES(new.id,CASE
 WHEN new.status=old.status THEN 'updated'
 WHEN new.status='forgotten' THEN 'archived'
 WHEN new.status='superseded' THEN 'superseded'
 WHEN old.status IN ('forgotten','superseded') THEN 'restored'
 WHEN new.status='contradicted' THEN 'contradicted'
 WHEN new.status='candidate' THEN 'returned to review'
 ELSE 'activated' END);
END;
"""


# The judge's reading of a failed check. 'failed' means that the judge gave no valid answer.
CHECK_VERDICTS_SCHEMA = """CREATE TABLE IF NOT EXISTS check_verdicts(
 seq INTEGER PRIMARY KEY REFERENCES check_failures(seq) ON DELETE CASCADE,
 verdict TEXT NOT NULL
 CHECK(verdict IN ('broken','unrelated','environment','disproved','failed')),
 reason TEXT NOT NULL, command TEXT, checked REAL NOT NULL)"""
SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS schema_checks(id INTEGER PRIMARY KEY, cookie INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, labels TEXT NOT NULL, mode TEXT NOT NULL);
"""
    + MEMORIES_SCHEMA
    + """
CREATE TABLE IF NOT EXISTS record_id_sequence(singleton INTEGER PRIMARY KEY CHECK(singleton=1), value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS record_imports(digest TEXT PRIMARY KEY,
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS record_imports_memory ON record_imports(memory);
CREATE TABLE IF NOT EXISTS team_heads(
 lineage TEXT PRIMARY KEY, memory INTEGER UNIQUE NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 revision TEXT NOT NULL, parent TEXT, digest TEXT, local_digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_export_copies(
 lineage TEXT PRIMARY KEY REFERENCES team_heads(lineage) ON DELETE CASCADE,
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE, revision TEXT NOT NULL, content TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS team_export_memory ON team_export_copies(memory);
CREATE TABLE IF NOT EXISTS team_last_export(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 destination TEXT NOT NULL, total INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_events(
 seq INTEGER PRIMARY KEY, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 action TEXT NOT NULL, lineage TEXT NOT NULL, revision TEXT NOT NULL,
 memory INTEGER REFERENCES memories(id) ON DELETE CASCADE, parent TEXT, digest TEXT);
CREATE INDEX IF NOT EXISTS team_history ON team_events(lineage,revision);
CREATE INDEX IF NOT EXISTS team_event_memory ON team_events(memory);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), event TEXT NOT NULL,
 state TEXT NOT NULL, action TEXT NOT NULL, records TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(task,event));
CREATE TABLE IF NOT EXISTS recall_notes(
 memory INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS examples(memory INTEGER PRIMARY KEY REFERENCES memories(id), proposed TEXT, verified TEXT);
CREATE TABLE IF NOT EXISTS checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_turns(task TEXT REFERENCES tasks(id),session TEXT,turn TEXT,transcript TEXT,agent TEXT,
 PRIMARY KEY(session,turn));
-- Version 0.5.0 development builds write this table. Keep it for processes that still run.
CREATE TABLE IF NOT EXISTS verification_runs(
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 run_id TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(memory,run_id));
CREATE TABLE IF NOT EXISTS proposed_checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alias_proposals(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 domain TEXT NOT NULL, alias TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', UNIQUE(domain,alias));
-- The new code files outside a commit when a task started, as JSON. They are not work of the task.
CREATE TABLE IF NOT EXISTS task_earlier_files(task TEXT PRIMARY KEY
 REFERENCES tasks(id) ON DELETE CASCADE, paths TEXT NOT NULL);
-- Each module that a stop hook asked an agent about. suggestion is NULL until the agent answers.
CREATE TABLE IF NOT EXISTS module_suggestions(path TEXT PRIMARY KEY,
 task TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, suggestion TEXT);
-- The latest answer of the judge for a module without a domain: a suggestion, or an error.
-- The stop hook does not read this table, so it still asks the agent that adds the module.
CREATE TABLE IF NOT EXISTS module_reviews(path TEXT PRIMARY KEY,
 suggestion TEXT, error TEXT, judged_version TEXT NOT NULL, CHECK((suggestion IS NULL)<>(error IS NULL)));
-- The modules that a judge reads now, so another UI server does not send them too.
CREATE TABLE IF NOT EXISTS module_claims(path TEXT PRIMARY KEY, claimed REAL NOT NULL);
-- The latest plan of suggested changes of the catalog, as JSON. A new plan replaces it.
CREATE TABLE IF NOT EXISTS tidy_plans(id INTEGER PRIMARY KEY CHECK(id=1), plan TEXT NOT NULL);
-- The overlaps of the catalog that the user decided to keep. other is the domain that alias also labels.
CREATE TABLE IF NOT EXISTS kept_overlaps(domain TEXT NOT NULL, alias TEXT NOT NULL, other TEXT NOT NULL,
 PRIMARY KEY(domain, alias, other));
CREATE TABLE IF NOT EXISTS capture_skips(task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
 reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 500));
CREATE TABLE IF NOT EXISTS push_candidates(memory INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS confirmed_submissions(memory INTEGER PRIMARY KEY REFERENCES push_candidates(memory) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS submit_reminders(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS summary_reminders(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS dismissed_tasks(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS restored_tasks(task TEXT PRIMARY KEY REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS task_stops(task TEXT PRIMARY KEY REFERENCES tasks(id),
 worked INTEGER NOT NULL CHECK(worked IN (0,1)));
CREATE TABLE IF NOT EXISTS proposed_reviews(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 accept INTEGER NOT NULL CHECK(accept IN (0,1)), evidence TEXT NOT NULL, record_version TEXT, record_snapshot TEXT,
 reason TEXT);
CREATE TABLE IF NOT EXISTS record_review_history(seq INTEGER PRIMARY KEY, memory INTEGER NOT NULL REFERENCES memories(id),
 event TEXT NOT NULL, accept INTEGER, evidence TEXT NOT NULL, record_version TEXT, record_snapshot TEXT,
 reason TEXT);
CREATE TABLE IF NOT EXISTS task_worktrees(task TEXT PRIMARY KEY REFERENCES tasks(id), root TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_domains(task TEXT PRIMARY KEY REFERENCES tasks(id),
 domains TEXT NOT NULL, catalog_version TEXT);
CREATE TABLE IF NOT EXISTS record_domain_reviews(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 status TEXT NOT NULL CHECK(status IN ('differs','failed')), suggestions TEXT NOT NULL,
 error TEXT, catalog_version TEXT NOT NULL, checked REAL NOT NULL);
CREATE TABLE IF NOT EXISTS domain_reviews(task TEXT PRIMARY KEY REFERENCES tasks(id),
 status TEXT NOT NULL CHECK(status IN ('differs','failed')), suggestions TEXT NOT NULL,
 error TEXT, catalog_version TEXT NOT NULL, checked REAL NOT NULL);
CREATE TABLE IF NOT EXISTS task_summaries(task TEXT PRIMARY KEY REFERENCES tasks(id),
 revision INTEGER NOT NULL, content TEXT NOT NULL, covered_turn TEXT);
-- The HEAD of the task worktree when its summary was saved. A separate table keeps the
-- positional summary insert of earlier versions working while they still run.
CREATE TABLE IF NOT EXISTS summary_heads(task TEXT PRIMARY KEY REFERENCES tasks(id),
 head TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS milestone_assessments(id INTEGER PRIMARY KEY,
 task TEXT NOT NULL REFERENCES tasks(id), title TEXT NOT NULL, evidence TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('passed','partial','blocked')),
 summary_revision INTEGER NOT NULL, code_snapshot TEXT NOT NULL, turn_revision INTEGER NOT NULL,
 UNIQUE(task,title,evidence,status,summary_revision,code_snapshot,turn_revision));
CREATE TABLE IF NOT EXISTS summary_drafts(task TEXT PRIMARY KEY REFERENCES tasks(id),
 status TEXT NOT NULL CHECK(status IN ('running','ready','failed')), started REAL NOT NULL,
 base_revision INTEGER, covered_turn TEXT, proposal TEXT, error TEXT, domain_suggestions TEXT, push_head TEXT);
-- The latest summary that a draft saved. run names the draft, and previous holds the replaced summary.
-- An earlier version that still runs can delete a task, so its row goes with the task.
CREATE TABLE IF NOT EXISTS automatic_summaries(task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
 run REAL NOT NULL, revision INTEGER NOT NULL, previous TEXT, warning TEXT);
CREATE TABLE IF NOT EXISTS summary_push_events(task TEXT REFERENCES tasks(id),
 session TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(task,session,event));
CREATE TABLE IF NOT EXISTS summary_pushes(task TEXT PRIMARY KEY REFERENCES tasks(id),
 review TEXT REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS review_turns(task TEXT NOT NULL REFERENCES tasks(id),
 session TEXT NOT NULL, turn TEXT NOT NULL, head TEXT NOT NULL, committed_tree TEXT, tree TEXT NOT NULL,
 requested INTEGER NOT NULL DEFAULT 0, tree_without_catalog TEXT, summary_revision INTEGER,
 PRIMARY KEY(session,turn));
CREATE TABLE IF NOT EXISTS change_reviews(task TEXT PRIMARY KEY REFERENCES tasks(id),
 source_task TEXT REFERENCES tasks(id) ON DELETE SET NULL, tree TEXT NOT NULL,
 turn_revision INTEGER NOT NULL, commit_hash TEXT);
CREATE INDEX IF NOT EXISTS host_turns_task ON host_turns(task);
CREATE INDEX IF NOT EXISTS change_reviews_source ON change_reviews(source_task);
CREATE TABLE IF NOT EXISTS task_heads(task TEXT PRIMARY KEY REFERENCES tasks(id), head TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lookup_coverage(task TEXT REFERENCES tasks(id), event TEXT NOT NULL,
 in_scope_records INTEGER NOT NULL CHECK(in_scope_records>=0), PRIMARY KEY(task,event));
CREATE TABLE IF NOT EXISTS source_proposals(
 memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, decision TEXT NOT NULL, PRIMARY KEY(memory,fingerprint));
CREATE TABLE IF NOT EXISTS record_sources(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 source TEXT NOT NULL, part INTEGER NOT NULL CHECK(part>=0));
CREATE INDEX IF NOT EXISTS record_sources_source ON record_sources(source,part);
"""
    + RECORD_DUPLICATES_SCHEMA
    + SOURCE_LINES_SCHEMA
    + RECORD_REPLACEMENTS_SCHEMA
    + AUTOMATIC_CHECKS_SCHEMA
    + """
CREATE INDEX IF NOT EXISTS memories_task ON memories(task);
CREATE INDEX IF NOT EXISTS memories_text ON memories(text);
CREATE INDEX IF NOT EXISTS events_task_seq ON events(task,seq);
CREATE INDEX IF NOT EXISTS events_state ON events(state);
CREATE TABLE IF NOT EXISTS lookup_dates(
 lookup INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
 created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TRIGGER IF NOT EXISTS lookup_recorded AFTER INSERT ON events BEGIN
 INSERT INTO lookup_dates(lookup) VALUES(new.seq);
END;
CREATE TABLE IF NOT EXISTS task_origin(
 task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, started TEXT, agent TEXT);
CREATE TRIGGER IF NOT EXISTS task_started AFTER INSERT ON tasks BEGIN
 INSERT INTO task_origin(task,started) VALUES(new.id,CURRENT_TIMESTAMP);
END;
CREATE TABLE IF NOT EXISTS memory_activity(
 seq INTEGER PRIMARY KEY, memory INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 action TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS activity_memory ON memory_activity(memory,action);
-- The exit code and the end of the output of a 'check failed' activity.
CREATE TABLE IF NOT EXISTS check_failures(
 seq INTEGER PRIMARY KEY REFERENCES memory_activity(seq) ON DELETE CASCADE,
 exit_code INTEGER NOT NULL, output TEXT NOT NULL);
"""
    + CHECK_VERDICTS_SCHEMA
    + """;
-- The domains of each catalog version that a store opened with.
CREATE TABLE IF NOT EXISTS catalog_nodes(catalog_version TEXT PRIMARY KEY, nodes TEXT NOT NULL);
-- The judged catalog versions whose change is settled. judged is 0 without a judge run,
-- or the time of the latest claim of the automatic judge run.
-- The domains that an automatic judge check replaced, for one Undo. applied holds the new ones.
-- reasons maps each new domain to the reason of the judge.
CREATE TABLE IF NOT EXISTS automatic_domain_changes(
 memory INTEGER PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
 previous TEXT NOT NULL, applied TEXT NOT NULL, changed REAL NOT NULL, reasons TEXT);
CREATE TABLE IF NOT EXISTS catalog_checks(
 judged_version TEXT PRIMARY KEY, judged INTEGER NOT NULL);
-- The memories that the automatic judge run of a catalog version picked.
CREATE TABLE IF NOT EXISTS catalog_check_claims(judged_version TEXT NOT NULL,
 memory INTEGER NOT NULL, PRIMARY KEY(judged_version, memory));
CREATE TRIGGER IF NOT EXISTS check_saved AFTER INSERT ON checks BEGIN
 INSERT INTO memory_activity(memory,action) VALUES(new.memory,'check saved');
END;
CREATE TRIGGER IF NOT EXISTS check_replaced AFTER UPDATE ON checks BEGIN
 INSERT INTO memory_activity(memory,action) VALUES(new.memory,'check saved');
END;
CREATE TRIGGER IF NOT EXISTS memory_submitted AFTER INSERT ON memories BEGIN
 INSERT INTO memory_activity(memory,action) VALUES(new.id,'submitted');
END;
CREATE TRIGGER IF NOT EXISTS memory_verified AFTER UPDATE OF proof ON memories WHEN new.status='active' BEGIN
 INSERT INTO memory_activity(memory,action) VALUES(new.id,'verified');
END;
"""
    + MEMORY_CHANGED_TRIGGER
    + """CREATE TRIGGER IF NOT EXISTS index_new_example AFTER INSERT ON examples WHEN new.verified IS NOT NULL BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||char(10)||new.verified WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS index_changed_example AFTER UPDATE OF verified ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||coalesce(char(10)||new.verified,'') WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS unindex_example AFTER DELETE ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=old.memory) WHERE rowid=old.memory;
END;
"""
)


# The user dismissed these tasks, or they are chat-only.
# A chat-only task ended turns and never changed or committed files. It stays
# dismissed until the user restores it.
DISMISSED_TASKS = """SELECT task FROM dismissed_tasks
UNION SELECT task FROM task_stops
 WHERE worked=0 AND task NOT IN (SELECT task FROM restored_tasks)"""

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


def store_summary(folder: Path) -> StoreSummary:
    """Count records by status and pending alias proposals.

    The key held counts the candidates that wait behind a newer draft.

    Read without the Store class, because a store without a project record has no
    known repository. The read creates no file.
    """
    summary = StoreSummary(
        by_status={s: 0 for s in STATUSES},
        pending_aliases=0,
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
        if "record_replacements" in tables:
            held = db.execute(f"SELECT count(*) FROM ({HELD_DRAFTS})").fetchone()[0]
            if held:
                # These drafts need no decision now, so no candidate count includes them.
                summary["by_status"]["candidate"] -= held
                summary["by_status"]["held"] = held
        if "alias_proposals" in tables:
            summary["pending_aliases"] = db.execute(
                "SELECT count(*) FROM alias_proposals WHERE status='pending'"
            ).fetchone()[0]
    finally:
        db.close()
    return summary


def remove_task_verdicts(db: sqlite3.Connection) -> None:
    """Preserve task worktrees and remove historical verdicts and costs atomically."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("verdict_contexts", "verdict_worktrees"):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "root" in columns:
                db.execute(
                    f"""INSERT INTO task_worktrees(task,root)
                    SELECT task,root FROM {table} WHERE root IS NOT NULL
                    ON CONFLICT(task) DO NOTHING"""
                )
            db.execute(f"DROP TABLE IF EXISTS {table}")
        for table in (
            "verdict_dates",
            "verdict_history",
            "verdict_reminders",
            "proposed_outcomes",
            "outcomes",
            "costs",
        ):
            db.execute(f"DROP TABLE IF EXISTS {table}")


def migrate_summary_pushes(db: sqlite3.Connection) -> None:
    """Add the review that a push belongs to. An older push has none."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(summary_pushes)")}
        if "review" not in columns:
            db.execute(
                "ALTER TABLE summary_pushes ADD COLUMN review TEXT REFERENCES tasks(id)"
            )


def migrate_record_scope_catalogs(db: sqlite3.Connection, version: str) -> None:
    """Keep the catalog version of the scopes of each record.

    The table starts with every existing record at the current catalog, because
    an older store has no history of its catalog.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_scope_catalogs'"
        ).fetchone():
            return
        db.execute(
            """CREATE TABLE record_scope_catalogs(memory INTEGER PRIMARY KEY
            REFERENCES memories(id), catalog_version TEXT NOT NULL)"""
        )
        db.execute(
            "INSERT INTO record_scope_catalogs SELECT id,? FROM memories", (version,)
        )


def has_judged_catalogs(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='judged_catalogs'"
        ).fetchone()
    )


def note_judged_catalogs(db: sqlite3.Connection, versions: dict[str, str]) -> None:
    """Keep the judged version of each catalog version.

    Records keep the full catalog version, because an older process that is still
    running writes and compares it.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """CREATE TABLE IF NOT EXISTS judged_catalogs(
            catalog_version TEXT PRIMARY KEY, judged_version TEXT NOT NULL)"""
        )
        db.executemany(
            "INSERT OR REPLACE INTO judged_catalogs VALUES(?,?)", versions.items()
        )


def migrate_task_domains(db: sqlite3.Connection) -> None:
    """Add the catalog version of confirmed domains. An older row has none."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(task_domains)")}
        if "catalog_version" not in columns:
            db.execute("ALTER TABLE task_domains ADD COLUMN catalog_version TEXT")


def migrate_summary_drafts(db: sqlite3.Connection) -> None:
    """Add the later columns of a draft. Only earlier versions use the domain suggestions."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(summary_drafts)")}
        if "domain_suggestions" not in columns:
            db.execute("ALTER TABLE summary_drafts ADD COLUMN domain_suggestions TEXT")
        if "push_head" not in columns:
            db.execute("ALTER TABLE summary_drafts ADD COLUMN push_head TEXT")


def migrate_automatic_domain_reasons(db: sqlite3.Connection) -> None:
    """Add the reasons of the judge to an automatic domain change. An older change has none."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {
            row[1] for row in db.execute("PRAGMA table_info(automatic_domain_changes)")
        }
        if "reasons" not in columns:
            db.execute("ALTER TABLE automatic_domain_changes ADD COLUMN reasons TEXT")


def migrate_judge_reasons(db: sqlite3.Connection) -> None:
    """Add the reason to memory reviews and their history.

    An older proposal has none. The inserts name their columns, so an earlier
    version that still runs keeps working.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table in (
            "proposed_reviews",
            "record_review_history",
        ):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "reason" not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN reason TEXT")


def migrate_task_summaries(db: sqlite3.Connection) -> None:
    """Move a head column of task_summaries to summary_heads.

    One version added that column. An earlier version that still runs inserts
    summaries by position, and the extra column breaks that insert.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(task_summaries)")}
        if "head" in columns:
            db.execute(
                """INSERT OR IGNORE INTO summary_heads
                SELECT task,head FROM task_summaries WHERE head IS NOT NULL"""
            )
            db.execute("ALTER TABLE task_summaries DROP COLUMN head")


def migrate_host_agents(db: sqlite3.Connection) -> None:
    """Keep the original row IDs. Only infer the agent for a single legacy session."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "agent" not in {
            row[1] for row in db.execute("PRAGMA table_info(host_turns)")
        }:
            db.execute("ALTER TABLE host_turns ADD COLUMN agent TEXT")
            db.execute("""UPDATE host_turns SET agent=(SELECT agent FROM task_origin o
                WHERE o.task=host_turns.task) WHERE task IN
                (SELECT task FROM host_turns GROUP BY task HAVING count(DISTINCT session)=1)""")


def migrate_review_turns(db: sqlite3.Connection) -> None:
    """Add the contents without the domain catalog and the summary revision.

    An older turn has neither.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(review_turns)")}
        if "tree_without_catalog" not in columns:
            db.execute("ALTER TABLE review_turns ADD COLUMN tree_without_catalog TEXT")
        if "summary_revision" not in columns:
            db.execute("ALTER TABLE review_turns ADD COLUMN summary_revision INTEGER")


def migrate_review_versions(db: sqlite3.Connection) -> None:
    """Add assessed record versions without changing existing recommendations."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(proposed_reviews)")}
        if "record_version" not in columns:
            db.execute("ALTER TABLE proposed_reviews ADD COLUMN record_version TEXT")

        for table in ("proposed_reviews", "record_review_history"):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "review_head" not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN review_head TEXT")
            if "needs_verification" not in columns:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN needs_verification INTEGER NOT NULL DEFAULT 0 "
                    "CHECK(needs_verification IN (0,1) AND (needs_verification=0 OR accept=0))"
                )
            if "record_snapshot" not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN record_snapshot TEXT")


def migrate_record_revisions(db: sqlite3.Connection) -> None:
    """Keep ordinary claim deduplication while allowing linked revision candidates."""
    if db.in_transaction:
        raise ValueError(
            "Finish the current transaction before migrating record revisions."
        )
    columns = {row[1] for row in db.execute("PRAGMA table_info(memories)")}
    legacy_columns = {
        "id",
        "task",
        "text",
        "evidence",
        "revision",
        "scopes",
        "kind",
        "status",
        "pinned",
        "previous",
        "replaced_by",
        "proof",
    }
    revision_columns = {"revision_of", "revision_source_version"}
    if columns not in (
        legacy_columns,
        legacy_columns | revision_columns,
        legacy_columns | revision_columns | {"is_revision"},
    ):
        raise ValueError("Cannot migrate unknown memory columns.")
    index = db.execute(
        "SELECT tbl_name,sql FROM sqlite_master WHERE type='index' AND name='ordinary_memory_claim'"
    ).fetchone()
    if index is not None:
        indexed_columns = [
            row[2] for row in db.execute("PRAGMA index_info(ordinary_memory_claim)")
        ]
        unique = any(
            row[1] == "ordinary_memory_claim" and row[2] == 1
            for row in db.execute("PRAGMA index_list(memories)")
        )
        if (
            not unique
            or index[0] != "memories"
            or indexed_columns != ["task", "text"]
            or not any(
                " ".join(index[1].upper().split()).endswith(predicate)
                for predicate in ("WHERE REVISION_OF IS NULL", "WHERE IS_REVISION=0")
            )
        ):
            raise ValueError("Cannot replace an incompatible ordinary memory index.")
        if "is_revision" in columns and " ".join(index[1].upper().split()).endswith(
            "WHERE IS_REVISION=0"
        ):
            return
    foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
    legacy_alter = db.execute("PRAGMA legacy_alter_table").fetchone()[0]
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("PRAGMA legacy_alter_table=ON")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Recheck after obtaining the writer lock for concurrent openers.
            columns = {row[1] for row in db.execute("PRAGMA table_info(memories)")}
            if not revision_columns <= columns:
                objects = [
                    row[0]
                    for row in db.execute("""SELECT sql FROM sqlite_master
                    WHERE tbl_name='memories' AND type IN ('index','trigger') AND sql IS NOT NULL""")
                ]
                db.execute(
                    MEMORIES_SCHEMA.replace(
                        "IF NOT EXISTS memories(", "memories_revision_migration("
                    )
                )
                names = ",".join(sorted(legacy_columns))
                db.execute(
                    f"INSERT INTO memories_revision_migration({names}) SELECT {names} FROM memories"
                )
                db.execute("DROP TABLE memories")
                db.execute("ALTER TABLE memories_revision_migration RENAME TO memories")
                for sql in objects:
                    db.execute(sql)
            columns = {row[1] for row in db.execute("PRAGMA table_info(memories)")}
            if "is_revision" not in columns:
                db.execute(
                    "ALTER TABLE memories ADD COLUMN is_revision INTEGER NOT NULL DEFAULT 0 CHECK(is_revision IN (0,1))"
                )
            db.execute(
                "UPDATE memories SET is_revision=1 WHERE revision_of IS NOT NULL"
            )
            db.execute("DROP INDEX IF EXISTS ordinary_memory_claim")
            db.execute(
                "CREATE UNIQUE INDEX ordinary_memory_claim ON memories(task,text) WHERE is_revision=0"
            )
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError(
                    "Record revision migration found invalid foreign keys."
                )
    finally:
        db.execute(f"PRAGMA legacy_alter_table={legacy_alter}")
        db.execute(f"PRAGMA foreign_keys={foreign_keys}")


def migrate_record_duplicates(db: sqlite3.Connection) -> None:
    """Add the delete cascade to a record_duplicates table that one version made without it."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if any(
            row[3] == "memory" and row[6] == "CASCADE"
            for row in db.execute("PRAGMA foreign_key_list(record_duplicates)")
        ):
            return
        if db.execute(
            """SELECT 1 FROM record_duplicates
            WHERE memory NOT IN (SELECT id FROM memories) LIMIT 1"""
        ).fetchone():
            raise ValueError(
                "Cannot migrate record_duplicates: a row names a record that does not exist."
            )
        db.execute("ALTER TABLE record_duplicates RENAME TO record_duplicates_old")
        db.execute(RECORD_DUPLICATES_SCHEMA)
        db.execute(
            """INSERT INTO record_duplicates SELECT memory,duplicate,similarity
            FROM record_duplicates_old"""
        )
        db.execute("DROP TABLE record_duplicates_old")


# From this generation, an accepted alias stays in the store until a promotion.
LOCAL_ALIAS_GENERATION = 4


def migrate_accepted_aliases(
    db: sqlite3.Connection, read_nodes: Callable[[], dict[str, dict[str, Any]]]
) -> None:
    """Keep the catalog file as the source of each alias that 0.5.0 accepted.

    0.5.0 wrote an accepted alias to the file. An alias that the file holds becomes promoted,
    so a later removal from the file removes it. An alias that left the file waits for the user.
    Later versions keep an accepted alias in the store, so their rows stay.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM schema_checks WHERE id>=?", (LOCAL_ALIAS_GENERATION,)
        ).fetchone():
            return
        # 0.5.0 writes the file before it commits an acceptance, so read the file in the transaction.
        disk_nodes = read_nodes()
        accepted = db.execute(
            "SELECT id,domain,alias FROM alias_proposals WHERE status='accepted'"
        ).fetchall()
        db.executemany(
            "UPDATE alias_proposals SET status=? WHERE id=?",
            [
                (
                    "promoted"
                    if alias in disk_nodes.get(domain, {}).get("aliases", [])
                    else "pending",
                    proposal,
                )
                for proposal, domain, alias in accepted
            ],
        )


def migrate_check_verdicts(db: sqlite3.Connection) -> None:
    """Allow the unrelated verdict in a check_verdicts table that one version made without it."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        (sql,) = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='check_verdicts'"
        ).fetchone()
        if "'unrelated'" in sql:
            return
        db.execute("ALTER TABLE check_verdicts RENAME TO check_verdicts_old")
        db.execute(CHECK_VERDICTS_SCHEMA)
        db.execute(
            """INSERT INTO check_verdicts SELECT seq,verdict,reason,command,checked
            FROM check_verdicts_old"""
        )
        db.execute("DROP TABLE check_verdicts_old")


def migrate_record_ids(db: sqlite3.Connection) -> None:
    """Keep a permanent allocation high-water mark after records are purged."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO record_id_sequence SELECT 1,coalesce(max(id),0) FROM memories"
        )
        db.execute(
            "UPDATE record_id_sequence SET value=max(value,(SELECT coalesce(max(id),0) FROM memories)) WHERE singleton=1"
        )


def session_tasks(folder: Path, sessions: set[str]) -> dict[str, list[str]]:
    """Match recorded host turns, including tasks with a custom name."""
    with closing(
        sqlite3.connect(
            (folder / STORE_FILE).as_uri() + "?mode=ro", uri=True, timeout=1
        )
    ) as db:
        tables = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"host_turns", "task_origin"} <= tables:
            return {}
        columns = {r[1] for r in db.execute("PRAGMA table_info(host_turns)")}
        recorded = "h.agent" if "agent" in columns else "NULL"
        # Older writers can still add turns after the migration.
        turns = f"""SELECT h.rowid AS revision,h.session,coalesce({recorded},o.agent) AS agent,h.task
            FROM host_turns h LEFT JOIN task_origin o ON o.task=h.task
            WHERE {recorded} IS NOT NULL OR h.task IN
            (SELECT task FROM host_turns GROUP BY task HAVING count(DISTINCT session)=1)"""
        sql = f"WITH turns AS ({turns}) SELECT session,agent,task FROM turns"
        if "change_reviews" in tables:
            sql += """ UNION SELECT h.session,h.agent,c.task FROM change_reviews c
                JOIN turns h ON h.revision=c.turn_revision AND h.task=c.source_task"""
        result: dict[str, list[str]] = {}
        for sid, agent, task in db.execute(sql + " ORDER BY 3"):
            key = f"{'agy' if agent == 'antigravity' else agent}:{sid}"
            if key in sessions and task not in result.setdefault(key, []):
                result[key].append(task)
        return result


class TaskMemory(TypedDict):
    delivered: list[int]
    created: list[int]
    verified: list[int]
    candidates: list[int]


def task_memory(folder: Path, tasks: set[str]) -> dict[str, TaskMemory]:
    """Read counts from the events and the current state of each memory."""
    result = {
        task: TaskMemory(delivered=[], created=[], verified=[], candidates=[])
        for task in tasks
    }
    if not tasks:
        return result
    args = (json.dumps(sorted(tasks)),)
    with closing(
        sqlite3.connect(
            (folder / STORE_FILE).as_uri() + "?mode=ro", uri=True, timeout=1
        )
    ) as db:
        db.execute("BEGIN")
        held = set()
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='record_replacements'"
        ).fetchone():
            held = {row[0] for row in db.execute(HELD_DRAFTS)}
        for task, mid in db.execute(
            """SELECT DISTINCT e.task,j.value FROM events e,json_each(e.records) j
          WHERE e.task IN (SELECT value FROM json_each(?)) ORDER BY e.task,j.value""",
            args,
        ):
            result[task]["delivered"].append(mid)
        for task, mid, status in db.execute(
            """SELECT task,id,status FROM memories
          WHERE task IN (SELECT value FROM json_each(?)) ORDER BY id""",
            args,
        ):
            result[task]["created"].append(mid)
            if status == "active":
                result[task]["verified"].append(mid)
            elif status == "candidate" and mid not in held:
                result[task]["candidates"].append(mid)
    return result


class RelatedMemory(TypedDict):
    id: int
    claim: str
    domain: str


def related_memories(folder: Path, domains: set[str]) -> list[RelatedMemory]:
    """Return up to three active claims for each requested domain."""
    if not domains:
        return []
    with closing(
        sqlite3.connect(
            (folder / STORE_FILE).as_uri() + "?mode=ro", uri=True, timeout=1
        )
    ) as db:
        return [
            RelatedMemory(id=mid, claim=text, domain=domain)
            for mid, text, domain in db.execute(
                """
            WITH ranked AS (SELECT m.id,substr(m.text,1,160) AS claim,j.value AS domain,
              row_number() OVER (PARTITION BY j.value ORDER BY m.pinned DESC,m.id DESC) AS position
              FROM memories m,json_each(m.scopes) j
              WHERE m.status='active' AND j.value IN (SELECT value FROM json_each(?)))
            SELECT id,claim,domain FROM ranked WHERE position<=3 ORDER BY position,3""",
                (json.dumps(sorted(domains)),),
            )
        ]


def migrate_memory_activity(db: sqlite3.Connection) -> None:
    """Earlier stores recorded every unfamiliar status as an activation."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memory_changed'"
        ).fetchone()
        if row and "'returned to review'" not in row[0]:
            db.execute("DROP TRIGGER memory_changed")
            db.execute(MEMORY_CHANGED_TRIGGER)
