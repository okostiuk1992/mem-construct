import json
import sqlite3
from contextlib import closing

from test_store import ProjectFixture
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import RecordChangedError
from mem_construct.memory.infrastructure.database import migrate_record_revisions


class RecordLifecycleTests(ProjectFixture):
    def active(self, text="Refunds require confirmation."):
        memory = self.s.submit(
            "old",
            text,
            "User confirmation.",
            ["r"],
            example="Refund 10.",
            check=["make", "test"],
        )["id"]
        self.s.edit(memory, "verify", "I checked the rule.", example="Refund 10.")
        return self.s.inspect(memory)

    def revision(self, source):
        return self.s.create_record_revision(
            source["id"],
            {
                "text": source["text"],
                "evidence": "New evidence.",
                "example": None,
                "check": None,
            },
            expected_version=source["record_version"],
        )

    def purge(self, memory):
        preview = self.s.deletion_preview(memory)
        return self.s.delete_record(
            memory,
            expected_version=preview["record_version"],
            expected_effects_version=preview["effects_version"],
        )

    def test_archive_and_restore_keep_legacy_status_contract(self):
        original = self.active()
        archived = self.s.edit(original["id"], "forget")
        self.assertEqual(
            (archived["status"], archived["previous"]), ("forgotten", "active")
        )
        restored = self.s.edit(
            original["id"], "restore", expected_version=archived["record_version"]
        )
        self.assertEqual(restored["status"], "active")
        self.assertEqual(restored["proof"], original["proof"])

    def test_superseded_restore_and_conflicting_archived_restore_become_candidates(
        self,
    ):
        original = self.active()
        draft = self.revision(original)
        self.s.edit(draft["id"], "verify", "I checked the revision.")
        restored = self.s.edit(original["id"], "restore")
        self.assertEqual(restored["status"], "candidate")
        self.assertEqual(self.s.inspect(draft["id"])["status"], "active")
        self.s.edit(draft["id"], "forget")
        self.s.edit(original["id"], "verify", "New independent verification.")
        revived = self.s.edit(draft["id"], "restore")
        self.assertEqual(revived["status"], "candidate")
        self.assertIsNone(revived["revision_of"])
        self.assertEqual(revived["is_revision"], 1)

    def test_delete_refuses_current_records_and_pending_revision_dependents(self):
        original = self.active()
        self.assertFalse(self.s.deletion_preview(original["id"])["allowed"])
        with self.assertRaises(ValueError):
            self.purge(original["id"])
        draft = self.revision(original)
        self.s.edit(original["id"], "forget")
        self.assertEqual(
            self.s.deletion_preview(original["id"])["blockers"], [draft["id"]]
        )
        self.s.edit(draft["id"], "forget")
        self.assertEqual(
            self.s.deletion_preview(original["id"])["blockers"], [draft["id"]]
        )
        with self.assertRaises(ValueError):
            self.purge(original["id"])

    def test_delete_detaches_same_claim_completed_revisions_without_changing_content(
        self,
    ):
        original = self.active()
        first = self.revision(original)
        self.s.edit(first["id"], "verify", "First revision checked.")
        first = self.s.inspect(first["id"])
        second = self.revision(first)
        self.s.edit(second["id"], "verify", "Second revision checked.")
        second = self.s.inspect(second["id"])
        preview = self.s.deletion_preview(first["id"])
        self.assertEqual(preview["detached_revision_ids"], [second["id"]])
        self.assertEqual(preview["redirected_replacement_ids"], [original["id"]])
        self.purge(first["id"])
        survivor = self.s.inspect(second["id"])
        self.assertEqual(survivor["status"], "active")
        self.assertEqual(survivor["text"], second["text"])
        self.assertEqual(survivor["proof"], second["proof"])
        self.assertIsNone(survivor["revision_of"])
        self.assertEqual(survivor["is_revision"], 1)
        self.assertEqual(self.s.inspect(original["id"])["replaced_by"], second["id"])
        self.assertEqual(self.s.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_changed_dependency_effects_require_new_confirmation(self):
        original = self.active()
        draft = self.revision(original)
        self.s.edit(draft["id"], "verify", "Revision checked.")
        preview = self.s.deletion_preview(original["id"])
        self.s.edit(draft["id"], "forget")
        with self.assertRaises(RecordChangedError):
            self.s.delete_record(
                original["id"],
                expected_version=preview["record_version"],
                expected_effects_version=preview["effects_version"],
            )
        self.assertEqual(self.s.inspect(original["id"])["status"], "superseded")

    def test_purge_removes_owned_data_cached_bodies_and_never_reuses_id(self):
        original = self.active()
        memory = original["id"]
        result = self.s.recall("new", "refund confirmation", event="delivery")
        self.assertIn(memory, [item["id"] for item in result["records"]])
        self.s.save_check(memory, ["make", "test"])
        self.s.edit(memory, "forget")
        self.purge(memory)
        for table in ("memories", "search"):
            column = "id" if table == "memories" else "rowid"
            self.assertEqual(
                self.s.db.execute(
                    f"SELECT count(*) FROM {table} WHERE {column}=?", (memory,)
                ).fetchone()[0],
                0,
            )
        for table in (
            "examples",
            "checks",
            "proposed_checks",
            "proposed_reviews",
            "record_review_history",
            "record_sources",
            "vectors",
            "vector_sources",
        ):
            self.assertEqual(
                self.s.db.execute(
                    f"SELECT count(*) FROM {table} WHERE memory=?", (memory,)
                ).fetchone()[0],
                0,
            )
        event = self.s.db.execute(
            "SELECT records,result FROM events WHERE task='new' AND event='delivery'"
        ).fetchone()
        self.assertIn(memory, json.loads(event["records"]))
        self.assertNotIn(original["text"], event["result"])
        self.assertEqual(
            self.s.recall("new", "refund confirmation", event="delivery")["records"], []
        )
        self.assertEqual(self.s._replay(result, result["mode"])["records"], [])
        with closing(Store(self.root)) as reopened:
            created = reopened.submit("old", "A new claim.", "New evidence.")
        self.assertGreater(created["id"], memory)

    def test_purge_failure_rolls_back_all_effects(self):
        original = self.active()
        draft = self.revision(original)
        self.s.edit(draft["id"], "verify", "Revision checked.")
        preview = self.s.deletion_preview(original["id"])
        self.s.db.execute("""CREATE TEMP TRIGGER reject_delete BEFORE DELETE ON memories
            BEGIN SELECT RAISE(ABORT,'Simulated delete failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.purge(original["id"])
        self.assertEqual(self.s.deletion_preview(original["id"]), preview)
        self.assertEqual(self.s.inspect(draft["id"])["revision_of"], original["id"])
        self.assertEqual(self.s.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_upgrade_preserves_revision_identity_after_detaching_and_reopening(self):
        original = self.active()
        draft = self.revision(original)
        self.s.edit(draft["id"], "verify", "Revision checked.")
        with self.s.db:
            self.s.db.execute("DROP INDEX ordinary_memory_claim")
            self.s.db.execute("ALTER TABLE memories DROP COLUMN is_revision")
            self.s.db.execute(
                "CREATE UNIQUE INDEX ordinary_memory_claim ON memories(task,text) WHERE revision_of IS NULL"
            )
        migrate_record_revisions(self.s.db)
        migrate_record_revisions(self.s.db)
        self.assertEqual(self.s.inspect(draft["id"])["is_revision"], 1)
        self.purge(original["id"])
        with closing(Store(self.root, vectors=False)) as reopened:
            self.assertEqual(reopened.inspect(draft["id"])["is_revision"], 1)
            self.assertIsNone(reopened.inspect(draft["id"])["revision_of"])
