import sqlite3
from contextlib import closing

from test_store import ProjectFixture
from test_task_summaries import summary
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import RecordImprovement, RecordChangedError
from mem_construct.memory.infrastructure.database import (
    migrate_judge_reasons,
    migrate_review_versions,
)


def improvement():
    return RecordImprovement(
        text="Updated refund behavior.",
        evidence="The user confirmed this behavior.",
        example="Refund 10 units.",
        check=["make", "test"],
    )


class RecordImprovementTests(ProjectFixture):
    def candidate(self):
        return self.s.submit(
            "old",
            "Original refund claim.",
            "Original evidence.",
            ["r"],
            example="Original example.",
        )["id"]

    def test_improvement_updates_candidate_fields_and_search_without_verifying(self):
        memory = self.candidate()
        before = self.s.inspect(memory)
        after = self.s.apply_record_improvement(
            memory, improvement(), expected_version=before["record_version"]
        )
        self.assertEqual(after["status"], "candidate")
        self.assertIsNone(after["proof"])
        self.assertIsNone(after["example"])
        self.assertEqual(after["proposed_example"], "Refund 10 units.")
        self.assertEqual(after["proposed_check"], ["make", "test"])
        self.assertEqual(after["kind"], before["kind"])
        self.assertEqual(after["scopes"], before["scopes"])
        self.assertNotEqual(after["record_version"], before["record_version"])
        self.assertEqual(
            self.s.db.execute(
                "SELECT text FROM search WHERE rowid=?", (memory,)
            ).fetchone()[0],
            after["text"],
        )
        self.assertEqual(
            self.s.db.execute(
                "SELECT count(*) FROM memories WHERE status='active'"
            ).fetchone()[0],
            0,
        )
        cleared = self.s.apply_record_improvement(
            memory,
            {**improvement(), "example": None, "check": None},
            expected_version=after["record_version"],
        )
        self.assertIsNone(cleared["proposed_example"])
        self.assertIsNone(cleared["proposed_check"])

    def test_improvement_rejects_stale_scope_change_and_final_record(self):
        memory = self.candidate()
        before = self.s.inspect(memory)
        self.s.edit(memory, "scope", scopes=["s"])
        with self.assertRaisesRegex(ValueError, "record changed"):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=before["record_version"]
            )
        current = self.s.inspect(memory)
        self.s.edit(
            memory,
            "verify",
            "Confirmed manually.",
            expected_version=current["record_version"],
        )
        with self.assertRaisesRegex(ValueError, "not a candidate"):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=current["record_version"]
            )
        self.s.edit(memory, "forget")
        with self.assertRaisesRegex(ValueError, "not a candidate"):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=current["record_version"]
            )

    def test_improvement_rolls_back_on_duplicate_or_command_validation(self):
        memory = self.candidate()
        before = self.s.inspect(memory)
        self.s.submit("old", improvement()["text"], "Existing claim.")
        with self.assertRaisesRegex(ValueError, "already has this claim"):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=before["record_version"]
            )
        self.assertEqual(self.s.inspect(memory), before)
        with self.assertRaisesRegex(ValueError, "printable"):
            self.s.apply_record_improvement(
                memory,
                {**improvement(), "check": ["echo", "hidden\ncommand"]},
                expected_version=before["record_version"],
            )
        self.assertEqual(self.s.inspect(memory), before)

    def test_improvement_transaction_failure_keeps_all_original_fields(self):
        memory = self.candidate()
        before = self.s.inspect(memory)
        self.s.db.execute("""CREATE TEMP TRIGGER fail_improvement BEFORE INSERT ON proposed_checks
            BEGIN SELECT RAISE(ABORT, 'Simulated check failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Simulated check failure"):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=before["record_version"]
            )
        self.assertEqual(self.s.inspect(memory), before)
        self.assertEqual(
            self.s.db.execute(
                "SELECT text FROM search WHERE rowid=?", (memory,)
            ).fetchone()[0],
            before["text"],
        )

    def test_recommendations_keep_history_and_become_stale_after_edit(self):
        memory = self.candidate()
        initial = self.s.review_evidence(memory)
        first = self.s.propose_review(
            memory,
            False,
            "More evidence is required.",
            expected_version=initial["record_version"],
        )
        self.assertFalse(first["stale"])
        self.s.review_evidence(memory)
        self.s.propose_review(
            memory,
            False,
            "More evidence is required.",
            expected_version=initial["record_version"],
        )
        self.assertEqual(len(self.s.record_review_history(memory)), 1)
        self.s.apply_record_improvement(
            memory, improvement(), expected_version=initial["record_version"]
        )
        self.assertTrue(self.s.candidates()[0]["proposed_review"]["stale"])
        late = self.s.propose_review(
            memory,
            True,
            "Old content looked correct.",
            expected_version=initial["record_version"],
        )
        self.assertTrue(late["stale"])
        current = self.s.inspect(memory)
        self.s.propose_review(
            memory,
            True,
            "New content is supported.",
            expected_version=current["record_version"],
        )
        self.s.edit(
            memory,
            "verify",
            "I checked the behavior.",
            expected_version=current["record_version"],
        )
        history = self.s.record_review_history(memory)
        self.assertEqual(
            [item["event"] for item in history],
            ["recommendation", "recommendation", "recommendation", "accepted"],
        )
        self.assertEqual(history[-1]["evidence"], "I checked the behavior.")
        self.assertEqual(self.s.records()[0]["review_history"], history)

    def test_review_evidence_includes_current_task_summary(self):

        memory = self.candidate()
        saved = self.s.update_task_summary("old", summary())
        self.assertEqual(self.s.review_evidence(memory)["task_summary"], saved)

    def test_old_recommendation_migrates_and_survives_rejection(self):
        memory = self.candidate()
        with self.s.db:
            self.s.db.execute(
                "ALTER TABLE proposed_reviews DROP COLUMN record_snapshot"
            )
            self.s.db.execute(
                "ALTER TABLE record_review_history DROP COLUMN record_snapshot"
            )
            self.s.db.execute("ALTER TABLE proposed_reviews DROP COLUMN record_version")
            for table in ("proposed_reviews", "record_review_history"):
                self.s.db.execute(f"ALTER TABLE {table} DROP COLUMN reason")
                self.s.db.execute(f"ALTER TABLE {table} DROP COLUMN review_head")
                self.s.db.execute(f"ALTER TABLE {table} DROP COLUMN needs_verification")
            self.s.db.execute(
                "INSERT INTO proposed_reviews VALUES(?,0,'Legacy recommendation.')",
                (memory,),
            )
        for _ in range(2):
            migrate_review_versions(self.s.db)
            migrate_judge_reasons(self.s.db)
        candidate = self.s.candidates()[0]
        self.assertIsNone(candidate["proposed_review"]["record_version"])
        self.s.edit(
            memory,
            "forget",
            "The claim is incorrect.",
            expected_version=candidate["record_version"],
        )
        self.assertEqual(
            [item["event"] for item in self.s.record_review_history(memory)],
            ["recommendation", "rejected"],
        )
        with closing(Store(self.root, vectors=False)) as reopened:
            self.assertEqual(
                reopened.record_review_history(memory),
                self.s.record_review_history(memory),
            )

    def test_old_display_cannot_verify_new_candidate_content(self):
        memory = self.candidate()
        before = self.s.inspect(memory)
        self.s.apply_record_improvement(
            memory, improvement(), expected_version=before["record_version"]
        )
        with self.assertRaisesRegex(ValueError, "record changed"):
            self.s.edit(
                memory,
                "verify",
                "Checked old content.",
                expect="candidate",
                expected_version=before["record_version"],
            )
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_late_old_review_archives_without_replacing_current_recommendation(self):
        memory = self.candidate()
        old = self.s.review_evidence(memory)
        self.s.apply_record_improvement(
            memory, improvement(), expected_version=old["record_version"]
        )
        current = self.s.review_evidence(memory)
        saved = self.s.propose_review(
            memory,
            True,
            "The current claim is supported.",
            expected_version=current["record_version"],
            record_snapshot=current["record_snapshot"],
        )
        late = self.s.propose_review(
            memory,
            False,
            "The old claim needed changes.",
            expected_version=old["record_version"],
            record_snapshot=old["record_snapshot"],
        )
        self.assertTrue(late["retained_current"])
        self.assertEqual(late["evidence"], saved["evidence"])
        self.assertEqual(self.s.candidates()[0]["proposed_review"], saved)
        self.s.propose_review(
            memory,
            False,
            "The old claim needed changes.",
            expected_version=old["record_version"],
            record_snapshot=old["record_snapshot"],
        )
        history = self.s.record_review_history(memory)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[-1]["record_snapshot"], old["record_snapshot"])
        self.assertEqual(history[0]["record_snapshot"], current["record_snapshot"])

    def test_review_snapshot_binding_refuses_mismatched_or_extra_fields(self):
        memory = self.candidate()
        assessed = self.s.review_evidence(memory)
        for snapshot in (
            {**assessed["record_snapshot"], "text": "Different claim."},
            {**assessed["record_snapshot"], "extra": "unassessed"},
        ):
            with self.assertRaises(ValueError):
                self.s.propose_review(
                    memory,
                    True,
                    "Supported.",
                    expected_version=assessed["record_version"],
                    record_snapshot=snapshot,
                )
        self.assertEqual(self.s.record_review_history(memory), [])
        self.assertIsNone(self.s.candidates()[0]["proposed_review"])

    def test_final_decision_preserves_the_fields_that_were_assessed(self):
        memory = self.candidate()
        assessed = self.s.review_evidence(memory)
        self.s.edit(
            memory,
            "verify",
            "I checked the claim.",
            expected_version=assessed["record_version"],
        )
        accepted = self.s.record_review_history(memory)[0]
        self.assertEqual(accepted["record_snapshot"], assessed["record_snapshot"])
        self.assertEqual(accepted["record_snapshot"]["status"], "candidate")
        self.s.edit(memory, "scope", scopes=["s"])
        self.assertEqual(self.s.record_review_history(memory)[0], accepted)

    def test_old_version_without_snapshot_does_not_fabricate_assessed_fields(self):
        memory = self.candidate()
        assessed = self.s.review_evidence(memory)
        self.s.apply_record_improvement(
            memory, improvement(), expected_version=assessed["record_version"]
        )
        self.s.propose_review(
            memory,
            False,
            "Old review without captured fields.",
            expected_version=assessed["record_version"],
        )
        history = self.s.record_review_history(memory)
        self.assertIsNone(history[0]["record_snapshot"])
        self.assertTrue(self.s.candidates()[0]["proposed_review"]["stale"])

    def test_version_conflicts_have_a_typed_recovery_error(self):
        memory = self.candidate()
        version = self.s.inspect(memory)["record_version"]
        self.s.edit(memory, "scope", scopes=["s"])
        with self.assertRaises(RecordChangedError):
            self.s.apply_record_improvement(
                memory, improvement(), expected_version=version
            )
        with self.assertRaises(RecordChangedError):
            self.s.edit(
                memory, "verify", "Reviewed old claim.", expected_version=version
            )
