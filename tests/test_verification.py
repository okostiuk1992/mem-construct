"""Check the boundaries between generated tests and a project's files."""

import os
import shutil
import subprocess
import tempfile
import venv
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from test_store import ProjectFixture
from mem_construct.agents.infrastructure.verification import (
    TestDraft,
    test_command as runner_command,
)
from mem_construct.ui.infrastructure.verification_git import (
    check_new_files,
    commit_test,
    reported_pass,
    run_test,
)


class VerificationTests(TestCase):
    def test_pytest_uses_the_virtual_environment_even_with_a_legacy_prefix(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            venv.EnvBuilder(with_pip=False).create(folder)
            packages = next(folder.glob("lib/python*/site-packages"))
            (packages / "pytest.py").write_text("def main(): print('project pytest')\n")
            (packages / "editable.pth").write_text("import sys; sys.exit(9)\n")
            command = runner_command("pytest", "tests/test_limit.py")
            command[0] = str(folder / "bin/python3")
            # Before Python 3.14, -S leaves both prefixes at the base installation.
            command[3] = (
                "import sys; sys.prefix=sys.base_prefix; sys.exec_prefix=sys.base_exec_prefix; "
                + command[3]
            )
            result = subprocess.run(command, cwd=folder, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "project pytest", result.stderr)
            self.assertEqual(result.returncode, 0)

    def test_exit_zero_alone_does_not_demonstrate_coverage(self) -> None:
        for runner, path, success, skipped in (
            (
                "pytest",
                "tests/test_limit.py",
                "1 passed in 0.3s",
                "1 passed, 1 skipped",
            ),
            (
                "unittest",
                "tests/test_limit.py",
                "Ran 1 test in 0.1s\n\nOK\n",
                "Ran 1 test in 0.1s\n\nOK (skipped=1)",
            ),
            (
                "node",
                "tests/limit.test.js",
                "ok 1 - checks limit\n# pass 1\n# skipped 0",
                "# pass 1\n# skipped 1",
            ),
        ):
            command = runner_command(runner, path)
            self.assertTrue(reported_pass(command, success))
            self.assertFalse(reported_pass(command, ""))
            self.assertFalse(reported_pass(command, skipped))


class VerificationRepositoryTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.s.close)
        (self.root / "tests").mkdir()
        (self.root / "tests/test_existing.py").write_text("pass\n")
        (self.root / "tests/link").symlink_to(self.base)
        (self.root / "src").mkdir()
        (self.root / "src/limits.py").write_text("LIMIT = 42\n")
        nested = self.root / "tests/nested"
        nested.mkdir()
        (nested / "__init__.py").touch()
        (nested / "test_empty.py").write_text(
            "import unittest\nclass Existing(unittest.TestCase):\n    def test_existing(self): pass\n"
        )
        subprocess.run(["git", "-C", str(self.root), "add", "tests", "src"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-qm",
                "Existing tests",
            ],
            check=True,
        )

    def test_editable_install_cannot_shadow_the_committed_source(self) -> None:
        env = self.base / "venv"
        venv.EnvBuilder(with_pip=False).create(env)
        site = next(env.glob("lib/python*/site-packages"))
        (site / "editable.pth").write_text(str(self.root / "src") + "\n")
        (self.root / "src/limits.py").write_text("LIMIT = 99\n")
        path = "tests/test_limit.py"
        draft = TestDraft(
            "Check the committed value.",
            {
                path: "import unittest\nfrom limits import LIMIT\nclass Limit(unittest.TestCase):\n"
                "    def test_limit(self): self.assertEqual(LIMIT, 42)\n"
            },
            runner_command("unittest", path),
        )
        with patch.dict(
            os.environ, {"PATH": str(env / "bin") + os.pathsep + os.environ["PATH"]}
        ):
            result = run_test(self.root, self.s.head(), draft)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(result.get("inconclusive"), result)

    def test_unittest_output_does_not_hide_a_passing_result(self) -> None:
        path = "tests/test_print.py"
        draft = TestDraft(
            "Print a diagnostic.",
            {
                path: "import unittest\nclass TestOutput(unittest.TestCase):\n"
                "    def test_print(self): print('test diagnostic')\n"
            },
            runner_command("unittest", path),
        )
        result = run_test(self.root, self.s.head(), draft)
        self.assertIn("test diagnostic", result["output"])
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(result.get("inconclusive"), result)

    def test_empty_test_cannot_borrow_a_pass_from_a_nested_package(self) -> None:
        path = "tests/test_empty.py"
        draft = TestDraft(
            "Empty.", {path: "# No tests.\n"}, runner_command("unittest", path)
        )
        result = run_test(self.root, self.s.head(), draft)
        self.assertTrue(result.get("inconclusive"), result)

    @skipUnless(shutil.which("node"), "The test needs Node.js.")
    def test_node_file_without_a_case_is_inconclusive(self) -> None:
        path = "tests/empty.test.js"
        draft = TestDraft(
            "Empty.", {path: "// No tests.\n"}, runner_command("node", path)
        )
        result = run_test(self.root, self.s.head(), draft)
        self.assertTrue(result.get("inconclusive"), result)

    def test_missing_git_identity_has_a_useful_error(self) -> None:
        path = "tests/test_limit.py"
        draft = TestDraft(
            "Example.", {path: "pass\n"}, runner_command("unittest", path)
        )
        with patch.dict(
            os.environ,
            {
                "GIT_AUTHOR_NAME": "",
                "GIT_COMMITTER_NAME": "",
                "GIT_AUTHOR_EMAIL": "hidden@example.org",
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "user.name") as error:
                commit_test(
                    self.root,
                    self.s.head(),
                    draft,
                    "codex/verify-missing-name",
                    "test: example",
                )
        self.assertNotIn("hidden@example.org", str(error.exception))

    def test_refuse_existing_files_symlinks_and_case_aliases(self) -> None:
        for name in (
            "tests/test_existing.py",
            "tests/test_EXISTING.py",
            "tests/link/test_other.py",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                check_new_files(
                    self.root, self.s.head(), TestDraft("Example", {name: "pass\n"}, [])
                )

    @skipUnless(shutil.which("node"), "The test needs Node.js.")
    def test_node_runs_a_single_test_in_the_disposable_checkout(self) -> None:
        path = "tests/limit.test.js"
        test = TestDraft(
            "Check the limit.",
            {
                path: "require('node:test')('limit', () => require('node:assert').equal(42, 42));\n"
            },
            runner_command("node", path),
        )
        result = run_test(self.root, self.s.head(), test)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(result.get("inconclusive"), result)
        self.assertFalse((self.root / path).exists())
