"""Exercise the JSONL commands across separate repository stores."""

import io
import json
import sqlite3
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.cli import main
from mem_construct.memory.application.store import Store
from mem_construct.memory.interface.exchange import format_record


class RecordExchangeTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        self.target = self.repo("clone")
        catalog = Path(".memory/domains.json")
        (self.target / catalog).parent.mkdir()
        (self.target / catalog).write_bytes((self.root / catalog).read_bytes())
        self.path = self.base / "memories.jsonl"

    def run_cli(self, root: Path, *args: str, error: bool = False) -> str:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", ["memc", "--project", str(root), *args]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            if error:
                with self.assertRaises(SystemExit) as failure:
                    main()
                self.assertEqual(failure.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                return err.getvalue()
            main()
        return out.getvalue()

    def test_legacy_preview_tracks_retries_before_and_after_verification(self) -> None:
        memory = self.record("Round refunds.", "r")
        self.path.write_text(self.run_cli(self.root, "export-jsonl", str(memory)))
        command = ("import-jsonl", str(self.path))
        target = Store(self.target)
        self.addCleanup(target.close)

        def preview_status() -> str:
            result = json.loads(self.run_cli(self.target, *command, "--dry-run"))
            return result["items"][0]["status"]

        self.assertEqual(preview_status(), "new")
        self.assertEqual(target.records(), [])
        self.assertIsNone(target.db.execute("SELECT 1 FROM record_imports").fetchone())
        self.assertEqual(
            json.loads(self.run_cli(self.target, *command))["imported"], [1]
        )
        for verified in (False, True):
            if verified:
                target.edit(1, "verify", "Confirmed.")
            self.assertEqual(preview_status(), "unchanged")
            self.assertEqual(
                json.loads(self.run_cli(self.target, *command)),
                {"imported": [], "skipped": 1},
            )
            self.assertEqual(preview_status(), "unchanged")
        self.assertEqual(len(target.records()), 1)
        self.assertIsNone(target.db.execute("SELECT 1 FROM team_heads").fetchone())

    def test_only_v2_proposes_linking_an_identical_active_memory(self) -> None:
        memory = self.record("Round refunds.", "r")
        target = Store(self.target)
        self.addCleanup(target.close)
        target.start("local", "Refund")
        local = target.submit(
            "local", "Round refunds.", "Evidence for this record.", ["r"]
        )["id"]
        target.edit(local, "verify", "Confirmed.")
        command = ("import-jsonl", str(self.path))
        for flags, expected in (([], "unchanged"), (["--v2"], "matched")):
            self.path.write_text(
                self.run_cli(self.root, "export-jsonl", *flags, str(memory))
            )
            preview = json.loads(self.run_cli(self.target, *command, "--dry-run"))
            self.assertEqual(preview["items"][0]["status"], expected)
            if not flags:
                self.assertIsNone(
                    target.db.execute("SELECT 1 FROM record_imports").fetchone()
                )
                self.assertEqual(
                    json.loads(self.run_cli(self.target, *command))["skipped"], 1
                )
                self.assertIsNotNone(
                    target.db.execute("SELECT 1 FROM record_imports").fetchone()
                )

    def test_legacy_preview_identifies_missing_domains_by_line(self) -> None:
        record = self.s.export_records([self.record("Share this.", "r")])[0]
        missing = format_record({**record, "scopes": ["absent"]})
        self.path.write_text(format_record(record) + "\n" + missing + "\n")
        error = self.run_cli(
            self.target, "import-jsonl", str(self.path), "--dry-run", error=True
        )
        self.assertIn("Line 2", error)
        self.assertIn('Missing IDs ["absent"]', error)

    def test_incremental_file_and_preview(self) -> None:
        first = self.record("First.", "r")
        self.record("Second.", "s")
        self.run_cli(self.root, "export-jsonl", "--v2", str(first))
        args = ("export-jsonl", "--since-last", "--out", str(self.path))
        self.path.write_text("Keep this.")
        self.run_cli(self.root, *args, error=True)
        self.assertEqual(self.path.read_text(), "Keep this.")
        self.path.unlink()
        self.run_cli(self.root, *args)
        self.assertEqual(json.loads(self.path.read_text())["record"]["text"], "Second.")
        command = ("import-jsonl", str(self.path))
        self.assertEqual(
            json.loads(self.run_cli(self.target, *command, "--dry-run"))["items"][0][
                "status"
            ],
            "new",
        )
        self.assertEqual(Store(self.target).records(), [])
        self.assertEqual(
            json.loads(self.run_cli(self.target, *command))["imported"], [1]
        )

    def test_only_selected_content_crosses_stores_and_requires_local_verification(
        self,
    ) -> None:
        self.record("Private knowledge.", "r")
        memory = self.s.submit(
            "old",
            "Arrondir à zéro.",
            "See line 7.\nTest passed.",
            ["r"],
            "rule",
            "Private draft.",
            check=["private-command"],
        )["id"]
        self.s.edit(memory, "verify", "Private proof.", example="1.5 → 1")
        self.s.edit(memory, "pin")
        self.s.save_check(memory, ["private-command"])
        exported = self.run_cli(self.root, "export-jsonl", str(memory), str(memory))
        self.assertTrue(exported.isascii())
        self.assertEqual(len(exported.splitlines()), 1)
        fields = json.loads(exported)
        self.assertEqual(len(fields.pop("id")), 64)
        self.assertEqual(
            fields,
            {
                "version": 1,
                "text": "Arrondir à zéro.",
                "evidence": "See line 7.\nTest passed.",
                "kind": "rule",
                "example": "1.5 → 1",
                "scopes": ["r"],
            },
        )
        self.path.write_text(exported * 2)
        args = ("import-jsonl", str(self.path))
        self.assertEqual(
            json.loads(self.run_cli(self.root, *args)), {"imported": [], "skipped": 2}
        )
        self.assertEqual(
            json.loads(self.run_cli(self.target, *args)),
            {"imported": [1], "skipped": 1},
        )
        store = Store(self.target)
        row = store.inspect(1)
        self.assertEqual(row["status"], "candidate")
        self.assertEqual(row["proposed_example"], "1.5 → 1")
        for field in ("example", "proof", "task", "proposed_check"):
            self.assertIsNone(row[field])
        self.assertFalse(row["pinned"])
        with patch("builtins.input", return_value="s"):
            self.assertIn("Arrondir à zéro.", self.run_cli(self.target, "review"))
        store.start("test", "Refund", scopes=["r"])
        self.assertEqual(store.recall("test", "Arrondir", "before")["records"], [])
        store.edit(1, "verify", "Checked locally.", example="1.5 → 1")
        self.assertEqual(self.run_cli(self.target, "export-jsonl", "1"), exported)
        self.assertEqual(
            store.recall("test", "Arrondir", "after")["records"][0]["id"], 1
        )
        self.assertEqual(store.stored_checks(), [])
        self.assertEqual(len(self.s.records()), 2)

    def test_export_rejects_missing_or_inactive_records_before_output(self) -> None:
        active = self.record("Share this.", "r")
        draft = self.s.submit("old", "Draft.", "Evidence.")["id"]
        for invalid in (draft, 9999, 2**64):
            self.run_cli(
                self.root, "export-jsonl", str(active), str(invalid), error=True
            )
        self.run_cli(self.root, "export-jsonl", error=True)

    def test_malformed_input_and_unknown_scopes_leave_no_partial_import(self) -> None:
        record = self.s.export_records([self.record("Share this.", "r")])[0]
        line = format_record(record).encode()
        for bad in (
            b"[]",
            b"\xef\xbb\xbf" + line,
            format_record({**record, "text": " Padded claim."}).encode(),
            format_record({**record, "example": "Padded example. "}).encode(),
            b"\xff",
            b"",
            b'{"version":1,' + line[1:],
            line.replace(b"Share", b"Alter"),
            line.replace(b"Share", b"\\ud800"),
            line.replace(b'"version": 1', b'"version": true'),
            *[
                json.dumps({**json.loads(line), **extra}).encode()
                for extra in (
                    {"status": "active"},
                    {"check": ["echo"]},
                    {"scopes": [3]},
                    {"text": 4},
                    {"example": []},
                )
            ],
            format_record({**record, "scopes": ["absent"]}).encode(),
            format_record({**record, "evidence": ""}).encode(),
        ):
            with self.subTest(bad=bad):
                self.path.write_bytes(line + b"\n" + bad + b"\n")
                error = self.run_cli(
                    self.target, "import-jsonl", str(self.path), error=True
                )
                self.assertIn("Line 2", error)
        self.assertEqual(Store(self.target).records(), [])

    def test_repeat_import_respects_rejection_of_a_matching_local_candidate(
        self,
    ) -> None:
        memory = self.s.submit(
            "old", "Round refunds.", "Billing test.", ["s", "r"], "rule"
        )["id"]
        self.s.edit(memory, "verify", "Confirmed.", example="1.5 → 1")
        records = self.s.export_records([memory])
        store = Store(self.target)
        store.start("local", "Refund")
        local = store.submit(
            "local", "Round refunds.", "Billing test.", ["r", "s"], "rule", "1.5 → 1"
        )["id"]
        self.assertEqual(store.import_records(records), {"imported": [], "skipped": 1})
        store.edit(local, "forget")
        preview = store.preview_records(records)
        self.assertEqual(preview["items"][0]["status"], "unchanged")
        self.assertEqual(preview["items"][0]["memory"], local)
        self.assertEqual(store.import_records(records), {"imported": [], "skipped": 1})
        self.assertEqual(store.candidates(), [])

    def test_store_rejects_padded_examples_before_import(self) -> None:
        record = self.s.export_records([self.record("Claim.", "r")])[0]
        record["example"] = " Padded."
        store = Store(self.target)
        with self.assertRaisesRegex(ValueError, "whitespace"):
            store.import_records([record])
        self.assertEqual(store.records(), [])

    def test_import_receipts_have_a_deletion_index(self) -> None:
        columns = self.s.db.execute(
            "PRAGMA index_info(record_imports_memory)"
        ).fetchall()
        self.assertEqual([column[2] for column in columns], ["memory"])

    def test_local_matches_have_a_claim_index(self) -> None:
        columns = self.s.db.execute("PRAGMA index_info(memories_text)").fetchall()
        self.assertEqual([column[2] for column in columns], ["text"])

    def test_import_survives_local_changes_and_old_store_upgrade(self) -> None:
        records = self.s.export_records([self.record("Share this.", "r")])
        old = Store(self.target)
        old.db.execute("DROP TABLE record_imports")
        old.db.close()
        store = Store(self.target)
        memory = store.import_records(records)["imported"][0]
        store.edit(memory, "scope", scopes=["s"])
        store.edit(memory, "forget")
        self.assertEqual(
            Store(self.target).import_records(records), {"imported": [], "skipped": 1}
        )
        self.assertEqual(store.inspect(memory)["status"], "forgotten")
        preview = store.deletion_preview(memory)
        store.delete_record(
            memory,
            expected_version=preview["record_version"],
            expected_effects_version=preview["effects_version"],
        )
        self.assertGreater(store.import_records(records)["imported"][0], memory)

    def test_failed_write_rolls_back_candidates_indexes_and_receipts(self) -> None:
        records = self.s.export_records(
            [self.record("First.", "r"), self.record("Second.", "s")]
        )
        store = Store(self.target)
        store.db.execute("""CREATE TEMP TRIGGER fail_second BEFORE INSERT ON record_imports
            WHEN new.memory=2 BEGIN SELECT RAISE(ABORT,'write failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "write failure"):
            store.import_records(records)
        store.db.execute("DROP TRIGGER fail_second")
        self.assertEqual(store.records(), [])
        self.assertEqual(
            store.import_records(records), {"imported": [1, 2], "skipped": 0}
        )
