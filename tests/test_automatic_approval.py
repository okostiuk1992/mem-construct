"""Approve a fact or a pitfall after its allowed check passes on committed files."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_ui import ServerFixture

from mem_construct.agents.interface.hooks import stop_hook
from mem_construct.memory.application.checks import approve_checked_candidates
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import (
    allows_command,
)
from mem_construct.memory.infrastructure.check_process import run_saved_check

CHECK = [sys.executable, "check.py"]


class ApprovalCommandTests(unittest.TestCase):
    def test_only_a_test_runner_accepts_more_arguments(self) -> None:
        pytest = ["poetry", "run", "pytest"]
        self.assertTrue(allows_command(pytest, [*pytest, "-q", "tests/a.py::test[x]"]))
        self.assertTrue(allows_command(pytest, [*pytest, "-k", "late and not early"]))
        for added in (
            "/tmp/test_x.py",
            "~/test_x.py",
            "../x.py",
            "tests/../../x.py",
            "--rootdir=$HOME/x",
            "-c/tmp/x.ini",
            "-s/tmp/x",
            "-p",
            "pythonpath=src /tmp/x",
            '--config={"rootDir":"/tmp/x"}',
            "@args.txt",
        ):
            self.assertFalse(allows_command(pytest, [*pytest, added]), added)
        for allowed in (
            ["pytest"],
            [".venv/bin/pytest"],
            ["python3", "-m", "unittest"],
            ["poetry", "run", "python", "-m", "pytest"],
            ["npx", "jest"],
        ):
            self.assertTrue(
                allows_command(allowed, [*allowed, "tests.test_a"]), allowed
            )
        unittest = ["python3", "-m", "unittest"]
        discover = [*unittest, "discover", "-s", "tests", "-p", "test_a.py"]
        self.assertTrue(allows_command(unittest, discover))
        for flag in ("-v", "-t", "-f"):
            jest = ["npx", "jest"]
            self.assertFalse(allows_command(jest, [*jest, flag, "a.test.js"]), flag)
        for allowed in (["make", "pytest"], ["npm", "run", "jest"], [*pytest, "-q"]):
            self.assertTrue(allows_command(allowed, allowed))
            self.assertFalse(allows_command(allowed, [*allowed, "deploy"]), allowed)
        self.assertFalse(allows_command(pytest, ["poetry", "run", "python", "-c", "x"]))
        for runner in ("make", "gmake", "/usr/bin/make", "just"):
            allowed = [runner, "test"]
            self.assertTrue(allows_command(allowed, allowed))
            for added in ("deploy", "--eval=$(shell ./x)", "FLAGS=$(shell ./x)"):
                self.assertFalse(allows_command(allowed, [*allowed, added]), added)

    def test_a_timeout_stops_the_child_processes(self):
        with self.subTest("A shell starts a long child."):
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_saved_check(
                    ["sh", "-c", "sleep 30 & echo $!; wait"],
                    Path.cwd(),
                    self.keep_output,
                    timeout=0.5,
                )
            self.assertLess(time.monotonic() - started, 10)
            child = int(self.output)
            for _ in range(50):
                if not self.is_running(child):
                    break
                time.sleep(0.1)
            self.assertFalse(self.is_running(child))
        with self.subTest("A check closes its output and hangs."):
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_saved_check(
                    ["sh", "-c", "exec >/dev/null 2>&1; sleep 30"],
                    Path.cwd(),
                    self.keep_output,
                    timeout=0.5,
                )
            self.assertLess(time.monotonic() - started, 10)

    output = b""

    def keep_output(self, chunk: bytes) -> None:
        self.output += chunk

    def is_running(self, pid: int) -> bool:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        return bool(state) and not state.startswith("Z")


class AutomaticApprovalTests(ServerFixture):
    def setUp(self) -> None:
        super().setUp()
        self.write_check("raise SystemExit(0)\n")
        self.s.save_approval_commands([CHECK])

    def write_check(self, code: str) -> None:
        (self.s.root / "check.py").write_text(code)
        self.git("add", "check.py")
        self.git("commit", "-qm", "Change the check")

    def git(self, *arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.s.root), "-c", "user.name=t", "-c", "user.email=t@t"]
            + list(arguments),
            check=True,
        )

    def draft(self, text: str = "Refunds keep the fee.", **fields: object) -> int:
        fields = {"kind": "fact", "check": CHECK, **fields}
        return self.s.submit("old", text, "Seen in refunds.py.", ["r"], **fields)["id"]

    def status(self, memory: int) -> str:
        return self.s.inspect(memory)["status"]

    def run_checks(self) -> list[int]:
        return approve_checked_candidates(self.s, "old")

    def test_a_passing_check_approves_and_undo_returns_the_memory(self) -> None:
        older = self.draft("Refunds keep half of the fee.")
        memory = self.draft(
            replaces=[{"memory": older, "reason": "I misread the code."}]
        )
        self.assertEqual(self.run_checks(), [memory])
        self.assertEqual(self.status(older), "forgotten")
        record = next(r for r in self.s.records() if r["id"] == memory)
        self.assertTrue(record["auto_approved"])
        self.assertTrue(record["proof"].startswith("Automatic check: Exit code 0"))
        self.assertEqual(record["saved_check"], CHECK)

        reply = self.api("POST", f"records/{memory}/reopen", {}).json()
        self.assertEqual((reply["status"], reply["held_by"]), ("candidate", None))
        self.assertEqual(self.status(older), "candidate")
        self.assertEqual(self.s.candidate_count(), 1)
        actions = [row["action"] for row in self.s.project_activity()]
        self.assertIn("returned to review", actions)
        # The user returned it, so it never becomes active again without the user.
        self.assertEqual(self.run_checks(), [])

    def test_only_an_automatic_approval_can_return(self) -> None:
        memory = self.record("Refunds round down.", "r")
        self.assertEqual(self.api("POST", f"records/{memory}/reopen", {}).status, 400)
        self.assertEqual(self.status(memory), "active")

    def test_a_manual_proof_removes_the_automatic_label(self) -> None:
        memory = self.draft()
        self.run_checks()
        self.s.edit(memory, "verify", "Read refunds.py.")
        record = next(r for r in self.s.records() if r["id"] == memory)
        self.assertFalse(record["auto_approved"])

    def test_decisions_that_need_the_user_wait(self) -> None:
        active = self.record("Retry a failed refund 5 times.", "r")
        waiting = {
            "rule": self.draft("Refund at most 5 dollars.", kind="rule", example="5"),
            "other kind": self.draft("Refunds use a queue.", kind="decision"),
            "conflict": self.draft("Retry a failed refund 3 times."),
            "retires": self.draft(
                "Refunds never retry.",
                replaces=[{"memory": active, "reason": "The code changed."}],
            ),
            "no check": self.draft("Refunds send an email.", check=None),
            "other command": self.draft(
                "Refunds log the user.", check=[sys.executable, "other.py"]
            ),
            "no domain": self.s.submit(
                "old", "Zebras graze.", "Seen.", ["unknown"], check=CHECK
            )["id"],
        }
        self.assertEqual(self.run_checks(), [])
        for reason, memory in waiting.items():
            self.assertEqual(self.status(memory), "candidate", reason)
            self.assertIsNone(self.s.read_automatic_check(memory), reason)

    def test_a_failed_check_keeps_the_candidate_and_shows_the_result(self) -> None:
        self.write_check("print('api_key=abcdefghijklmnop1234')\nraise SystemExit(3)\n")
        memory = self.draft()
        self.assertEqual(self.run_checks(), [])
        card = self.api("GET", f"records/{memory}/review").json()
        self.assertEqual(card["automatic_check"]["exit_code"], 3)
        self.assertNotIn("abcdefghijklmnop1234", card["automatic_check"]["output"])
        self.write_check("raise SystemExit(0)\n")
        self.assertEqual(self.run_checks(), [])

    def test_uncommitted_files_leave_the_run_for_a_later_stop(self) -> None:
        memory = self.draft()
        (self.s.root / "check.py").write_text("pass\n")
        self.assertEqual(self.run_checks(), [])
        self.git("commit", "-qam", "Keep the change")
        self.assertEqual(self.run_checks(), [memory])

    def test_an_uncommitted_domain_file_does_not_block_the_run(self) -> None:
        catalog = self.s.catalog_path()
        self.git("add", "-f", str(catalog))
        self.git("commit", "-qm", "Track the domains")
        memory = self.draft()
        catalog.write_text(catalog.read_text() + "\n")
        self.assertEqual(self.run_checks(), [memory])

    def test_a_check_that_changes_the_files_counts_for_nothing(self) -> None:
        self.write_check("open('check.py', 'a').write('# changed')\n")
        memory = self.draft()
        self.assertEqual(self.run_checks(), [])
        self.assertEqual(self.status(memory), "candidate")
        self.assertIsNone(self.s.read_automatic_check(memory))

    def test_a_memory_that_changed_during_the_check_waits(self) -> None:
        memory = self.draft()

        def edit(*_: object, **__: object) -> tuple[int, str]:
            self.s.edit(memory, "scope", scopes=["project"])
            return 0, ""

        with patch("mem_construct.memory.application.checks.run_saved_check", edit):
            self.assertEqual(self.run_checks(), [])
        self.assertEqual(self.status(memory), "candidate")

    def test_competing_drafts_and_repeated_claims_wait(self) -> None:
        self.draft("Retry a failed refund 5 times.")
        self.draft("Retry a failed refund 3 times.", kind="rule", example="3")
        self.s.start("other", "Another task")
        active = self.s.submit("other", "Refunds send an email.", "Seen.", ["r"])["id"]
        self.s.edit(active, "verify", "Read it.")
        repeated = self.draft("Refunds send an email.")
        self.assertEqual(self.run_checks(), [])
        related = self.api("GET", f"records/{repeated}/review").json()["related"]
        self.assertEqual([r["id"] for r in related], [active])

        self.draft("Refunds keep the fee.")
        with patch.object(Store, "_nearest_active_record", return_value=(active, 0.9)):
            self.assertEqual(self.run_checks(), [])

    def test_a_silent_worker_blocks_the_approval_when_vectors_exist(self) -> None:
        self.draft()
        self.assertFalse(self.s.repeats_active_memory("Refunds keep the fee."))
        self.s.db.execute("PRAGMA foreign_keys=OFF")
        self.s.db.execute("INSERT INTO vector_sources(memory,digest) VALUES(99,'x')")
        self.s.db.commit()
        with (
            patch(
                "mem_construct.memory.application.store_records.embed",
                return_value=None,
            ),
            patch(
                "mem_construct.memory.application.store_approvals.embed",
                return_value=None,
            ),
        ):
            self.assertTrue(self.s.repeats_active_memory("Refunds keep the fee."))

    def test_an_earlier_decision_keeps_the_memory_with_the_user(self) -> None:
        rejected = self.draft()
        self.s.edit(rejected, "forget")
        self.s.edit(rejected, "restore")
        replaced = self.draft("Refunds send an email.")
        self.s.edit(replaced, "verify", "Read it.")
        newer = self.draft("Refunds send a letter.")
        self.s.edit(newer, "verify", "Read it.", replaces=replaced)
        self.s.edit(replaced, "restore")
        self.assertEqual(self.run_checks(), [])
        self.assertEqual(self.status(rejected), "candidate")
        self.assertEqual(self.status(replaced), "candidate")

    def test_an_approval_retires_only_routine_drafts_of_its_task(self) -> None:
        rule = self.draft("Refund at most 5 dollars.", kind="rule", example="5")
        self.s.start("other", "Another task")
        other = self.s.submit("other", "Refunds run at noon.", "Seen.", ["r"])["id"]
        for old in (rule, other):
            self.draft(
                f"Refund claim that replaces draft {old}.",
                replaces=[{"memory": old, "reason": "The code changed."}],
            )
        self.assertEqual(self.run_checks(), [])
        self.assertEqual(self.status(rule), "candidate")
        self.assertEqual(self.status(other), "candidate")

    def test_a_check_that_disappears_during_the_run_keeps_the_candidate(self) -> None:
        first = self.draft()
        second = self.draft("Refunds send an email.")

        def drop_check(*_: object, **__: object) -> tuple[int, str]:
            with self.s.db:
                self.s.db.execute(
                    "DELETE FROM proposed_checks WHERE memory=?", (first,)
                )
            return 0, ""

        with patch(
            "mem_construct.memory.application.checks.run_saved_check", drop_check
        ):
            self.assertEqual(self.run_checks(), [second])
        self.assertEqual(self.status(first), "candidate")

    def test_turning_it_off_stops_the_checks_that_are_left(self) -> None:
        first = self.draft()
        second = self.draft("Refunds send an email.")

        def turn_off(*_: object, **__: object) -> tuple[int, str]:
            self.s.save_approval_commands([])
            return 0, ""

        with patch("mem_construct.memory.application.checks.run_saved_check", turn_off):
            self.assertEqual(self.run_checks(), [])
        self.assertEqual(self.status(first), "candidate")
        self.assertIsNone(self.s.read_automatic_check(second))

    def test_a_new_code_file_blocks_the_run_and_a_new_data_file_does_not(self) -> None:
        memory = self.draft()
        (self.s.root / "test_new.py").write_text("pass\n")
        self.assertEqual(self.run_checks(), [])
        (self.s.root / "test_new.py").unlink()
        (self.s.root / "screenshot.png").write_bytes(b"\x89PNG\0\0")
        (self.s.root / "words.txt").write_text("refund\n")
        self.assertEqual(self.run_checks(), [memory])

    def test_one_project_has_one_run_at_a_time(self) -> None:
        self.draft()
        second = self.draft("Refunds send an email.")
        self.assertTrue(self.s.claim_automatic_check(second))
        self.assertFalse(self.s.claim_automatic_check(second))
        self.assertEqual(self.run_checks(), [])

    def test_the_page_saves_the_commands_and_an_empty_list_turns_it_off(self) -> None:
        command = " ".join(CHECK)
        reply = self.api("GET", "approvals").json()
        self.assertEqual(reply["commands"], [command])
        for lines in ([f"make {self.s.root}/x"], ["make 'test"], [""], "make test"):
            reply = self.api("POST", "approvals", {"commands": lines})
            self.assertEqual(reply.status, 400, lines)
        self.assertEqual(self.s.approval_commands(), [CHECK])
        self.api("POST", "approvals", {"commands": []})
        self.draft()
        self.assertEqual(self.run_checks(), [])

    def test_stop_starts_the_checks_and_the_command_approves(self) -> None:
        memory = self.draft()
        self.s.record_host_turn("old", "old", "t1", None)
        request = {
            "hook_event_name": "Stop",
            "cwd": str(self.s.root),
            "session_id": "old",
            "stop_hook_active": True,
        }
        start = "mem_construct.agents.interface.hooks.start_in_background"
        with (
            patch.dict(os.environ, {"MEMORY_STATE": str(self.s.folder.parent)}),
        ):
            with patch(start) as started:
                stop_hook(request, host="claude")
            started.assert_called_once_with(str(self.s.root), "auto-approve", "old")
            run = subprocess.run(
                [sys.executable, "-m", "mem_construct.cli", "--project"]
                + [str(self.s.root), "auto-approve", "old"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(json.loads(run.stdout), {"approved": [memory]}, run.stderr)
            with patch(start) as started:
                stop_hook(request, host="claude")
            started.assert_not_called()
