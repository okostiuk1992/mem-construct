"""Proposed checks and the review command, through the CLI and the MCP server."""

import asyncio
import json
import os
import shlex
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_store import ProjectFixture

from mem_construct.memory.interface.review import review, show
from mem_construct.memory.application.store import Store

PASS = [sys.executable, "-c", "pass"]
FAIL = [sys.executable, "-c", "raise SystemExit(3)"]


class ReviewTests(ProjectFixture):
    def cli(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "--project",
                str(self.root),
                *args,
            ],
            input=stdin,
            capture_output=True,
            text=True,
        )

    def status(self, memory: int) -> str:
        return self.s.inspect(memory)["status"]

    def test_submit_stores_a_check_and_never_runs_it(self):
        marker = self.base / "ran"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
        run = self.cli(
            "submit",
            "old",
            "Round refunds down.",
            "Seen in refunds.py.",
            "--check-command",
            shlex.join(command),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        memory = json.loads(run.stdout)["id"]
        self.assertEqual(self.s.inspect(memory)["proposed_check"], command)
        self.assertFalse(marker.exists())

        run = self.cli("review", stdin="a\nRead refunds.py.\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.status(memory), "active")
        self.assertFalse(marker.exists())
        self.assertEqual(self.s.stored_checks(), [])

    def test_review_decisions(self):
        passing = self.s.submit("old", "Ship in one box.", "Seen.", ["s"], check=PASS)[
            "id"
        ]
        rule = self.s.submit(
            "old",
            "Refund the full charge.",
            "Seen.",
            ["r"],
            kind="rule",
            example="Charge 10 gives refund 10.",
            check=FAIL,
        )["id"]
        rejected = self.s.submit("old", "Use blue buttons.", "Seen.", ["b"])["id"]
        skipped = self.s.submit("old", "Bill monthly.", "Seen.", ["b"])["id"]

        keys = "c\n" + "c\na\nChecked with the owner.\n" + "r\n" + "s\n"
        run = self.cli("review", stdin=keys)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Proposed check:", run.stdout)
        self.assertIn("The check failed with exit code 3.", run.stdout)
        self.assertIn(
            "Accepted 2, rejected 1, skipped 1. 1 candidates wait.", run.stdout
        )

        self.assertEqual(self.status(passing), "active")
        self.assertEqual([c["command"] for c in self.s.stored_checks()], [PASS])
        self.assertEqual(self.status(rule), "active")
        self.assertEqual(self.s.inspect(rule)["example"], "Charge 10 gives refund 10.")
        self.assertEqual(self.status(rejected), "forgotten")
        self.assertEqual(self.status(skipped), "candidate")

    def test_rule_without_example_and_domain_edit(self):
        rule = self.s.submit(
            "old", "Refunds need approval.", "Seen.", ["b"], kind="rule"
        )["id"]
        run = self.cli(
            "review", stdin="a\n\nd\nr\ne\nRefund 50 waits for approval.\na\nAsked.\n"
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        record = self.s.inspect(rule)
        self.assertEqual(record["status"], "active")
        self.assertEqual(json.loads(record["scopes"]), ["r"])
        self.assertEqual(record["example"], "Refund 50 waits for approval.")

    def test_bad_input_keeps_the_record(self):
        memory = self.s.submit("old", "Use cents.", "Seen.", ["b"])["id"]
        run = self.cli("review", stdin="x\nd\nnope\na\n\nq\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Choose one of the keys.", run.stdout)
        self.assertIn("Not done: Unknown domain ID.", run.stdout)
        self.assertEqual(self.status(memory), "candidate")

    def test_control_characters_are_refused_and_escaped(self):
        hidden = ["sh", "-c", "touch x #\r\x1b[2KProposed check: pytest"]
        with self.assertRaisesRegex(ValueError, "printable"):
            self.s.submit("old", "Hide a command.", "Seen.", ["b"], check=hidden)
        self.s.submit("old", "Fake\r\x1b[2KClaim: safe.", "Seen\u202e.", ["b"])
        run = self.cli("review", stdin="q\n")
        self.assertIn("Claim: Fake\\r\\x1b[2KClaim: safe.", run.stdout)
        self.assertIn("Evidence: Seen\\u202e.", run.stdout)

    def test_a_later_claim_with_the_same_check_flags_the_earlier_claim(self):
        self.s.start("first", "Fix scans")
        self.s.start("second", "Fix scans")

        def submit(task: str, text: str, check: list[str] | None) -> int:
            return self.s.submit(task, text, "Seen.", ["r"], check=check)["id"]

        old = submit("first", "Scans omit aliases.", PASS)
        submit("first", "Seed one egg.", FAIL)
        submit("first", "Keep the photo.", None)
        submit("first", "Seed one egg for each recipe.", PASS)
        submit("second", "Scans keep aliases.", PASS)

        def newer() -> dict | None:
            record = next(r for r in self.s.candidates() if r["id"] == old)
            self.assertEqual("out of date" in show(record), bool(record["newer_claim"]))
            return record["newer_claim"]

        self.assertIsNone(newer())
        fixed = submit("first", "Only raw scans omit aliases.", PASS)
        expected = {"id": fixed, "text": "Only raw scans omit aliases."}
        self.assertEqual(newer(), expected)
        self.s.edit(fixed, "verify", "Read it.")
        self.assertEqual(newer(), expected)
        self.s.edit(fixed, "forget")
        self.assertIsNone(newer())

    def test_review_never_overwrites_a_decision_made_elsewhere(self):
        accepted = self.s.submit("old", "Ship by sea.", "Seen.", ["s"], check=PASS)[
            "id"
        ]
        rejected = self.s.submit("old", "Ship by air.", "Seen.", ["s"])["id"]
        answers = iter(["c", "r"])
        lines = []

        def ask(prompt):
            # Another process decides while the prompt waits.
            other = Store(self.root)
            if prompt.endswith("> ") and lines.count("prompt") == 0:
                other.edit(accepted, "forget")
            if prompt.endswith("> ") and lines.count("prompt") == 1:
                other.edit(rejected, "verify", "Owner checked.")
            lines.append("prompt")
            return next(answers)

        said = []
        counts = review(self.s, ask, said.append)
        self.assertEqual(counts, {"accepted": 0, "rejected": 0, "skipped": 0})
        self.assertEqual(sum("no longer candidate" in line for line in said), 2)
        self.assertEqual(self.status(accepted), "forgotten")
        self.assertEqual(self.s.stored_checks(), [])
        self.assertEqual(self.status(rejected), "active")
        self.assertEqual(self.s.inspect(rejected)["proof"], "Owner checked.")

    def test_unusable_keys_and_end_of_input(self):
        memory = self.s.submit("old", "Use cents.", "Seen.", ["b"])["id"]
        run = self.cli("review", stdin="c\nd\n\na\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Choose one of the keys.", run.stdout)
        self.assertIn("Give at least one domain ID.", run.stdout)
        self.assertIn(
            "Accepted 0, rejected 0, skipped 0. 1 candidates wait.", run.stdout
        )
        self.assertEqual(self.status(memory), "candidate")

    def test_retried_submit_reports_the_stored_check(self):
        first = self.s.submit("old", "Pack fragile items.", "Seen.", ["s"])
        retry = self.s.submit("old", "Pack fragile items.", "Seen.", ["s"], check=PASS)
        self.assertEqual(retry, {**first, "proposed_check": PASS})
        other = self.s.submit("old", "Pack fragile items.", "Seen.", ["s"], check=FAIL)
        self.assertEqual(other["proposed_check"], PASS)

    def test_invalid_checks_are_refused(self):
        for check in ([], ["", "x"], "pytest", ["x"] * 33):
            with self.assertRaisesRegex(ValueError, "Give the check"):
                self.s.submit("old", f"Claim {check!r}.", "Seen.", ["b"], check=check)

    def test_checks_require_separate_arguments_and_allow_paths_with_spaces(self):
        for program in ("Run the resolver test with mixed routing.", "make test", " "):
            with self.assertRaisesRegex(ValueError, "executable"):
                self.s.submit("old", "Round down.", "Seen.", ["b"], check=[program])
        command = ["./test tools/check", "two words"]
        record = self.s.submit("old", "Round down.", "Seen.", ["b"], check=command)
        self.assertEqual(self.s.inspect(record["id"])["proposed_check"], command)

    def test_legacy_manual_steps_do_not_offer_execution(self):
        memory = self.s.submit("old", "Use cents.", "Seen.", ["b"])["id"]
        steps = "Run the resolver test with mixed routing."
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_checks(memory,command) VALUES(?,?)",
                (memory, json.dumps([steps])),
            )
        run = self.cli("review", stdin="c\nq\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f"Manual verification: {steps}", run.stdout)
        self.assertNotIn("[c]", run.stdout)
        self.assertEqual(self.status(memory), "candidate")

    def test_review_does_not_verify_a_new_claim_with_the_displayed_command(self):
        memory = self.s.submit("old", "Use cents.", "Seen.", ["b"], check=PASS)["id"]
        answers = iter(("c", "q"))

        def ask(prompt: str) -> str:
            answer = next(answers)
            if answer == "c":
                self.s.apply_record_improvement(
                    memory,
                    {
                        "text": "Use euros.",
                        "evidence": "Changed.",
                        "example": None,
                        "check": PASS,
                    },
                    expected_version=self.s.inspect(memory)["record_version"],
                )
            return answer

        review(self.s, ask, lambda message: None)
        self.assertEqual(self.status(memory), "candidate")
        self.assertFalse(self.s.stored_checks())

    def test_review_refuses_a_check_replaced_after_display(self):
        memory = self.s.submit("old", "Use cents.", "Seen.", ["b"], check=PASS)["id"]
        answers = iter(("c", "q"))

        def ask(prompt: str) -> str:
            answer = next(answers)
            if answer == "c":
                with self.s.db:
                    self.s.db.execute(
                        "UPDATE proposed_checks SET command=? WHERE memory=?",
                        (json.dumps(["Run the resolver test."]), memory),
                    )
            return answer

        said = []
        review(self.s, ask, said.append)
        self.assertIn("The suggested check changed.", "\n".join(said))
        self.assertEqual(self.status(memory), "candidate")

    def test_mcp_submit_takes_a_check(self):
        async def exercise():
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
                        "text": "Ship heavy parcels by truck.",
                        "evidence": "Seen in shipping.py.",
                        "scopes": ["s"],
                        "check": PASS,
                    },
                )
                self.assertFalse(reply.isError, reply.content)
                return json.loads(reply.content[0].text)["id"]

        memory = asyncio.run(exercise())
        self.assertEqual(self.s.inspect(memory)["proposed_check"], PASS)
