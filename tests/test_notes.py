import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from project_memory import notes


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        },
    )


def commit(root: Path, path: str, message: str) -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(file.read_text() + "x\n" if file.exists() else "x\n")
    git(root, "add", path)
    git(root, "commit", "-q", "-m", message)


class NotesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        commit(self.root, "src/billing.py", "Add the billing rules (#1)")
        # A merge commit keeps the pull request title in its body.
        git(self.root, "checkout", "-q", "-b", "feature")
        commit(self.root, "src/shipping.py", "work in progress")
        git(self.root, "checkout", "-q", "main")
        git(
            self.root,
            "merge",
            "-q",
            "--no-ff",
            "feature",
            "-m",
            "Merge pull request #2 from someone/feature",
            "-m",
            "Round shipping weights up",
        )
        for n in range(3, 8):
            commit(self.root, f"docs/page{n}.md", f"Update page {n}")
        # A later branch that HEAD does not contain must not reach the notes.
        git(self.root, "checkout", "-q", "-b", "future")
        commit(self.root, "src/billing.py", "Future fix that is not in the checkout")
        git(self.root, "checkout", "-q", "main")

    def test_history_reads_titles_and_files_before_head_only(self):
        changes = notes.history(self.root)
        titles = [c.title for c in changes]
        self.assertNotIn("Future fix that is not in the checkout", titles)
        self.assertNotIn("work in progress", titles)
        merge = next(c for c in changes if c.ref == "PR 2")
        self.assertEqual(
            (merge.title, merge.files),
            ("Round shipping weights up", ["src/shipping.py"]),
        )
        squash = next(c for c in changes if c.ref == "PR 1")
        self.assertEqual(squash.title, "Add the billing rules")
        self.assertTrue(changes[0].ref.startswith("commit "))

    def test_named_files_come_first_and_the_latest_fill_the_rest(self):
        changes = notes.history(self.root)
        picked = notes.select(changes, "Fix the rounding in `billing.py`.", limit=3)
        self.assertEqual(
            [c.title for c in picked],
            ["Update page 7", "Update page 6", "Add the billing rules"],
        )
        latest = notes.select(changes, "Improve the docs.", limit=2)
        self.assertEqual([c.title for c in latest], ["Update page 7", "Update page 6"])
        self.assertEqual(notes.named_files("Use version 3.5 of src/a.py"), {"src/a.py"})

    def test_lines_group_by_area_and_render_keeps_whole_lines(self):
        picked = notes.select(notes.history(self.root), "Change shipping.py", limit=2)
        self.assertEqual(
            notes.lines(picked),
            [
                "docs: Update page 7 (commit " + picked[0].ref[7:] + ")",
                "src: Round shipping weights up (PR 2)",
            ],
        )
        text = notes.render(["a" * 10, "b" * 10], cap=14)
        self.assertEqual(text, "- " + "a" * 10)
        self.assertEqual(notes.render(["é"], cap=3), "")

    def test_the_cli_prints_the_notes_and_nothing_outside_a_repository(self):
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "project_memory.cli",
                "--project",
                str(self.root),
                "notes",
                "--task",
                "Fix `billing.py`",
                "--limit",
                "1",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(run.stdout, "- src: Add the billing rules (PR 1)\n")
        with tempfile.TemporaryDirectory() as empty:
            run = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "project_memory.cli",
                    "--project",
                    empty,
                    "notes",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(run.stdout, "")


if __name__ == "__main__":
    unittest.main()
