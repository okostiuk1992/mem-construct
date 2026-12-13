import json
import subprocess
import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_store import ProjectFixture
from mem_construct.memory.application.store import Store
from mem_construct.memory.infrastructure.database import migrate_verdict_contexts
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

    def test_summary_revision_and_turns_invalidate_verdict(self):
        self.s.update_task_summary("old", summary(), "turn-1")
        self.s.propose_outcome("old", True, "Checks pass.")
        self.assertFalse(self.s.verdict_proposals()[0]["stale"])
        self.s.update_task_summary("old", summary(), "turn-2")
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])
        for decision in ("confirm", "change"):
            with self.assertRaisesRegex(ValueError, "stale"):
                self.s.decide_verdict("old", decision, "New evidence.")
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.s.judge_evidence("old")
        self.s.propose_outcome("old", True, "Checks pass again.")
        self.s.record_host_turn("new", "other", "1", None)
        self.assertFalse(self.s.verdict_proposals()[0]["stale"])
        self.s.record_host_turn("old", "same", "2", None)
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])
        self.s.decide_verdict("old", "reject")

    def test_catalog_edit_keeps_verdict_current(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        (self.root / ".memory/domains.json").write_text(
            '{"version": 1, "domains": []}\n'
        )
        self.assertFalse(self.s.verdict_proposals()[0]["stale"])
        (self.root / "new.py").write_text("changed = True\n")
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])

    def test_unchanged_code_skips_the_catalog_free_snapshot(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        with patch.object(
            store_summaries, "code_snapshot", wraps=code_snapshot
        ) as snapshots:
            self.assertFalse(self.s.verdict_proposals()[0]["stale"])
            self.assertEqual([c.args[1] for c in snapshots.call_args_list], [None])
            (self.root / ".memory/domains.json").write_text(
                '{"version": 1, "domains": []}\n'
            )
            self.assertFalse(self.s.verdict_proposals()[0]["stale"])
            self.assertEqual(
                [c.args[1] for c in snapshots.call_args_list],
                [None, None, ".memory/domains.json"],
            )

    def test_a_nested_repository_without_a_commit_is_not_in_the_tree(self):
        (self.root / "a.txt").write_text("1\n")
        before = worktree_content(self.root).tree
        subprocess.run(["git", "init", "-q", str(self.root / "vendor")], check=True)
        # Git cannot add this repository, so the tree stays as it was.
        self.assertEqual(worktree_content(self.root).tree, before)
        (self.root / "b.txt").write_text("2\n")
        self.assertNotEqual(worktree_content(self.root).tree, before)

    def test_older_context_without_catalog_snapshot_compares_full_snapshot(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        self.s.db.execute(
            "UPDATE verdict_contexts SET code_snapshot_without_catalog=NULL"
        )
        self.assertFalse(self.s.verdict_proposals()[0]["stale"])
        (self.root / ".memory/domains.json").write_text(
            '{"version": 1, "domains": []}\n'
        )
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])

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
            self.s.outcome("old", True, "Checked.", draft_started=run)
        self.assertIsNone(self.s.task_summary("old"))
        self.assertEqual(self.s.report()["outcomes"]["passed"], 0)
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

    def test_judge_context_preserves_snapshot_at_start(self):
        context = self.s.judge_evidence("old")["assessment_context"]
        (self.root / "new.py").write_text("changed = True\n")
        self.s.propose_outcome(
            "old", True, "Old checks pass.", assessment_context=context
        )
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])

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
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.assertEqual(
            self.s.db.execute("SELECT count(*) FROM policy").fetchone()[0], 0
        )
        with self.assertRaises(ValueError):
            self.s.record_milestone("old", "UI", "Evidence.", "unknown")

    def test_legacy_store_adds_tables_without_rewriting_proposal(self):
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_outcomes(task,success,evidence) VALUES('old',1,'Legacy evidence.')"
            )
            for table in (
                "verdict_contexts",
                "milestone_assessments",
                "task_summaries",
            ):
                self.s.db.execute(f"DROP TABLE {table}")
        with closing(Store(self.root, vectors=False)) as reopened:
            proposal = reopened.verdict_proposals()[0]
            self.assertIsNone(proposal["code_snapshot"])
            self.assertFalse(proposal["stale"])
            reopened.decide_verdict("old", "confirm")
            self.assertEqual(reopened.report()["outcomes"]["judged"], 1)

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

    def test_list_without_proposals_does_not_hash_repository(self):
        with patch(
            "mem_construct.memory.application.store_summaries.code_snapshot",
            side_effect=AssertionError,
        ):
            self.s.task_list()
            self.s.verdict_proposals()

    def test_failed_decision_rolls_back_outcome_and_can_retry(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        self.s.db.execute("""CREATE TEMP TRIGGER fail_decision BEFORE UPDATE ON proposed_outcomes
            BEGIN SELECT RAISE(ABORT, 'Simulated failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Simulated failure"):
            self.s.decide_verdict("old", "confirm")
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.assertEqual(self.s.verdict_proposals()[0]["status"], "pending")
        self.s.db.execute("DROP TRIGGER fail_decision")
        self.s.decide_verdict("old", "confirm")
        self.assertEqual(self.s.report()["outcomes"]["judged"], 1)

    def test_reject_does_not_require_repository_snapshot(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        with patch(
            "mem_construct.memory.application.store_summaries.code_snapshot",
            side_effect=OSError,
        ):
            self.s.decide_verdict("old", "reject")

    def test_linked_worktree_assessments_use_original_checkout(self):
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
        linked = self.base / "linked"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "worktree",
                "add",
                "-qb",
                "linked",
                str(linked),
            ],
            check=True,
        )
        with closing(Store(linked, vectors=False)) as other:
            other.start("linked-task", "Fix refund history.")
            (linked / "linked.py").write_text("linked change\n")
            first = self.s.judge_evidence("linked-task")
            self.assertEqual(
                first["assessment_context"]["worktree_root"], str(linked.resolve())
            )
            self.assertEqual(
                first["assessment_context"]["code_snapshot"], code_snapshot(linked)
            )
            other.propose_outcome("linked-task", True, "Linked checks pass.")
            self.s.propose_outcome("old", True, "Main checks pass.")
            proposals = {item["task"]: item for item in self.s.verdict_proposals()}
            self.assertFalse(proposals["linked-task"]["stale"])
            self.assertFalse(proposals["old"]["stale"])
            (self.root / "main.py").write_text("main change\n")
            proposals = {
                item["id"]: item["proposed_verdict"] for item in self.s.task_list()
            }
            self.assertFalse(proposals["linked-task"]["stale"])
            self.assertTrue(proposals["old"]["stale"])
            # Legacy tasks have no task provenance, but their first assessment does.
            with self.s.db:
                self.s.db.execute("DELETE FROM task_worktrees WHERE task='linked-task'")
            (linked / "linked.py").write_text("new linked change\n")
            renewed = self.s.judge_evidence("linked-task")
            self.assertEqual(
                renewed["assessment_context"]["worktree_root"], str(linked.resolve())
            )
            self.assertEqual(
                renewed["assessment_context"]["code_snapshot"], code_snapshot(linked)
            )
        subprocess.run(
            ["git", "-C", str(self.root), "worktree", "remove", "--force", str(linked)],
            check=True,
        )
        proposal = next(
            item for item in self.s.verdict_proposals() if item["task"] == "linked-task"
        )
        self.assertTrue(proposal["stale"])
        self.assertTrue(proposal["snapshot_unavailable"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.s.decide_verdict("linked-task", "confirm")
        self.s.decide_verdict("linked-task", "reject")
        with patch(
            "mem_construct.memory.application.store_summaries.code_snapshot",
            side_effect=AssertionError,
        ):
            rejected = self.s.verdict_proposals("rejected")[0]
        self.assertFalse(rejected["stale"])
        self.assertTrue(rejected["snapshot_unavailable"])

    def test_judge_binds_exact_summary_revision_when_summary_changes_during_read(self):
        self.s.update_task_summary("old", summary())
        original = self.s.task_summary
        calls = 0

        def changing_summary(task):
            nonlocal calls
            calls += 1
            current = original(task)
            if calls == 1:
                self.s.update_task_summary("old", summary(), "later")
            return current

        with patch.object(self.s, "task_summary", side_effect=changing_summary):
            evidence = self.s.judge_evidence("old")
        self.assertEqual(
            evidence["summary"]["revision"],
            evidence["assessment_context"]["summary_revision"],
        )
        self.s.propose_outcome(
            "old",
            True,
            "Old summary checks pass.",
            assessment_context=evidence["assessment_context"],
        )
        self.assertTrue(self.s.verdict_proposals()[0]["stale"])

    def test_rejected_assessment_can_be_replaced_without_losing_audit(self):
        self.s.propose_outcome("old", False, "First assessment.", ["make", "test"])
        self.s.decide_verdict("old", "reject", "The assessment is incomplete.")
        first = self.s.task_verdict_history("old")[0]
        self.assertEqual(first["decision_evidence"], "The assessment is incomplete.")
        self.assertEqual(first["check"], ["make", "test"])
        self.s.propose_outcome("old", True, "Second assessment.")
        self.assertEqual(self.s.task_verdict_history("old"), [first])
        self.assertEqual(
            self.s.verdict_proposals()[0]["evidence"], "Second assessment."
        )
        self.s.decide_verdict("old", "confirm")
        self.assertEqual(
            [item["status"] for item in self.s.task_verdict_history("old")],
            ["rejected", "confirmed"],
        )
        self.assertEqual(self.s.report()["outcomes"]["judged"], 1)

    def test_legacy_rejected_assessment_is_archived_before_replacement(self):
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_outcomes(task,success,evidence,status) VALUES('old',0,'Legacy rejection.','rejected')"
            )
        self.s.propose_outcome("old", True, "New checks pass.")
        self.s.propose_outcome("old", True, "New checks pass.")
        history = self.s.task_verdict_history("old")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["evidence"], "Legacy rejection.")
        self.assertEqual(history[0]["status"], "rejected")
        self.assertIsNone(history[0]["code_snapshot"])

    def test_historical_assessments_do_not_hash_or_become_stale(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        self.s.decide_verdict("old", "reject")
        self.s.update_task_summary("old", summary())
        with patch(
            "mem_construct.memory.application.store_summaries.code_snapshot",
            side_effect=AssertionError,
        ):
            self.assertFalse(self.s.verdict_proposals("rejected")[0]["stale"])
            item = next(item for item in self.s.task_list() if item["id"] == "old")
            self.assertFalse(item["proposed_verdict"]["stale"])
            self.assertEqual(len(item["verdict_history"]), 1)

    def test_worktree_migration_preserves_context_and_is_idempotent(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        with self.s.db:
            self.s.db.execute(
                "CREATE TABLE verdict_worktrees(task TEXT PRIMARY KEY, root TEXT NOT NULL)"
            )
            self.s.db.execute(
                "INSERT INTO verdict_worktrees VALUES('old',?)", (str(self.root),)
            )
            self.s.db.execute("ALTER TABLE verdict_contexts DROP COLUMN root")
        for _ in range(2):
            with closing(Store(self.root, vectors=False)) as reopened:
                self.assertFalse(reopened.verdict_proposals()[0]["stale"])
                self.assertEqual(
                    reopened.db.execute(
                        "SELECT root FROM verdict_contexts WHERE task='old'"
                    ).fetchone()[0],
                    str(self.root),
                )
                self.assertIsNone(
                    reopened.db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='verdict_worktrees'"
                    ).fetchone()
                )

    def test_worktree_migration_conflict_rolls_back_without_data_loss(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        with self.s.db:
            self.s.db.execute(
                "CREATE TABLE verdict_worktrees(task TEXT PRIMARY KEY, root TEXT NOT NULL)"
            )
            self.s.db.execute(
                "INSERT INTO verdict_worktrees VALUES('old','/different/root')"
            )
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "conflicting"):
                migrate_verdict_contexts(self.s.db)
        self.assertEqual(
            self.s.db.execute("SELECT root FROM verdict_worktrees").fetchone()[0],
            "/different/root",
        )
        self.assertEqual(
            self.s.db.execute("SELECT root FROM verdict_contexts").fetchone()[0],
            str(self.s.root),
        )

    def test_summary_limits_reject_oversize_payload_without_changing_revision(self):
        first = self.s.update_task_summary("old", summary())
        oversized = summary()
        oversized["goal"] = "x" * 24000
        with self.assertRaisesRegex(ValueError, "serialized task summary"):
            self.s.update_task_summary("old", oversized)
        with self.assertRaisesRegex(ValueError, "covered turn identifier"):
            self.s.update_task_summary("old", summary(), "x" * 201)
        self.assertEqual(self.s.task_summary("old"), first)

    def test_summary_evidence_allows_pending_and_final_verdicts_without_git(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        self.s.record_host_turn("old", "session", "turn-1", "/missing/transcript.jsonl")
        with patch.object(self.s, "_validate_worktree", side_effect=AssertionError):
            pending = self.s.summary_evidence("old")
        self.assertEqual(pending["covered_turn"], "turn-1")
        self.assertEqual(pending["transcripts"], ["/missing/transcript.jsonl"])
        self.assertEqual(pending["worktree_root"], str(self.s.root))
        self.s.outcome("old", True, "Final decision.")
        with patch.object(self.s, "_validate_worktree", side_effect=AssertionError):
            self.s.summary_evidence("old")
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

    def test_apply_and_reassess_supersedes_legacy_pending_with_audit(self):
        first = self.s.update_task_summary("old", summary())
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_outcomes(task,success,evidence) VALUES('old',0,'Legacy assessment.')"
            )
        applied = self.s.update_task_summary(
            "old", summary(), expected_revision=1, supersede_pending=True
        )
        self.assertEqual(applied, first)
        self.assertEqual(self.s.verdict_proposals(), [])
        history = self.s.task_verdict_history("old")
        self.assertEqual(history[0]["status"], "superseded")
        self.assertEqual(history[0]["evidence"], "Legacy assessment.")
        self.assertIsNone(history[0]["code_snapshot"])
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.s.judge_evidence("old")

    def test_apply_and_reassess_failure_rolls_back_summary_and_audit(self):
        self.s.propose_outcome("old", True, "Checks pass.")
        self.s.db.execute("""CREATE TEMP TRIGGER fail_supersede BEFORE DELETE ON proposed_outcomes
            BEGIN SELECT RAISE(ABORT, 'Simulated supersede failure'); END""")
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "Simulated supersede failure"
        ):
            self.s.update_task_summary(
                "old", summary(), expected_revision=0, supersede_pending=True
            )
        self.assertIsNone(self.s.task_summary("old"))
        self.assertEqual(self.s.task_verdict_history("old"), [])
        self.assertEqual(len(self.s.verdict_proposals()), 1)
        self.s.db.execute("DROP TRIGGER fail_supersede")
        self.s.update_task_summary(
            "old", summary(), expected_revision=0, supersede_pending=True
        )
        self.assertEqual(len(self.s.task_verdict_history("old")), 1)

    def test_apply_cannot_reassess_final_or_unavailable_worktree(self):
        self.s.outcome("old", True, "Final decision.")
        with self.assertRaisesRegex(ValueError, "already has a verdict"):
            self.s.update_task_summary(
                "old", summary(), expected_revision=0, supersede_pending=True
            )
        self.assertIsNone(self.s.task_summary("old"))
        self.s.update_task_summary("old", summary(), expected_revision=0)
        self.assertEqual(self.s.report()["outcomes"]["judged"], 1)
        with self.s.db:
            self.s.db.execute(
                "UPDATE task_worktrees SET root='/nonexistent/memc-worktree' WHERE task='new'"
            )
        with self.assertRaisesRegex(ValueError, "worktree is unavailable"):
            self.s.update_task_summary(
                "new", summary(), expected_revision=0, supersede_pending=True
            )
        self.assertIsNone(self.s.task_summary("new"))
        self.s.update_task_summary("new", summary(), expected_revision=0)
