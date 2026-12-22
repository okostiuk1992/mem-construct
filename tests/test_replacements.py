"""Propose the memories that a new claim replaces, and retire them on approval."""

import asyncio
import json
import os
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_ui import ServerFixture

from mem_construct.memory.application.store import Store
from mem_construct.memory.infrastructure.database import store_summary, task_memory
from mem_construct.memory.interface.review import review

PASS = [sys.executable, "-c", "pass"]


class ReplacementTests(ServerFixture):
    def draft(self, text: str, *replaces: int, **fields: object) -> int:
        return self.s.submit(
            "old",
            text,
            "Seen in refunds.py.",
            ["r"],
            replaces=[
                {"memory": old, "reason": "The code changed."} for old in replaces
            ],
            **fields,
        )["id"]

    def status(self, memory: int) -> str:
        return self.s.inspect(memory)["status"]

    def card(self, memory: int) -> dict:
        return self.api("GET", f"records/{memory}/review").json()

    def approve(self, memory: int, *retire: dict, **fields: object):
        body = {
            "submitted_evidence": True,
            "retire": [
                {"id": old["id"], "record_version": old["record_version"]}
                for old in retire
            ],
            **fields,
        }
        return self.api("POST", f"records/{memory}/verify", body)

    def test_approval_retires_an_active_memory_and_a_draft(self) -> None:
        active = self.record("Refunds round down.", "r")
        old_draft = self.draft("Refunds round to even.", active)
        new = self.draft("Refunds round up to whole cents.", old_draft)
        self.assertEqual(self.status(active), "active")
        self.assertEqual(self.status(old_draft), "candidate")

        # The new draft takes over what the old draft proposed to replace.
        replaces = self.card(new)["replaces"]
        self.assertEqual([old["id"] for old in replaces], [active, old_draft])
        reply = self.approve(new, *replaces)
        self.assertEqual(reply.status, 200, reply.json())
        self.assertEqual(self.status(active), "superseded")
        self.assertEqual(self.s.inspect(active)["replaced_by"], new)
        self.assertEqual(self.status(old_draft), "forgotten")
        history = self.s.record_review_history(old_draft)
        self.assertIn(f"Memory #{new} replaces", history[0]["evidence"])
        delivered = self.s.recall("new", "refund rounding")["records"]
        self.assertNotIn(active, [record["id"] for record in delivered])

    def test_the_user_keeps_a_memory_or_rejects_the_new_one(self) -> None:
        active = self.record("Refunds round down.", "r")
        rejected = self.draft("Refunds round up.", active)
        self.s.edit(rejected, "forget")
        self.assertEqual(self.status(active), "active")

        kept = self.draft("Refund fees round up.", active)
        both = self.approve(kept, *self.card(kept)["replaces"], replaces=active)
        self.assertIn("not both", both.json()["error"])
        self.assertEqual(self.approve(kept).status, 200)
        self.assertEqual(self.status(active), "active")

    def test_a_changed_memory_needs_a_new_comparison(self) -> None:
        active = self.record("Refunds round down.", "r")
        new = self.draft("Refunds round up.", active)
        before = self.card(new)["replaces"][0]
        self.assertFalse(before["changed"])

        self.s.edit(active, "scope", scopes=["b"])
        self.assertTrue(self.card(new)["replaces"][0]["changed"])
        refused = self.approve(new, before)
        self.assertEqual(refused.status, 400)
        self.assertEqual(refused.json()["code"], "record_changed")
        self.assertIn("Compare it again", refused.json()["error"])
        # The refusal changes neither memory.
        self.assertEqual(
            (self.status(new), self.status(active)), ("candidate", "active")
        )
        self.assertEqual(self.approve(new, self.card(new)["replaces"][0]).status, 200)
        self.assertEqual(self.status(active), "superseded")

    def test_a_replaced_draft_leaves_the_queue_until_the_decision(self) -> None:
        first = self.draft("Refunds round to even.")
        second = self.draft("Refunds round up.", first)
        summary = store_summary(self.s.folder)["by_status"]
        self.assertEqual((summary["candidate"], summary["held"]), (1, 1))
        self.assertEqual(self.s.candidate_count(), 1)
        self.assertEqual([r["id"] for r in self.s.overview_reviews()], [second])
        self.assertEqual(
            task_memory(self.s.folder, {"old"})["old"],
            {
                "delivered": [],
                "created": [first, second],
                "verified": [],
                "candidates": [second],
            },
        )
        held = {r["id"]: r["held_by"] for r in self.s.candidates()}
        self.assertEqual(held, {first: second, second: None})

        # Two drafts that name each other must not hide each other.
        self.s.submit(
            "old",
            "Refunds round to even.",
            "Seen in refunds.py.",
            ["r"],
            replaces=[{"memory": second, "reason": "Wrong."}],
        )
        self.assertEqual(self.s.candidate_count(), 1)

        self.s.edit(second, "forget")
        self.assertEqual(self.s.candidate_count(), 1)
        self.assertEqual([r["id"] for r in self.s.overview_reviews()], [first])
        self.assertNotIn("held", store_summary(self.s.folder)["by_status"])

    def test_a_conflict_needs_proof_only_when_the_other_memory_stays(self) -> None:
        active = self.record("Refund totals include the shipping fee.", "r")
        new = self.draft("Refund totals exclude the shipping fee.", active)
        card = self.card(new)
        self.assertEqual([r["relation"] for r in card["related"]], ["conflict"])
        self.assertFalse(card["approval_needs_proof"])
        self.assertIn("has a warning", self.approve(new).json()["error"])
        self.assertEqual(self.approve(new, *card["replaces"]).status, 200)

    def test_the_comparison_limit_never_hides_a_conflict(self) -> None:
        rules = [
            self.record(f"Retry a failed refund {count} times.", "r")
            for count in (4, 5, 6, 7)
        ]
        new = self.draft("Retry a failed refund 3 times.", *rules[:3])
        card = self.card(new)
        self.assertEqual({r["id"] for r in card["related"]}, set(rules))
        self.assertTrue(card["approval_needs_proof"])

    def test_an_identical_retry_keeps_the_change_visible(self) -> None:
        active = self.record("Refunds round down.", "r")
        new = self.draft("Refunds round up.", active)
        self.s.edit(active, "scope", scopes=["b"])
        self.assertEqual(self.draft("Refunds round up.", active), new)
        self.assertTrue(self.card(new)["replaces"][0]["changed"])

    def test_both_shared_memories_leave_the_team_file(self) -> None:
        first = self.record("Refunds round down.", "r")
        second = self.record("Refund fees stay.", "r")
        self.s.finish_export(self.s.prepare_export([first, second]))
        new = self.draft("Refunds round up and fees change.", first, second)
        self.approve(new, *self.card(new)["replaces"])
        exports = {e["memory"]: e["status"] for e in self.s.team_exports()}
        self.assertEqual(exports, {second: "retracted", new: "revised"})
        self.s.finish_export(self.s.prepare_export(None))
        self.assertEqual(
            [(e["memory"], e["status"]) for e in self.s.team_exports()],
            [(new, "unchanged")],
        )

    def test_submit_refuses_an_invalid_replacement_and_saves_nothing(self) -> None:
        archived = self.record("Refunds round down.", "r")
        self.s.edit(archived, "forget")
        for replaces in (
            [{"memory": archived, "reason": "Old."}],
            [{"memory": 999, "reason": "Old."}],
            [{"memory": True, "reason": "Old."}],
            [{"memory": archived, "reason": " "}],
            [{"memory": archived}],
            [{"memory": n, "reason": "Old."} for n in range(6)],
        ):
            with self.subTest(replaces=replaces), self.assertRaises(ValueError):
                self.s.submit("old", "New claim.", "Seen.", ["r"], replaces=replaces)
        self.assertEqual(self.s.candidate_count(), 0)

    def test_the_review_command_asks_and_verify_reports(self) -> None:
        active = self.record("Refunds round down.", "r")
        fees = self.record("Refund fees stay.", "r")
        held = self.draft("Refunds round to even.")
        new = self.draft("Refunds round up.", active, fees, held, check=PASS)
        answers = iter(["c", "", "n", "y"])
        said: list[str] = []
        counts = review(self.s, lambda _: next(answers), said.append)
        self.assertEqual(counts, {"accepted": 1, "rejected": 0, "skipped": 0})
        self.assertIn(f"Replaces #{active} (The code changed.)", "\n".join(said))
        self.assertEqual(
            [self.status(m) for m in (new, active, fees, held)],
            ["active", "superseded", "active", "forgotten"],
        )

        cli = [sys.executable, "-m", "mem_construct.cli", "--project", str(self.root)]
        submitted = subprocess.run(
            [*cli, "submit", "old", "Refund fees change.", "Seen.", "--replaces"]
            + [str(fees), "The fee changed."],
            capture_output=True,
            text=True,
        )
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        reply = json.loads(submitted.stdout)
        self.assertEqual(reply["replaces"], [fees])
        verified = subprocess.run(
            [*cli, "verify", str(reply["id"]), "Read refunds.py."],
            capture_output=True,
            text=True,
        )
        self.assertIn(f"#{fees} stays active", verified.stderr)
        self.assertEqual(self.status(fees), "active")

    def test_mcp_submit_takes_replaces(self) -> None:
        active = self.record("Refunds round down.", "r")

        async def exercise() -> dict:
            server = StdioServerParameters(
                command=sys.executable,
                args=["-m", "mem_construct.cli", "--project", str(self.root), "mcp"],
                env={key: os.environ[key] for key in ("MEMORY_STATE", "MEMORY_SOCKET")},
            )
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                reply = await client.call_tool(
                    "submit",
                    {
                        "task": "old",
                        "text": "Refunds round up.",
                        "evidence": "Seen in refunds.py.",
                        "replaces": [{"memory": active, "reason": "The code changed."}],
                    },
                )
                self.assertFalse(reply.isError, reply.content)
                return json.loads(reply.content[0].text)

        reply = asyncio.run(exercise())
        self.assertEqual(reply["replaces"], [active])

    def test_deletion_and_older_stores(self) -> None:
        old = self.draft("Refunds round to even.")
        new = self.draft("Refunds round up.", old)
        self.approve(new, *self.card(new)["replaces"])
        plan = self.s.deletion_preview(old)
        self.s.delete_record(
            old,
            expected_version=plan["record_version"],
            expected_effects_version=plan["effects_version"],
        )
        rows = self.s.one("SELECT count(*) AS n FROM record_replacements")
        self.assertEqual(rows["n"], 0)

        # A store of an earlier version has no such table.
        with self.s.db:
            self.s.db.execute("DROP TABLE record_replacements")
        self.assertEqual(store_summary(self.s.folder)["by_status"]["active"], 1)
        self.assertEqual(task_memory(self.s.folder, {"old"})["old"]["verified"], [new])
        self.assertEqual(Store(self.root).candidate_count(), 0)
