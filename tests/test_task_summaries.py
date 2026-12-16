import json
import sqlite3
import subprocess
from contextlib import closing
from unittest.mock import patch

from test_store import ProjectFixture
from mem_construct.memory.application.store import Store
from mem_construct.memory.infrastructure.database import remove_task_verdicts
from mem_construct.memory.domain.tasks import SummaryChangedError, TaskSummaryContent
from mem_construct.memory.application import store_summaries
from mem_construct.workspace.infrastructure.project import (
    code_snapshot,
    worktree_content,
)


def summary():
    return TaskSummaryContent(
        title="Improve caller history",
        goal="Keep context across turns.",
        current_state="The implementation is in progress.",
        decisions=["Keep one summary."],
        changes=[],
        validation=[],
        remaining=["Check the UI."],
    )


class TaskSummaryTests(ProjectFixture):
    def test_summary_retries_and_reopen_preserve_revision(self):
        first = self.s.update_task_summary("old", summary(), "turn-1")
        self.assertEqual(first["revision"], 1)
        self.assertEqual(self.s.update_task_summary("old", summary(), "turn-1"), first)
        self.assertEqual(
            self.s.update_task_summary("old", summary(), "turn-2")["revision"], 2
        )
        with closing(Store(self.root, vectors=False)) as reopened:
            self.assertEqual(reopened.task_summary("old")["covered_turn"], "turn-2")
            self.assertIsNone(reopened.task_summary("new"))
            self.assertEqual(
                reopened.db.execute("SELECT count(*) FROM memories").fetchone()[0], 0
            )
        invalid = summary()
        invalid["validation"] = [""]
        with self.assertRaises(ValueError):
            self.s.update_task_summary("old", invalid)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.s.update_task_summary("missing", summary())

    def test_a_nested_repository_without_a_commit_is_not_in_the_tree(self):
        (self.root / "a.txt").write_text("1\n")
        before = worktree_content(self.root).tree
        subprocess.run(["git", "init", "-q", str(self.root / "vendor")], check=True)
        # Git cannot add this repository, so the tree stays as it was.
        self.assertEqual(worktree_content(self.root).tree, before)
        (self.root / "b.txt").write_text("2\n")
        self.assertNotEqual(worktree_content(self.root).tree, before)

    def test_summary_draft_waits_for_apply_and_one_run_at_a_time(self):
        run = self.s.claim_summary_draft("old")
        self.assertIsNotNone(run)
        self.assertIsNone(self.s.claim_summary_draft("old"))
        self.assertEqual(self.s.summary_draft("old")["status"], "running")
        self.s.save_summary_draft("old", run, summary(), 0, "turn-3", [])
        draft = self.s.summary_draft("old")
        self.assertEqual(
            (draft["status"], draft["proposal"], draft["started"]),
            ("ready", summary(), run),
        )
        self.assertIsNone(self.s.task_summary("old"))
        self.assertFalse(draft["stale"])

        applied = self.s.apply_summary_draft("old", run)
        self.assertEqual((applied["revision"], applied["covered_turn"]), (1, "turn-3"))
        self.assertIsNone(self.s.summary_draft("old"))
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.s.apply_summary_draft("old", run)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.s.claim_summary_draft("missing")

    def test_summary_draft_refuses_a_changed_summary_and_reports_stops(self):
        run = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", run, summary(), 0, None, [])
        self.s.update_task_summary("old", summary(), "turn-1")
        self.assertTrue(self.s.summary_draft("old")["stale"])
        with self.assertRaises(SummaryChangedError):
            self.s.apply_summary_draft("old", run)
        self.assertEqual(self.s.summary_draft("old")["status"], "ready")
        self.s.discard_summary_draft("old", run)
        self.assertIsNone(self.s.summary_draft("old"))

        run = self.s.claim_summary_draft("old")
        self.s.fail_summary_draft("old", run, "Codex failed.")
        self.assertEqual(self.s.summary_draft("old")["error"], "Codex failed.")
        self.assertIsNotNone(self.s.claim_summary_draft("old"))
        later = (
            store_summaries.time.time() + store_summaries.SUMMARY_DRAFT_TIMEOUT_SECONDS
        )
        with patch.object(store_summaries.time, "time", return_value=later):
            self.assertEqual(self.s.summary_draft("old")["status"], "failed")
            self.assertEqual(self.s.claim_summary_draft("old"), later)
        self.assertIn(
            "summary_drafts", self.s.task_deletion_preview("old")["owned_counts"]
        )

    def test_a_later_run_replaces_an_older_run_and_its_draft(self):
        reviewed = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", reviewed, summary(), 0, None, [])
        later = reviewed + 1
        with patch.object(store_summaries.time, "time", return_value=later):
            self.assertEqual(self.s.claim_summary_draft("old"), later)
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.s.apply_summary_draft("old", reviewed)
        self.s.discard_summary_draft("old", reviewed)
        self.assertEqual(self.s.summary_draft("old")["status"], "running")

        self.s.save_summary_draft("old", reviewed, summary(), 0, None, [])
        self.s.fail_summary_draft("old", reviewed, "Old run failed.")
        draft = self.s.summary_draft("old")
        self.assertEqual((draft["status"], draft["error"]), ("running", None))
        self.s.save_summary_draft("old", later, summary(), 0, None, [])
        self.assertEqual(self.s.summary_draft("old")["status"], "ready")

    def test_a_push_keeps_the_review_of_its_turn(self):
        self.assertIsNone(self.s.pushed_review("old"))
        self.s.record_summary_push("old")
        self.s.pin_summary_push("old", "old")
        # A later turn opens another review. The push still belongs to the first.
        self.s.db.execute(
            "INSERT INTO change_reviews(task,source_task,tree,turn_revision) VALUES('new','old','t',0)"
        )
        self.assertEqual(self.s.latest_review_task("old"), "new")
        self.s.pin_summary_push("old", "new")
        self.assertEqual(self.s.pushed_review("old"), "old")
        # A new push belongs to the latest review.
        self.s.record_summary_push("old")
        self.assertEqual(self.s.pushed_review("old"), "new")

    def test_a_push_replaces_a_run_once_even_in_the_same_clock_tick(self):
        with patch.object(store_summaries.time, "time", return_value=123.0):
            old = self.s.claim_summary_draft("old")
            self.s.record_summary_push("old")
            new = self.s.claim_summary_draft("old", push_from="old")
            self.assertGreater(new, old)
            self.assertIsNone(self.s.claim_summary_draft("old", push_from="old"))
        self.s.save_summary_draft("old", old, summary(), 0, None, [])
        self.assertTrue(self.s.summary_draft_running("old", new))

    def test_a_new_turn_invalidates_a_draft_but_respects_pinned_reviews(self):
        self.s.record_host_turn("old", "session", "first", None)
        run = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", run, summary(), 0, "first", [])
        self.s.record_host_turn("old", "session", "second", None)
        self.assertTrue(self.s.summary_draft("old")["stale"])
        with self.assertRaises(SummaryChangedError):
            self.s.apply_summary_draft("old", run)
        self.assertIsNone(self.s.task_summary("old"))
        with self.s.db:
            self.s.db.execute(
                """INSERT INTO change_reviews(task,source_task,tree,turn_revision)
                SELECT 'old','old','tree',rowid FROM host_turns WHERE turn='first'"""
            )
        self.assertFalse(self.s.summary_draft("old")["stale"])
        self.assertEqual(
            self.s.apply_summary_draft("old", run)["covered_turn"], "first"
        )

    def test_older_summary_pushes_get_a_review_column(self):
        self.s.db.executescript(
            """DROP TABLE summary_pushes;
            CREATE TABLE summary_pushes(task TEXT PRIMARY KEY REFERENCES tasks(id));
            INSERT INTO summary_pushes(task) VALUES('old');"""
        )
        with closing(Store(self.root, vectors=False)) as reopened:
            self.assertEqual(reopened.pushed_review("old"), "old")

    def test_older_summary_drafts_get_a_domain_suggestions_column(self):
        self.s.db.executescript(
            """DROP TABLE summary_drafts;
            CREATE TABLE summary_drafts(task TEXT PRIMARY KEY REFERENCES tasks(id),
             status TEXT NOT NULL CHECK(status IN ('running','ready','failed')),
             started REAL NOT NULL, base_revision INTEGER, covered_turn TEXT,
             proposal TEXT, error TEXT);"""
        )
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO summary_drafts VALUES('old','ready',1,0,NULL,?,NULL)",
                (json.dumps(summary()),),
            )
        with closing(Store(self.root, vectors=False)) as reopened:
            draft = reopened.summary_draft("old")
            self.assertEqual(draft["proposal"], summary())
            self.assertIsNone(draft["domain_suggestions"])
            run = reopened.claim_summary_draft("old")
            reopened.save_summary_draft(
                "old", run, summary(), 0, None, [{"id": "b", "reason": "Billing."}]
            )
            self.assertEqual(
                reopened.summary_draft("old")["domain_suggestions"],
                [{"id": "b", "reason": "Billing."}],
            )

    def test_a_summary_head_column_moves_to_its_own_table(self):
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t"]
            + ["commit", "--allow-empty", "-qm", "First"],
            check=True,
        )
        self.s.update_task_summary("old", summary())
        head = self.s.head()
        # One version kept the HEAD in a column of task_summaries.
        with self.s.db:
            self.s.db.execute("DELETE FROM summary_heads")
            self.s.db.execute("ALTER TABLE task_summaries ADD COLUMN head TEXT")
            self.s.db.execute("UPDATE task_summaries SET head=?", (head,))
        with closing(Store(self.root, vectors=False)) as reopened:
            columns = {
                row[1]
                for row in reopened.db.execute("PRAGMA table_info(task_summaries)")
            }
            self.assertNotIn("head", columns)
            moved = reopened.db.execute(
                "SELECT head FROM summary_heads WHERE task='old'"
            ).fetchone()
            self.assertEqual(moved["head"], head)
            # An earlier version that still runs inserts a summary by position.
            with reopened.db:
                reopened.db.execute(
                    "INSERT INTO task_summaries VALUES('new',1,?,NULL)",
                    (json.dumps(summary()),),
                )
            self.assertEqual(reopened.task_summary("new")["revision"], 1)

    def test_a_new_summary_revision_replaces_its_head(self):
        self.s.update_task_summary("old", summary())
        # The fixture repository has no commit, so the summary has no HEAD.
        self.assertIsNone(
            self.s.db.execute("SELECT head FROM summary_heads").fetchone()
        )
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t"]
            + ["commit", "--allow-empty", "-qm", "First"],
            check=True,
        )
        self.s.update_task_summary("old", {**summary(), "title": "Newer"})
        row = self.s.db.execute(
            "SELECT head FROM summary_heads WHERE task='old'"
        ).fetchone()
        self.assertEqual(row["head"], self.s.head())
        # A deletion removes the HEAD with the summary.
        self.assertIn(
            "summary_heads", self.s.task_deletion_preview("old")["owned_counts"]
        )

    def test_older_task_domains_get_a_catalog_version_column(self):
        self.s.db.executescript(
            """DROP TABLE task_domains;
            CREATE TABLE task_domains(task TEXT PRIMARY KEY REFERENCES tasks(id),
             domains TEXT NOT NULL);
            INSERT INTO task_domains VALUES('old','["b"]');"""
        )
        with closing(Store(self.root, vectors=False)) as reopened:
            old = next(t for t in reopened.task_list() if t["id"] == "old")
            self.assertEqual(old["confirmed_domains"], ["b"])
            self.assertTrue(old["domains_catalog_changed"])
            reopened.confirm_task_domains("old", ["b"])
            old = next(t for t in reopened.task_list() if t["id"] == "old")
            self.assertFalse(old["domains_catalog_changed"])

    def test_milestones_are_immutable_and_do_not_record_a_verdict(self):
        first = self.s.record_milestone("old", "UI", "UI checks pass.", "passed")
        self.assertEqual(
            self.s.record_milestone("old", "UI", "UI checks pass.", "passed"), first
        )
        self.s.update_task_summary("old", summary())
        second = self.s.record_milestone("old", "UI", "UI checks pass.", "passed")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.s.task_milestones("old"), [first, second])
        self.assertEqual(self.s.task_milestones("new"), [])
        self.assertEqual(
            self.s.db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='policy'"
            ).fetchone()[0],
            0,
        )
        with self.assertRaises(ValueError):
            self.s.record_milestone("old", "UI", "Evidence.", "unknown")

    def test_snapshot_covers_tracked_staged_and_untracked_changes(self):
        path = self.root / "source.py"
        path.write_text("original\n")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.email=a@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "-qm",
                "Initial",
            ],
            check=True,
        )
        original = code_snapshot(self.root)
        path.write_text("working\n")
        working = code_snapshot(self.root)
        self.assertNotEqual(original, working)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.assertNotEqual(working, code_snapshot(self.root))
        untracked = self.root / "new.py"
        untracked.write_text("one\n")
        one = code_snapshot(self.root)
        untracked.write_text("two\n")
        self.assertNotEqual(one, code_snapshot(self.root))

    def test_summary_limits_reject_oversize_payload_without_changing_revision(self):
        first = self.s.update_task_summary("old", summary())
        oversized = summary()
        oversized["goal"] = "x" * 24000
        with self.assertRaisesRegex(ValueError, "serialized task summary"):
            self.s.update_task_summary("old", oversized)
        with self.assertRaisesRegex(ValueError, "covered turn identifier"):
            self.s.update_task_summary("old", summary(), "x" * 201)
        self.assertEqual(self.s.task_summary("old"), first)

    def test_summary_evidence_without_git(self) -> None:
        self.s.record_host_turn("old", "session", "turn-1", "/missing/transcript.jsonl")
        with patch.object(self.s, "_validate_worktree", side_effect=AssertionError):
            pending = self.s.summary_evidence("old")
        self.assertEqual(pending["covered_turn"], "turn-1")
        self.assertEqual(pending["transcripts"], ["/missing/transcript.jsonl"])
        self.assertEqual(pending["worktree_root"], str(self.s.root))
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.s.summary_evidence("unknown")

    def test_summary_apply_checks_revision_and_keeps_captured_turn(self):
        self.s.record_host_turn("old", "session", "turn-1", None)
        proposal = self.s.summary_evidence("old")
        self.s.record_host_turn("old", "session", "turn-2", None)
        first = self.s.update_task_summary(
            "old", summary(), proposal["covered_turn"], expected_revision=0
        )
        self.assertEqual(first["covered_turn"], "turn-1")
        with closing(Store(self.root, vectors=False)) as other:
            other.update_task_summary("old", summary(), "turn-2", expected_revision=1)
        with self.assertRaisesRegex(ValueError, "summary changed"):
            self.s.update_task_summary("old", summary(), "turn-1", expected_revision=1)
        self.assertEqual(self.s.task_summary("old")["covered_turn"], "turn-2")

    def test_summary_update_allows_missing_worktrees(self) -> None:
        with self.s.db:
            self.s.db.execute(
                "UPDATE task_worktrees SET root='/nonexistent/memc-worktree' WHERE task='new'"
            )
        self.s.update_task_summary("new", summary(), expected_revision=0)

    def test_migration_generation_invalidates_a_stable_schema(self):
        with closing(Store(self.root, vectors=False)):
            pass
        self.s.db.execute("UPDATE schema_checks SET id=0")
        self.s.db.commit()
        with patch(
            "mem_construct.memory.application.store_connection.remove_task_verdicts",
            wraps=remove_task_verdicts,
        ) as migrate:
            with closing(Store(self.root, vectors=False)):
                migrate.assert_called_once()

    def test_ready_drafts_use_batched_freshness_checks(self):
        for i in range(12):
            task = f"draft-{i}"
            self.s.start(task, "Refunds")
            run = self.s.claim_summary_draft(task)
            self.s.save_summary_draft(task, run, summary(), 0, "initial", [])
        self.s.record_host_turn("draft-1", "session", "next", None, agent="codex")
        self.s.update_task_summary("draft-2", summary())
        statements = []
        self.s.db.set_trace_callback(statements.append)
        items = self.s.task_list()
        self.s.db.set_trace_callback(None)
        self.assertLess(len(statements), 12)
        stale = {
            item["id"]
            for item in items
            if item["summary_draft"] and item["summary_draft"]["stale"]
        }
        self.assertEqual(stale, {"draft-1", "draft-2"})

    def test_reopening_skips_migrations_until_the_schema_changes(self) -> None:
        with closing(Store(self.root, vectors=False)):
            pass
        with patch(
            "mem_construct.memory.application.store_connection.remove_task_verdicts",
            wraps=remove_task_verdicts,
        ) as migrate:
            with closing(Store(self.root, vectors=False)):
                migrate.assert_not_called()
            self.s.db.execute("CREATE TABLE outcomes(task TEXT)")
            with closing(Store(self.root, vectors=False)):
                migrate.assert_called_once()

    def test_verdict_migration_preserves_task_and_memory_data(self) -> None:
        memory = self.record("Refunds round down.", "r")
        saved = self.s.update_task_summary("old", summary())
        milestone = self.s.record_milestone("old", "Check", "Tests passed.", "passed")
        self.s.recall("new", "refunds")
        trace = self.s.trace_tables()
        self.s.db.executescript("""
            DELETE FROM task_worktrees WHERE task='old';
            CREATE TABLE outcomes(seq INTEGER PRIMARY KEY, task REFERENCES tasks(id));
            INSERT INTO outcomes VALUES(1, 'old');
            CREATE TABLE verdict_dates(outcome REFERENCES outcomes(seq));
            INSERT INTO verdict_dates VALUES(1);
            CREATE TABLE proposed_outcomes(task PRIMARY KEY REFERENCES tasks(id));
            INSERT INTO proposed_outcomes VALUES('old');
            CREATE TABLE verdict_contexts(task REFERENCES proposed_outcomes(task), root TEXT);
            CREATE TABLE verdict_history(task REFERENCES tasks(id));
            CREATE TABLE verdict_reminders(task REFERENCES tasks(id));
            CREATE TABLE costs(task REFERENCES tasks(id), uncached INTEGER);
            INSERT INTO costs VALUES('old', 12);
        """)
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO verdict_contexts VALUES('old', ?)", (str(self.s.root),)
            )
        for _ in range(2):
            with closing(Store(self.root, vectors=False)) as reopened:
                tables = {
                    r[0]
                    for r in reopened.db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertFalse(
                    {
                        "outcomes",
                        "costs",
                        "proposed_outcomes",
                        "verdict_contexts",
                        "verdict_history",
                        "verdict_dates",
                        "verdict_reminders",
                    }
                    & tables
                )
                self.assertEqual(reopened.trace_tables(), trace)
                self.assertEqual(reopened.task_summary("old"), saved)
                self.assertEqual(reopened.task_milestones("old"), [milestone])
                self.assertEqual(reopened.inspect(memory)["status"], "active")
                self.assertEqual(
                    reopened.one("SELECT root FROM task_worktrees WHERE task='old'")[
                        "root"
                    ],
                    str(self.s.root),
                )
                self.assertEqual(
                    reopened.db.execute("PRAGMA foreign_key_check").fetchall(), []
                )

    def test_verdict_migration_rolls_back_and_retries(self) -> None:
        self.s.db.executescript("""
            CREATE TABLE verdict_worktrees(task TEXT PRIMARY KEY, root TEXT);
            INSERT INTO verdict_worktrees VALUES('old', '/older');
            CREATE TABLE outcomes(task TEXT PRIMARY KEY);
            INSERT INTO outcomes VALUES('old');
            CREATE TABLE dependent(task REFERENCES outcomes(task));
            INSERT INTO dependent VALUES('old');
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            remove_task_verdicts(self.s.db)
        self.assertEqual(
            self.s.one("SELECT task FROM verdict_worktrees")["task"], "old"
        )
        self.s.db.execute("DROP TABLE dependent")
        remove_task_verdicts(self.s.db)
        self.assertEqual(
            self.s.summary_evidence("old")["worktree_root"], str(self.s.root)
        )
