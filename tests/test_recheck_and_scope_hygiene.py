import argparse
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.agents.interface.hooks import context
from mem_construct.cli import StoreCommand, run_recheck
from mem_construct.memory.application.checks import run_check
from mem_construct.memory.application.store import Store
from mem_construct.memory.infrastructure.check_process import (
    OUTPUT_TAIL_CHARS,
    output_tail,
    run_saved_check,
)
from mem_construct.memory.domain.records import (
    CheckVerdict,
    describe_check_failure,
    is_check_out_of_date,
)
from mem_construct.memory.application.store_records import OLD_CHECK_COMMITS
from mem_construct.memory.interface.review import reminder


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def commit_file(root: Path, rel: str, content: str, message: str) -> str:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git(root, "add", rel)
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "-m",
        message,
    )
    return git(root, "rev-parse", "HEAD")


class RecheckAndScopeHygieneTests(ProjectFixture):
    def cli(
        self, *args: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", *args],
            cwd=cwd or self.root,
            text=True,
            capture_output=True,
        )

    def test_recheck_deduplicates_commands_and_refreshes_revision(self) -> None:
        commit_file(self.root, "app.py", "x = 1\n", "init")
        first = self.record("First rule.", "r")
        second = self.record("Second rule.", "r")
        marker = self.base / "runs.txt"
        probe = (
            f"import pathlib; p = pathlib.Path({str(marker)!r}); "
            "p.write_text(p.read_text() + '1' if p.exists() else '1')"
        )
        cmd = [sys.executable, "-c", probe]
        self.s.save_check(first, cmd)
        self.s.save_check(second, cmd)

        # Advance 21 commits on a file in domain 'r' (refund) so both checks become stale.
        for i in range(OLD_CHECK_COMMITS + 1):
            commit_file(self.root, "refund/logic.py", f"v = {i}\n", f"commit {i}")

        self.assertEqual(len(self.s.stale_checks()), 2)
        self.assertNotIn("saved checks", reminder(self.s))
        rechecked = self.cli("recheck")
        self.assertEqual(rechecked.returncode, 0, rechecked.stderr)
        rows = json.loads(rechecked.stdout)
        self.assertEqual([r["id"] for r in rows], [first, second])
        self.assertTrue(all(r["passed"] for r in rows))
        self.assertEqual(marker.read_text(), "1")

        head = git(self.root, "rev-parse", "HEAD")
        self.assertEqual(self.s.stored_checks([first])[0]["revision"], head)
        self.assertEqual(self.s.stored_checks([second])[0]["revision"], head)
        self.assertEqual(self.s.stale_checks(), [])

    def test_recheck_stale_runs_only_stale_and_rejects_ids(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        stale_id = self.record("Refund rule.", "r")
        fresh_id = self.record("Shipping rule.", "s")
        self.s.save_check(stale_id, [sys.executable, "-c", "pass"])
        for i in range(OLD_CHECK_COMMITS + 1):
            commit_file(self.root, "refund/a.py", f"a = {i + 2}\n", f"refund {i}")
        self.s.save_check(fresh_id, [sys.executable, "-c", "pass"])

        res = self.cli("recheck", "--stale")
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)
        self.assertEqual([r["id"] for r in rows], [stale_id])

        none_stale = self.cli("recheck", "--stale")
        self.assertEqual(none_stale.returncode, 0, none_stale.stderr)
        self.assertEqual(json.loads(none_stale.stdout), [])

        bad = self.cli("recheck", "--stale", str(stale_id))
        self.assertNotEqual(bad.returncode, 0)

    def age_checks(self) -> None:
        for i in range(OLD_CHECK_COMMITS + 1):
            commit_file(self.root, "refund/a.py", f"a = {i + 2}\n", f"refund {i}")

    def test_recall_names_a_stale_check_until_a_run(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("A refund rounds down.", "r")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])

        def lookup() -> dict:
            return self.s.recall("new", "refund rounds down", "retry")

        self.assertEqual([r["id"] for r in lookup()["records"]], [rule])
        self.assertNotIn("stale_checks", lookup())
        self.assertNotIn("stale_checks", context(lookup()))
        self.age_checks()
        self.assertEqual(lookup()["stale_checks"], [rule])
        self.assertNotIn("evidence_warnings", lookup())
        shown = context(lookup())
        self.assertIn(f'"stale_checks":[{rule}]', shown)
        self.assertIn("memc recheck ID", shown)
        # The history keeps the delivery without the state of the check.
        saved = self.s.one("SELECT result FROM events")["result"]
        self.assertNotIn("stale_checks", saved)

        self.assertEqual(self.cli("recheck", str(rule)).returncode, 0)
        self.assertNotIn("stale_checks", lookup())

    def test_a_check_of_another_branch_is_not_old(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("A refund rounds down.", "r")
        main = git(self.root, "branch", "--show-current")
        git(self.root, "checkout", "-q", "-b", "feature")
        commit_file(self.root, "refund/b.py", "b = 1\n", "feature")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])
        git(self.root, "checkout", "-q", main)
        commit_file(self.root, "refund/a.py", "a = 0\n", "main")
        self.assertEqual(self.s.stale_checks(), [])
        # The branch check is old after 20 commits on main.
        self.age_checks()
        self.assertEqual([c["memory"] for c in self.s.stale_checks()], [rule])
        # Git no longer has the commit of a deleted branch.
        with self.s.db:
            self.s.db.execute("UPDATE checks SET revision=?", ("0" * 39 + "1",))
        self.assertEqual([c["memory"] for c in self.s.stale_checks()], [rule])

    def test_a_git_failure_keeps_the_recalled_records(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("A refund rounds down.", "r")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])
        self.age_checks()
        error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with (
            patch(
                "mem_construct.memory.application.store_records.committed_changed_files",
                side_effect=error,
            ),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            result = self.s.recall("new", "refund rounds down", "retry")
        self.assertEqual([r["id"] for r in result["records"]], [rule])
        self.assertNotIn("stale_checks", result)
        self.assertIn("UnicodeDecodeError", stderr.getvalue())

    def test_a_failed_check_warns_and_is_not_stale_in_a_recall(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("A refund rounds down.", "r")
        self.s.save_check(rule, [sys.executable, "-c", "raise SystemExit(1)"])
        self.age_checks()
        self.assertEqual(self.cli("recheck", str(rule)).returncode, 1)
        result = self.s.recall("new", "refund rounds down", "retry")
        self.assertIn(str(rule), result["evidence_warnings"])
        self.assertNotIn("stale_checks", result)

    def test_a_recheck_with_changed_files_saves_no_result(self) -> None:
        old = commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("Refund rule.", "r")
        change = "open('refund/a.py', 'a').write('b = 1')"
        commit = (
            "import subprocess; subprocess.run(['git', '-c', 'user.name=t', '-c', "
            "'user.email=t@example.com', 'commit', '-q', '--allow-empty', '-m', 'x'], check=True)"
        )
        for command, dirty in (
            ("pass", True),
            ("raise SystemExit(1)", True),
            (change, False),
            (commit, False),
        ):
            with self.subTest(command=command, dirty=dirty):
                git(self.root, "checkout", "-q", "refund/a.py")
                self.s.save_check(rule, [sys.executable, "-c", command])
                with self.s.db:
                    self.s.db.execute("UPDATE checks SET revision=?", (old,))
                if dirty:
                    (self.root / "refund/a.py").write_text("a = 3\n")
                ran = self.cli("recheck", str(rule))
                self.assertFalse(json.loads(ran.stdout)[0]["saved"])
                self.assertIn("not saved", ran.stderr)
                self.assertEqual(self.s.stored_checks([rule])[0]["revision"], old)
                self.assertIsNone(self.s.latest_check_failure(rule))

    def test_a_recheck_updates_each_memory_with_the_command(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        first, second = self.record("First rule.", "r"), self.record("Second.", "r")
        for memory in (first, second):
            self.s.save_check(memory, [sys.executable, "-c", "pass"])
        self.age_checks()
        rows = json.loads(self.cli("recheck", str(second)).stdout)
        self.assertEqual([r["id"] for r in rows], [second, first])
        self.assertTrue(all(r["saved"] for r in rows))
        self.assertEqual(self.s.stale_checks(), [])

    def test_a_failed_history_query_marks_no_check_as_stale(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("Refund rule.", "r")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])
        first = git(self.root, "rev-parse", "HEAD")
        middle = commit_file(self.root, "refund/a.py", "a = 0\n", "middle")
        self.age_checks()
        # Git still has the commit of the check, but cannot read the history after it.
        (self.root / ".git/objects" / middle[:2] / middle[2:]).unlink()
        git(self.root, "cat-file", "-e", first)
        with self.assertRaises(subprocess.CalledProcessError):
            self.s.stale_checks()

    def test_a_merge_of_many_commits_makes_a_check_old(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("Refund rule.", "r")
        main = git(self.root, "branch", "--show-current")
        git(self.root, "checkout", "-q", "-b", "feature")
        self.age_checks()
        git(self.root, "checkout", "-q", main)
        commit_file(self.root, "other.py", "b = 1\n", "main")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        git(self.root, *identity, "merge", "-q", "--no-edit", "feature")
        self.assertEqual([c["memory"] for c in self.s.stale_checks()], [rule])

    def test_a_command_that_changes_files_taints_the_next_result(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        first, second, third = (self.record(f"Rule {n}.", "r") for n in range(3))
        for memory, text in ((first, "a = 2"), (second, "a = 1")):
            script = f"open('refund/a.py', 'w').write('{text}\\n')"
            self.s.save_check(memory, [sys.executable, "-c", script])
        self.s.save_check(third, [sys.executable, "-c", "pass"])
        ran = self.cli("recheck", str(first), str(second), str(third))
        rows = json.loads(ran.stdout)
        # The second command restores the file, so only the third one ran on the commit.
        self.assertEqual(
            {r["id"]: r["saved"] for r in rows},
            {first: False, second: False, third: True},
        )

    def test_a_branch_change_during_the_selection_saves_no_result(self) -> None:
        commit_file(self.root, "refund/a.py", "a = 1\n", "init")
        rule = self.record("Refund rule.", "r")
        self.s.save_check(rule, [sys.executable, "-c", "pass"])
        checks = self.s.stored_checks()

        def select() -> list[dict]:
            commit_file(self.root, "refund/a.py", "a = 2\n", "other")
            return checks

        args = argparse.Namespace(stale=True, memory=[], dry_run=False)
        command = StoreCommand(args, argparse.ArgumentParser(), self.s, {}, None)
        with (
            patch.object(self.s, "stale_checks", select),
            patch("sys.stdout", new_callable=io.StringIO) as out,
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            run_recheck(command)
        self.assertFalse(json.loads(out.getvalue())[0]["saved"])

    def test_a_selector_failure_leaves_no_process(self) -> None:
        with (
            patch("selectors.DefaultSelector", side_effect=OSError("full")),
            patch("subprocess.Popen") as started,
            self.assertRaises(OSError),
        ):
            run_saved_check(["true"], self.root, lambda _: None)
        started.assert_not_called()

    def test_failed_recheck_preserves_revision_and_exits_nonzero(self) -> None:
        old_rev = commit_file(self.root, "app.py", "x = 1\n", "init")
        mid = self.record("Failing rule.", "r")
        self.s.save_check(mid, [sys.executable, "-c", "import sys; sys.exit(1)"])
        res = self.cli("recheck", str(mid))
        self.assertEqual(res.returncode, 1)
        rows = json.loads(res.stdout)
        self.assertFalse(rows[0]["passed"])
        self.assertFalse(rows[0]["outdated"])
        self.assertEqual(self.s.stored_checks([mid])[0]["revision"], old_rev)
        record = next(r for r in self.s.records() if r["id"] == mid)
        self.assertEqual(
            (record["check_exit_code"], record["check_outdated"]), (1, False)
        )
        self.assertEqual(
            self.s.evidence_warnings([mid]),
            {str(mid): "Check failed with exit code 1."},
        )
        # A failure that an older version saved has no exit code.
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO memory_activity(memory,action) VALUES(?,'check failed')",
                (mid,),
            )
        record = next(r for r in self.s.records() if r["id"] == mid)
        self.assertEqual(
            (record["check_exit_code"], record["check_outdated"]), (None, False)
        )
        self.assertEqual(self.s.evidence_warnings([mid]), {str(mid): "Check failed."})

    def test_a_failed_recheck_keeps_the_end_of_its_output(self) -> None:
        commit_file(self.root, "app.py", "x = 1\n", "init")
        mid = self.record("Noisy failing rule.", "r")
        # Stdout lines and a stderr traceback keep their order.
        script = (
            "for n in range(30): print(f'line {n}')\n"
            "raise SystemExit('token=abc123 failed in tests/test_total.py')"
        )
        self.s.save_check(mid, [sys.executable, "-c", script])
        res = self.cli("recheck", str(mid))
        self.assertEqual(res.returncode, 1)
        # The user still sees the whole output.
        self.assertIn("line 0\n", res.stderr)
        record = next(r for r in self.s.records() if r["id"] == mid)
        self.assertEqual(record["check_exit_code"], 1)
        expected = [f"line {n}" for n in range(11, 30)]
        expected.append("[redacted] failed in tests/test_total.py")
        self.assertEqual(record["check_output"], "\n".join(expected))
        # A later failure keeps only its own output.
        self.assertEqual(self.cli("recheck", str(mid)).returncode, 1)
        self.assertEqual(
            [
                row[0]
                for row in self.s.db.execute(
                    "SELECT output FROM check_failures ORDER BY seq"
                )
            ],
            ["", "\n".join(expected)],
        )

    def test_the_output_tail_shows_the_lines_as_a_terminal_does(self) -> None:
        self.assertEqual(
            output_tail("\x1b[31mred\x1b[0m\r\n10%\r50%\r100%\nlast"),
            "red\n100%\nlast",
        )
        # A huge line keeps its start, so the failing test stays in the tail.
        huge = "FAILED t.py::test_box - " + "x" * 50_000
        self.assertEqual(
            output_tail(huge + "\nmake: *** [test] Error 1"),
            f"{huge[:200]}… [{len(huge) - 200} characters cut]\nmake: *** [test] Error 1",
        )
        self.assertLessEqual(
            len(output_tail(("y" * 300 + "\n") * 30)), OUTPUT_TAIL_CHARS
        )
        # The tail starts at a whole line, so a cut never keeps a secret without its name.
        lines = [f"line {n} " + "z" * 170 for n in range(20)]
        tail = output_tail("\n".join(lines)).split("\n")
        self.assertEqual(tail, lines[-len(tail) :])
        self.assertEqual(output_tail("ret123\nnext", partial_start=True), "next")
        commit_file(self.root, "app.py", "x = 1\n", "init")
        chunks: list[bytes] = []
        code, tail = run_saved_check(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'bad \\xff'); sys.exit(3)",
            ],
            self.root,
            chunks.append,
        )
        self.assertEqual((code, tail, b"".join(chunks)), (3, "bad \ufffd", b"bad \xff"))

    def test_a_background_process_does_not_hold_the_check(self) -> None:
        # The child keeps the inherited output pipe open long after the check exits.
        script = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "print('started'); sys.exit(1)"
        )
        started = time.monotonic()
        code, tail = run_saved_check(
            [sys.executable, "-c", script], self.root, lambda _: None
        )
        self.assertEqual((code, tail), (1, "started"))
        self.assertLess(time.monotonic() - started, 10)

    def test_an_older_verdict_table_accepts_the_unrelated_verdict(self) -> None:
        commit_file(self.root, "app.py", "x = 1\n", "init")
        mid = self.record("Box rule.", "r")
        self.s.save_check(mid, ["make", "test"])
        version = self.s.inspect(mid)["record_version"]
        self.s.record_recheck(mid, ["make", "test"], version, exit_code=2)
        with self.s.db:
            self.s.db.execute("DROP TABLE check_verdicts")
            self.s.db.execute(
                """CREATE TABLE check_verdicts(
                seq INTEGER PRIMARY KEY REFERENCES check_failures(seq) ON DELETE CASCADE,
                verdict TEXT NOT NULL
                CHECK(verdict IN ('broken','environment','disproved','failed')),
                reason TEXT NOT NULL, command TEXT, checked REAL NOT NULL)"""
            )
            self.s.db.execute(
                "INSERT INTO check_verdicts SELECT seq,'environment','Old.',NULL,1 "
                "FROM check_failures"
            )
        self.s.close()
        self.s = Store(self.root)
        (row,) = self.s.db.execute("SELECT verdict,reason FROM check_verdicts")
        self.assertEqual(tuple(row), ("environment", "Old."))
        seq = self.s.latest_check_failure(mid)["seq"]
        unrelated = CheckVerdict(
            verdict="unrelated", reason="New.", command=None, checked=2
        )
        self.s.save_check_verdict(mid, seq, unrelated)

    def test_a_signal_names_the_failure(self) -> None:
        self.assertEqual(
            describe_check_failure(["make", "test"], -15),
            "Check stopped by signal 15",
        )

    def test_a_missing_pytest_test_makes_the_check_out_of_date(self) -> None:
        commit_file(self.root, "app.py", "x = 1\n", "init")
        script = self.root / "tools/pytest"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\nexit 4\n")
        script.chmod(0o755)
        mid = self.record("Moved test rule.", "r")
        self.s.save_check(mid, ["./tools/pytest", "t.py::test[gone]"])
        res = self.cli("recheck", str(mid))
        self.assertEqual(res.returncode, 1)
        row = json.loads(res.stdout)[0]
        self.assertEqual(
            (row["passed"], row["outdated"], row["exit_code"]), (False, True, 4)
        )
        record = next(r for r in self.s.records() if r["id"] == mid)
        self.assertTrue(record["check_failed"])
        self.assertEqual(
            (record["check_exit_code"], record["check_outdated"]), (4, True)
        )
        # A pass of the same check ends both states.
        script.write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(self.cli("recheck", str(mid)).returncode, 0)
        record = next(r for r in self.s.records() if r["id"] == mid)
        self.assertFalse(record["check_failed"])
        self.assertEqual(
            (record["check_exit_code"], record["check_outdated"]), (None, False)
        )

    def test_only_pytest_usage_errors_make_a_check_out_of_date(self) -> None:
        for command in (
            ["poetry", "run", "pytest", "-q", "t.py::test[create]"],
            ["python", "-m", "pytest", "t.py"],
            [".venv/bin/pytest"],
            ["py.test"],
        ):
            self.assertTrue(is_check_out_of_date(command, 4), command)
        self.assertFalse(is_check_out_of_date(["poetry", "run", "pytest"], 1))
        self.assertFalse(is_check_out_of_date(["poetry", "run", "pytest"], 0))
        self.assertFalse(is_check_out_of_date(["make", "test"], 4))
        self.assertFalse(
            is_check_out_of_date(["python", "-m", "unittest", "pytest"], 4)
        )

    def test_background_scopes_stripped_automatically_and_by_fix_flag(self) -> None:
        catalog_path = self.root / ".memory/domains.json"
        catalog = {
            "version": 1,
            "domains": [
                {"id": "ext", "name": "Extension", "background": True},
                {"id": "r", "name": "Refunds", "aliases": ["refund"]},
                {"id": "s", "name": "Shipping"},
            ],
        }
        catalog_path.write_text(json.dumps(catalog))
        self.s = Store(self.root)

        # submit() strips background domain when foreground domain is present.
        m1 = self.s.submit("old", "Refund uses ext.", "Seen.", ["ext", "r"])["id"]
        self.assertEqual(json.loads(self.s.inspect(m1)["scopes"]), ["r"])

        # submit() keeps background domain when it is the only domain.
        m2 = self.s.submit("old", "Extension manifest.", "Seen.", ["ext"])["id"]
        self.assertEqual(json.loads(self.s.inspect(m2)["scopes"]), ["ext"])

        # scope() strips background domain when foreground domain is present.
        self.s.edit(m1, "scope", "Narrow.", scopes=["ext", "r", "s"])
        self.assertEqual(json.loads(self.s.inspect(m1)["scopes"]), ["r", "s"])

        # Simulate legacy record with background + foreground scope and fix via catalog-check --fix-scopes.
        with self.s.db:
            self.s.db.execute(
                "UPDATE memories SET scopes=? WHERE id=?",
                (json.dumps(["ext", "r"]), m1),
            )
        fixed = json.loads(self.cli("catalog-check", "--fix-scopes").stdout)
        self.assertEqual(
            fixed["fixed_scopes"],
            [{"memory": m1, "scopes": ["ext", "r"], "suggested_scopes": ["r"]}],
        )
        self.assertEqual(fixed["background_scoped_records"], [])

        # domain-health --apply strips newly marked background domain from existing records.
        with self.s.db:
            self.s.db.execute(
                "UPDATE memories SET scopes=? WHERE id=?", (json.dumps(["r", "s"]), m1)
            )
        preview = json.loads(self.cli("domain-health", "--background", "s").stdout)
        applied = json.loads(
            self.cli(
                "domain-health",
                "--background",
                "s",
                "--apply",
                preview["preview_token"],
            ).stdout
        )
        self.assertEqual(
            applied["narrowed_records"],
            [{"memory": m1, "scopes": ["r", "s"], "suggested_scopes": ["r"]}],
        )
        self.assertEqual(json.loads(self.s.inspect(m1)["scopes"]), ["r"])

    def test_non_portable_check_paths_rejected_and_nvm_warns(self) -> None:
        mid = self.record("Portable rule.", "r")
        version = self.s.inspect(mid)["record_version"]
        bad_commands = [
            ["make", "-C", str(self.root), "test"],
            ["make", f"-C{self.root}", "test"],
            ["make", f"--directory={self.root}", "test"],
            ["npm", "--prefix=/tmp/other", "test"],
            ["pytest", "--rootdir=/tmp/other"],
            ["pytest", str(self.root / "tests/test_a.py")],
            ["make", "-C", "/Users/dev/.codex/worktrees/abc/repo", "test"],
            ["pytest", "/Users/dev/.claude/worktrees/xyz/repo/tests/test_a.py"],
        ]
        for cmd in bad_commands:
            with self.assertRaises(ValueError):
                self.s.submit("old", "Rule.", "Seen.", ["r"], check=cmd)
            with self.assertRaises(ValueError):
                self.s.save_check(mid, cmd)
            with self.assertRaises(ValueError):
                self.s.save_active_check(mid, cmd, expected_version=version)
            with self.assertRaises(ValueError):
                run_check(self.s, mid, cmd, None, expected_version=version)
            res = self.cli("check", str(mid), "--", *cmd)
            self.assertNotEqual(res.returncode, 0)

        # Allowed: sys.executable, relative path, /Applications/...
        self.s.save_check(mid, [sys.executable, "-c", "pass", "tests/test_a.py"])
        self.s.save_check(
            mid,
            [
                "make",
                "CHROME=/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ],
        )

        # Version-manager executable warns on stderr during `mem-construct check`.
        fake_bin = self.base / ".nvm/versions/node/v26.0.0/bin"
        fake_bin.mkdir(parents=True)
        fake_node = fake_bin / "node"
        fake_node.write_text("#!/bin/sh\nexit 0\n")
        fake_node.chmod(0o755)
        res = self.cli("check", str(mid), "--", str(fake_node))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("host version manager", res.stderr)

    def test_stale_checks_follow_the_covered_code(self) -> None:
        commit_file(self.root, "refund/core.py", "def f():\n    return 1\n", "init")
        commit_file(self.root, "shipping/ship.py", "def g():\n    return 2\n", "ship")
        commit_file(self.root, "tests/test_refund.py", "pass\n", "test")

        m_line = self.s.submit(
            "old",
            "Refund returns 1.",
            "Seen.",
            ["r"],
            source_lines=[{"path": "refund/core.py", "line": "return 1"}],
        )["id"]
        self.s.edit(m_line, "verify", "Ok.")
        self.s.save_check(m_line, [sys.executable, "-c", "pass"])

        m_domain = self.record("Shipping domain rule.", "s")
        self.s.save_check(m_domain, [sys.executable, "-c", "pass"])

        m_cmd = self.record("Command path rule.", "b")
        self.s.save_check(m_cmd, [sys.executable, "tests/test_refund.py"])

        m_unscoped = self.record("Unknown domain rule.", "unknown")
        self.s.save_check(m_unscoped, [sys.executable, "-c", "pass"])

        # 21 unrelated commits: only unscoped fallback should be flagged.
        for i in range(OLD_CHECK_COMMITS + 1):
            commit_file(self.root, "docs/notes.txt", f"note {i}\n", f"docs {i}")
        self.assertEqual(len(self.s.stale_checks()), 1)

        # Touching shipping/ship.py flags m_domain too (now 2: m_unscoped + m_domain).
        commit_file(
            self.root, "shipping/ship.py", "def g():\n    return 3\n", "touch ship"
        )
        self.assertEqual(len(self.s.stale_checks()), 2)

        # Touching tests/test_refund.py flags m_cmd (now 3).
        commit_file(self.root, "tests/test_refund.py", "assert True\n", "touch test")
        self.assertEqual(len(self.s.stale_checks()), 3)

        # Touching refund/core.py flags m_line (now 4).
        commit_file(
            self.root, "refund/core.py", "def f():\n    return 2\n", "touch refund"
        )
        self.assertEqual(len(self.s.stale_checks()), 4)

    def test_domain_health_apply_succeeds_with_local_accepted_aliases(self) -> None:
        self.s.propose_aliases("old", "r", ["credit note"])
        proposal_id = self.s.alias_proposals()[0]["id"]
        self.s.decide_alias(proposal_id, True)

        preview = json.loads(self.cli("domain-health", "--background", "s").stdout)
        applied = json.loads(
            self.cli(
                "domain-health",
                "--background",
                "s",
                "--apply",
                preview["preview_token"],
            ).stdout
        )
        self.assertEqual(applied["applied"], {"s": "background"})
        # Local accepted alias stays active in Store after domain-health --apply.
        reopened = Store(self.root, vectors=False)
        self.addCleanup(reopened.close)
        self.assertIn("credit note", reopened.nodes["r"]["aliases"])

    def test_ci_fast_path_warning_in_doctor_and_install(self) -> None:
        workflows = self.root / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "deploy.yml").write_text("on:\n  push:\n    branches: [main]\n")
        doc = json.loads(self.cli("doctor").stdout)
        self.assertEqual(doc["warnings"], [])

        (workflows / "ci.yml").write_text(
            "on:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        )
        doc_warn = json.loads(self.cli("doctor").stdout)
        self.assertEqual(len(doc_warn["warnings"]), 1)
        self.assertIn(".memory/ fast path", doc_warn["warnings"][0])

        installed = json.loads(self.cli("install").stdout)
        self.assertEqual(len(installed["warnings"]), 1)
        self.assertIn(".memory/ fast path", installed["warnings"][0])

        (workflows / "ci.yml").write_text(
            "on:\n  pull_request:\njobs:\n  changes:\n    steps:\n      - run: echo .memory/\n"
        )
        doc_ok = json.loads(self.cli("doctor").stdout)
        self.assertEqual(doc_ok["warnings"], [])

    def test_sync_supports_master_default_branch_and_remind_notices(self) -> None:
        remote = self.base / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(remote, "symbolic-ref", "HEAD", "refs/heads/master")

        author = self.base / "author"
        git(self.base, "clone", "-q", str(remote), str(author))
        (author / ".memory").mkdir()
        (author / ".memory/domains.json").write_text(
            (self.root / ".memory/domains.json").read_text()
        )
        commit_file(
            author,
            ".memory/domains.json",
            (author / ".memory/domains.json").read_text(),
            "init",
        )
        git(author, "branch", "-M", "master")
        git(author, "push", "-q", "-u", "origin", "master")

        author_store = Store(author)
        self.addCleanup(author_store.close)
        author_store.start("t1", "refund")
        mid = author_store.submit("t1", "Refunds round down.", "Seen.", ["r"])["id"]
        author_store.edit(mid, "verify", "Confirmed.")
        pushed = json.loads(self.cli("sync", "push", "--direct", cwd=author).stdout)
        self.assertIn("origin/master.", pushed["message"])

        teammate = self.base / "teammate"
        git(self.base, "clone", "-q", str(remote), str(teammate))
        mate_store = Store(teammate)
        self.addCleanup(mate_store.close)
        self.assertIn(
            "1 team memory changes to review (mem-construct sync pull)",
            reminder(mate_store),
        )
        dry = json.loads(self.cli("sync", "pull", "--dry-run", cwd=teammate).stdout)
        self.assertEqual(dry["items"][0]["status"], "new")
        pulled = json.loads(self.cli("sync", "pull", cwd=teammate).stdout)
        self.assertEqual(len(pulled["imported"]), 1)
        self.assertNotIn("team memory changes", reminder(mate_store))

    def test_recheck_dry_run_lists_deduplicated_commands_without_running(self) -> None:
        flag = self.base / "ran.txt"
        cmd = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(flag)!r}).write_text('ran')",
        ]
        m1 = self.record("First rule.", "r")
        m2 = self.record("Second rule.", "r")
        self.s.save_check(m1, cmd)
        self.s.save_check(m2, cmd)
        old_rev = self.s.head()
        for i in range(OLD_CHECK_COMMITS + 1):
            commit_file(
                self.root, "refund/core.py", f"def f():\n    return {i}\n", f"c{i}"
            )

        dry = json.loads(self.cli("recheck", "--stale", "--dry-run").stdout)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([c["id"] for c in dry["checks"]], [m1, m2])
        self.assertEqual(len(dry["commands"]), 1)
        self.assertEqual(dry["commands"][0]["memory_ids"], [m1, m2])
        self.assertFalse(flag.exists())
        self.assertEqual(self.s.stored_checks([m1])[0]["revision"], old_rev)

    def test_aliases_promote_pr_pushes_isolated_branch_on_master_remote(self) -> None:
        remote = self.base / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(remote, "symbolic-ref", "HEAD", "refs/heads/master")

        work = self.base / "work"
        git(self.base, "clone", "-q", str(remote), str(work))
        catalog_text = (self.root / ".memory/domains.json").read_text()
        commit_file(work, ".memory/domains.json", catalog_text, "init")
        git(work, "branch", "-M", "master")
        git(work, "push", "-q", "-u", "origin", "master")

        store = Store(work)
        self.addCleanup(store.close)
        store.start("t1", "refund")
        store.propose_aliases("t1", "r", ["credit note", "partial refund"])
        ids = [row["id"] for row in store.alias_proposals()]
        for proposal_id in ids:
            store.decide_alias(proposal_id, True)

        gh = self.base / "gh"
        gh.write_text('#!/bin/sh\necho "https://github.com/org/repo/pull/42"\n')
        gh.chmod(0o700)
        env = {**os.environ, "PATH": str(self.base) + os.pathsep + os.environ["PATH"]}

        promoted = json.loads(
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mem_construct.cli",
                    "aliases",
                    "promote",
                    str(ids[0]),
                    "--pr",
                    "--branch",
                    "memc/aliases-credit",
                ],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        self.assertEqual(len(promoted["promoted"]), 1)
        self.assertIn("pull/42", promoted["message"])
        # Working tree catalog stays untouched; remote branch holds the promoted alias.
        self.assertEqual((work / ".memory/domains.json").read_text(), catalog_text)
        self.assertEqual(git(work, "status", "--porcelain"), "")
        remote_cat = json.loads(
            git(remote, "show", "memc/aliases-credit:.memory/domains.json")
        )
        refund_aliases = next(
            d["aliases"] for d in remote_cat["domains"] if d["id"] == "r"
        )
        self.assertIn("credit note", refund_aliases)
        self.assertNotIn("partial refund", refund_aliases)

        # The user withdraws an alias while the catalog formatter runs.
        formatter = self.base / "formatter"
        formatter.write_text(
            f"#!/bin/sh\n{sys.executable} -m mem_construct.cli "
            f"aliases withdraw {ids[1]} >/dev/null\ncat\n"
        )
        formatter.chmod(0o700)
        refused = subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "aliases",
                "promote",
                str(ids[1]),
                "--pr",
                "--branch",
                "memc/aliases-late",
            ],
            cwd=work,
            env={**env, "MEMORY_CATALOG_FORMATTER": str(formatter)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("accepted alias", refused.stderr)
        self.assertNotIn("aliases-late", git(remote, "branch", "--list"))

        # Promote same ID again when remote already has it -> no-op without pushing.
        git(
            remote,
            "update-ref",
            "refs/heads/master",
            git(remote, "rev-parse", "memc/aliases-credit"),
        )
        noop = json.loads(
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mem_construct.cli",
                    "aliases",
                    "promote",
                    str(ids[0]),
                    "--pr",
                ],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        self.assertEqual(noop["promoted"], [])
        self.assertEqual(noop["already_in_catalog"], [ids[0]])
        self.assertIn("origin/master already contains these aliases", noop["message"])


if __name__ == "__main__":
    unittest.main()
