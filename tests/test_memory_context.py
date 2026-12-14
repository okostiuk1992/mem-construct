"""Exercise candidate details and local user notes across recall boundaries."""

import json
import os
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.agents.application.judge_record import build_record_judge_prompt
from mem_construct.agents.interface.hooks import hook, memory_data
from mem_construct.memory.application.store import Store, delivery_bytes
from mem_construct.memory.domain.records import RecordChangedError, possible_relation


class ContextTests(ProjectFixture):
    def test_unknown_scope_uses_claim_then_example_and_keeps_explicit_scopes(
        self,
    ) -> None:
        self.s.start("empty", "Check the latest changes.")
        for text, sample, scopes, expected in (
            ("Refund limits apply.", "Shipping", None, ["r"]),
            ("Limits apply.", "Shipping", None, ["s"]),
            ("Refund amounts.", None, ["unknown"], ["unknown"]),
            ("Refund requests.", None, ["project"], ["project"]),
        ):
            mid = self.s.submit("empty", text, "Proof.", scopes, example=sample)["id"]
            self.assertEqual(json.loads(self.s.inspect(mid)["scopes"]), expected)
        self.assertEqual(self.s.task_labels("empty")["scopes"], ["unknown"])
        old = next(r for r in self.s.candidates() if r["text"] == "Refund amounts.")
        self.assertEqual(old["suggested_domains"], ["r"])
        self.assertEqual(json.loads(old["scopes"]), ["unknown"])

    def test_conditions_require_verification_and_reasons_stay_in_evidence(self) -> None:
        data = dict(
            applies_when="the customer requests a refund",
            exceptions="Keep tax.",
            rationale="Contract A.",
        )
        claim = "Return the original price."
        mid = self.s.submit("old", claim, "Price test.", **data)["id"]
        self.assertEqual(mid, self.s.submit("old", claim, "Price test.", **data)["id"])
        self.assertEqual(self.s.recall("new", "Refund price")["records"], [])
        self.s.edit(mid, "verify", "Confirmed.")
        self.s.save_check(mid, ["make", "test"])
        record = self.s.recall("new", "Refund price")["records"][0]
        self.assertIn("customer requests", record["text"])
        self.assertIn("Keep tax.", record["text"])
        self.assertNotIn("Contract A", str(record))
        details = self.s.inspect_details(mid)
        self.assertIn("Contract A", details["evidence"])
        self.assertEqual(details["saved_check"], ["make", "test"])
        for text, evidence in (("", "test"), ("claim", ""), ("x" * 2000, "test")):
            with self.assertRaises(ValueError):
                self.s.submit("old", text, evidence, **data)

    def test_relationships_are_suggestions_about_active_claims_only(self) -> None:
        claim = "Refunds must expire after 30 days."
        self.assertEqual(possible_relation(claim, claim), "duplicate")
        self.assertEqual(
            possible_relation(claim, "Refunds must expire after 15 days."), "conflict"
        )
        self.assertEqual(
            possible_relation(claim, "Refunds must not expire after 30 days."),
            "conflict",
        )
        self.assertEqual(
            possible_relation(
                claim, "Refunds expire after 30 business days for cards."
            ),
            "complement",
        )
        self.assertEqual(
            possible_relation("Round refunds up.", "Round refunds down."), "conflict"
        )
        self.assertIsNone(possible_relation(claim, "Ship parcels tomorrow."))
        active = self.record(claim, "r")
        mid = self.s.submit("new", claim.replace("30", "60"), "New policy.")["id"]
        self.assertEqual(self.s.inspect_details(active)["related"], [])
        self.assertEqual(
            self.s.candidates()[0]["related"],
            [{"id": active, "text": claim, "relation": "conflict"}],
        )
        self.assertIn(claim, build_record_judge_prompt(self.s, mid))
        self.s.edit(active, "forget")
        self.assertEqual(self.s.candidates()[0]["related"], [])

    def test_notes_are_local_and_refresh_on_retry(self) -> None:
        mid = self.s.submit("old", "Refund shipping costs.", "Policy.")["id"]
        version = self.s.inspect(mid)["record_version"]
        note = "Local context only."
        self.s.save_recall_note(mid, note, "", version)
        self.s.save_recall_note(mid, note, "", version)
        self.assertNotIn(note, build_record_judge_prompt(self.s, mid))
        self.assertEqual(self.s.recall("new", "Refund")["records"], [])
        self.s.edit(mid, "verify", "Confirmed.", expected_version=version)
        active = self.s.inspect(mid)["record_version"]
        for host, key in (("codex", "turn_id"), ("claude", "prompt_id")):
            payload = {
                "session_id": host,
                key: "turn",
                "cwd": str(self.root),
                "prompt": "Refund shipping costs.",
            }
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.root)}):
                packet = hook(payload, host=host)
            self.assertIn("unverified local context", packet)
            self.assertIn(json.dumps(note), packet)
        self.assertNotIn(note, str(self.s.export_records([mid])))
        self.assertNotIn(
            note, str(self.s.one("SELECT result FROM events WHERE task='codex'"))
        )
        reopened = Store(self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.inspect(mid)["user_note"], note)
        other = Store(self.repo("other"))
        self.addCleanup(other.close)
        other.start("new", "Refund")
        self.assertEqual(other.recall("new", "Refund")["records"], [])
        with self.assertRaises(RecordChangedError):
            self.s.save_recall_note(mid, "lost", "", active)
        with self.assertRaises(RecordChangedError):
            self.s.save_recall_note(mid, "stale", note, version)
        self.s.save_recall_note(mid, "Updated", note, active)
        retried = self.s.recall("codex", "Refund", "turn")
        self.assertEqual(retried["records"][0]["user_note"], "Updated")
        self.s.save_recall_note(mid, "", "Updated", active)
        self.assertNotIn(
            "user_notes", memory_data(self.s.recall("codex", "Refund", "turn"))
        )

    def test_notes_cannot_displace_a_verified_record_or_break_the_budget(self) -> None:
        mid = self.record("Refund order totals.", "r")
        original = self.s.recall("new", "Refund", "initial")
        cost = delivery_bytes(original["records"])
        self.s.save_recall_note(
            mid, "Résumé", "", self.s.inspect(mid)["record_version"]
        )
        with patch.dict(os.environ, {"MEMORY_RECALL_TOKEN_BUDGET": str(cost)}):
            for event in ("initial", "second"):
                result = self.s.recall("new", "Refund", event)
                self.assertEqual(result["records"], original["records"])
                self.assertEqual(result["omitted_note_ids"], [mid])
        self.assertIn("user_note", self.s.preview_recall("Refund")["delivery"][0])

    def test_grouped_notes_use_the_source_budget_and_follow_replacements(self) -> None:
        for i in range(2):
            mid = self.s.submit(
                "old",
                "Refund totals " + str(i) + " ledger" * 160,
                "Policy.",
                ["r"],
                source="refund",
                part=i,
            )["id"]
            record = self.s.edit(mid, "verify", "Checked.")
            self.s.save_recall_note(mid, f"Part {i}", "", record["record_version"])
        delivery = self.s.recall("new", "Refund totals", "source")
        self.assertEqual(
            {row["user_note"] for row in delivery["records"]}, {"Part 0", "Part 1"}
        )
        self.assertGreater(delivery_bytes(delivery["records"]), 2048)
        replacement = self.s.submit("new", "Refund totals include tax.", "Policy.")[
            "id"
        ]
        self.s.edit(replacement, "verify", "Updated.", replaces=mid)
        replay = self.s.recall("new", "Refund totals", "source")
        current = next(r for r in replay["records"] if r["id"] == replacement)
        self.assertNotIn("user_note", current)
        self.assertNotIn("Part 1", str(replay))

    def test_old_store_adds_notes_and_deletes_them_with_the_record(self) -> None:
        mid = self.record("Refund totals.", "r")
        with self.s.db:
            self.s.db.execute("DROP TABLE recall_notes")
        store = Store(self.root)
        self.addCleanup(store.close)
        version = store.inspect(mid)["record_version"]
        store.save_recall_note(mid, "Old note", "", version)
        store.edit(mid, "forget")
        self.assertEqual(store.recall("new", "Refund")["records"], [])
        with self.assertRaises(RecordChangedError):
            store.save_recall_note(mid, "Edit", "Old note", version)
        preview = store.deletion_preview(mid)
        self.assertEqual(preview["owned_counts"]["recall_notes"], 1)
        store.delete_record(
            mid,
            expected_version=preview["record_version"],
            expected_effects_version=preview["effects_version"],
        )
        self.assertFalse(store.db.execute("SELECT * FROM recall_notes").fetchall())
        self.assertFalse(store.db.execute("PRAGMA foreign_key_check").fetchall())
