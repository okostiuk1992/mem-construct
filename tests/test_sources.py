import json
import unittest

from mem_construct.memory.application.store import (
    Store,
    add_fitting_parts,
    delivery_bytes,
)
from mem_construct.memory.domain.sources import (
    SOURCE_DELIVERY_BYTES,
    check_source,
    linked_source,
)
from test_store import ProjectFixture

# A decision conversation in three parts. Each part is too long for two in one first lookup.
DECISION = [
    f"Turn {n}: refund rounding keeps half cents with banker rounding for ledger parity. "
    + "The ledger export compares totals line by line. " * 28
    for n in range(3)
]
# A later conversation that amends the decision. It repeats the rare words of the decision.
AMENDMENT = (
    "Amendment: refund rounding of half cents now rounds up, not banker rounding. "
    "Ledger parity export compares totals line by line, and the ledger keeps the rule."
)
DECOYS = [
    "Shipping labels print on the warehouse printer every morning.",
    "The onboarding guide explains the laptop setup for new staff.",
    "Lunch orders close at eleven on Fridays.",
]


class SourceRuleTests(unittest.TestCase):
    def test_a_source_needs_a_part_and_a_part_needs_a_source(self):
        check_source(None, None)
        check_source("chat-1", 0)
        for source, part in (
            ("chat-1", None),
            (None, 0),
            ("", 0),
            ("   ", 1),
            ("chat-1", -1),
            ("chat-1", True),
            ("x" * 201, 0),
        ):
            with self.subTest(source=source, part=part):
                with self.assertRaises(ValueError):
                    check_source(source, part)

    def test_the_delivery_size_is_the_size_of_the_serialized_list(self):
        records = [{"id": n, "text": "é" * n, "example": None} for n in range(1, 4)]
        size = len(json.dumps(records, ensure_ascii=True).encode())
        self.assertEqual(delivery_bytes(records), size)

    def test_a_part_that_does_not_fit_is_skipped_and_a_later_part_still_fits(self):
        delivered = [{"id": 1, "text": "first"}]
        long_part = {"id": 2, "text": "x" * SOURCE_DELIVERY_BYTES}
        parts = [delivered[0], long_part, {"id": 3, "text": "last"}]
        kept = add_fitting_parts(delivered, parts)
        self.assertEqual([r["id"] for r in kept], [1, 3])
        self.assertEqual(delivered, [{"id": 1, "text": "first"}])

    def test_the_link_needs_a_clear_margin_over_the_next_source(self):
        texts = {
            "decision": "\n".join(DECISION),
            "amendment": AMENDMENT,
            **{f"decoy{n}": text for n, text in enumerate(DECOYS)},
        }
        self.assertEqual(linked_source("decision", texts), "amendment")
        # Two sources that share the words equally give no link.
        texts["copy"] = AMENDMENT
        self.assertIsNone(linked_source("decision", texts))

    def test_the_link_needs_the_delivered_source_and_two_other_sources(self):
        self.assertIsNone(linked_source("missing", {"a": "x", "b": "y", "c": "z"}))
        self.assertIsNone(
            linked_source("decision", {"decision": DECISION[0], "a": AMENDMENT})
        )


class SourceDeliveryTests(ProjectFixture):
    def source_record(self, text, source, part, verify=True):
        mid = self.s.submit(
            "old", text, "From the team chat.", ["r"], source=source, part=part
        )["id"]
        if verify:
            self.s.edit(mid, "verify", "Confirmed by maintainer.")
        return mid

    def decision(self):
        return [
            self.source_record(text, "chat-1", n) for n, text in enumerate(DECISION)
        ]

    def test_a_lookup_delivers_the_other_parts_of_the_source_in_part_order(self):
        ids = self.decision()
        result = self.s.recall("new", "refund rounding half cents", "initial")
        delivered = [r["id"] for r in result["records"]]
        self.assertEqual(sorted(delivered), ids)
        self.assertEqual(delivered[1:], [i for i in ids if i != delivered[0]])
        self.assertLessEqual(delivery_bytes(result["records"]), SOURCE_DELIVERY_BYTES)
        # The event keeps every delivered record, and a retry delivers the same records.
        again = Store(self.root).recall("new", "refund rounding half cents", "initial")
        self.assertEqual(again["records"], result["records"])

    def test_a_candidate_part_stays_out_of_the_delivery(self):
        first = self.source_record(DECISION[0], "chat-1", 0)
        hidden = self.source_record(DECISION[1], "chat-1", 1, verify=False)
        result = self.s.recall("new", "refund rounding half cents", "initial")
        delivered = [r["id"] for r in result["records"]]
        self.assertIn(first, delivered)
        self.assertNotIn(hidden, delivered)

    def test_the_delivery_stops_at_the_source_budget(self):
        long_text = "refund rounding half cents " + "ledger parity line " * 95
        for n in range(8):
            self.source_record(f"{n} {long_text}", "chat-long", n)
        result = self.s.recall("new", "refund rounding half cents", "initial")
        self.assertGreater(len(result["records"]), 1)
        self.assertLess(len(result["records"]), 8)
        self.assertLessEqual(delivery_bytes(result["records"]), SOURCE_DELIVERY_BYTES)

    def test_a_lookup_adds_the_amendment_of_the_delivered_source(self):
        ids = self.decision()
        amendment = self.source_record(AMENDMENT, "chat-2", 0)
        decoys = [
            self.source_record(text, f"decoy-{n}", 0) for n, text in enumerate(DECOYS)
        ]
        result = self.s.recall("new", "refund rounding half cents", "initial")
        delivered = [r["id"] for r in result["records"]]
        self.assertLessEqual(set(ids), set(delivered))
        self.assertIn(amendment, delivered)
        self.assertFalse(set(decoys) & set(delivered))

    def test_records_without_a_source_keep_the_recall_budget(self):
        for n, text in enumerate(DECISION):
            mid = self.s.submit("old", text, "Evidence.", ["r"])["id"]
            self.s.edit(mid, "verify", "Confirmed by maintainer.")
        result = self.s.recall("new", "refund rounding half cents", "initial")
        self.assertEqual(len(result["records"]), 1)

    def test_a_retried_submit_keeps_the_first_source(self):
        first = self.s.submit(
            "old", DECISION[0], "Evidence.", ["r"], source="chat-1", part=0
        )
        again = self.s.submit(
            "old", DECISION[0], "Evidence.", ["r"], source="chat-9", part=4
        )
        self.assertEqual(first["id"], again["id"])
        rows = self.s.db.execute("SELECT source,part FROM record_sources").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("chat-1", 0)])

    def test_an_older_store_without_the_source_table_opens(self):
        self.record("Round the charge down.", "r")
        self.s.db.execute("DROP TABLE record_sources")
        self.s.db.commit()
        self.s.close()
        store = Store(self.root)
        result = store.recall("new", "charge", "initial")
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(
            store.db.execute("SELECT count(*) FROM record_sources").fetchone()[0], 0
        )

    def test_another_repository_has_its_own_sources(self):
        self.decision()
        other = Store(self.repo("separate"))
        self.assertEqual(
            other.db.execute("SELECT count(*) FROM record_sources").fetchone()[0], 0
        )
