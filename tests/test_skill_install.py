import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from importlib import resources
from pathlib import Path


def packaged(name: str) -> str:
    return (
        resources.files("project_memory") / "skills" / name / "SKILL.md"
    ).read_text()


NOTES, COMMITS = packaged("project-notes"), packaged("project-commits")


class SkillInstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.repo = self.base / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        # Fake user folders, so the test never writes to the real ones.
        self.env = {
            **os.environ,
            "HOME": str(self.base / "home"),
            "CODEX_HOME": str(self.base / "home/.codex"),
            "CLAUDE_CONFIG_DIR": str(self.base / "home/.claude"),
        }

    def cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "project_memory.cli",
                "--project",
                str(self.repo),
                "skill",
                *args,
            ],
            capture_output=True,
            text=True,
            env=self.env,
            check=check,
        )

    def test_project_install_writes_both_skills_for_both_agents(self):
        result = json.loads(self.cli("install").stdout)
        self.assertEqual(
            sorted(result),
            [
                "claude:project-commits",
                "claude:project-notes",
                "codex:project-commits",
                "codex:project-notes",
            ],
        )
        for folder in (".agents", ".claude"):
            skills = self.repo / folder / "skills"
            self.assertEqual((skills / "project-notes/SKILL.md").read_text(), NOTES)
            self.assertEqual((skills / "project-commits/SKILL.md").read_text(), COMMITS)
        again = json.loads(self.cli("install").stdout)
        self.assertEqual({v["status"] for v in again.values()}, {"already installed"})

    def test_a_changed_skill_needs_force_and_a_refusal_changes_nothing(self):
        notes = self.repo / ".claude/skills/project-notes/SKILL.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("My own notes skill.\n")
        refused = self.cli("install", "--agent", "claude", check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("differs from the packaged skill", refused.stderr)
        self.assertEqual(notes.read_text(), "My own notes skill.\n")
        # The check runs before the first write, so the commit skill is not installed.
        self.assertFalse((self.repo / ".claude/skills/project-commits").exists())
        removal = self.cli("uninstall", "--agent", "claude", check=False)
        self.assertEqual(removal.returncode, 1)
        self.assertTrue(notes.exists())
        self.cli("install", "--agent", "claude", "--force")
        self.assertEqual(notes.read_text(), NOTES)

    def test_an_unchanged_skill_of_an_earlier_version_is_replaced(self):
        # 0.1.0 installed the notes skill with the old command name.
        earlier = NOTES.replace("pebbletrail notes", "project-memory notes")
        self.assertNotEqual(earlier, NOTES)
        notes = self.repo / ".claude/skills/project-notes/SKILL.md"
        notes.parent.mkdir(parents=True)
        notes.write_text(earlier)
        result = json.loads(self.cli("install", "--agent", "claude").stdout)
        self.assertEqual(result["claude:project-notes"]["status"], "installed")
        self.assertEqual(notes.read_text(), NOTES)
        # A change to the earlier text is the user's, so it needs --force.
        notes.write_text(earlier + "My own line.\n")
        refused = self.cli("install", "--agent", "claude", check=False)
        self.assertEqual(refused.returncode, 1)

    def test_global_install_of_one_skill_and_uninstall_clean_up(self):
        self.cli(
            "install", "--global", "--agent", "codex", "--skill", "project-commits"
        )
        skills = self.base / "home/.codex/skills"
        self.assertEqual(sorted(p.name for p in skills.iterdir()), ["project-commits"])
        self.assertFalse((self.base / "home/.claude").exists())
        result = json.loads(
            self.cli(
                "uninstall", "--global", "--agent", "codex", "--skill", "all"
            ).stdout
        )
        self.assertEqual(result["codex:project-commits"]["status"], "removed")
        self.assertEqual(result["codex:project-notes"]["status"], "not installed")
        self.assertEqual(list(skills.iterdir()), [])

    def test_invalid_input_is_an_error(self):
        outside = subprocess.run(
            [
                sys.executable,
                "-m",
                "project_memory.cli",
                "--project",
                str(self.base),
                "skill",
                "install",
            ],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(outside.returncode, 1)
        self.assertIn("pebbletrail skill:", outside.stderr)
        self.assertEqual(
            self.cli("install", "--global", "--project", check=False).returncode, 2
        )
        self.assertEqual(
            self.cli("install", "--skill", "other", check=False).returncode, 2
        )

    def test_the_commit_example_follows_the_conventional_rules(self):
        # The rules of @commitlint/config-conventional, with the shorter header of the skill.
        example = re.search(r"for example `([^`]+)`", COMMITS)[1]
        header = re.fullmatch(
            r"(?P<type>[a-z]+)(\((?P<scope>[a-z0-9-]+)\))?!?: (?P<subject>.+)", example
        )
        self.assertIsNotNone(header)
        self.assertIn(
            header["type"], re.findall(r"`([a-z]+)`", COMMITS.split("\n- Scope")[0])
        )
        self.assertTrue(header["subject"][0].islower())
        self.assertFalse(header["subject"].endswith("."))
        self.assertLessEqual(len(example), 72)
        self.assertIn("Follow the commit rules of the repository first", COMMITS)


if __name__ == "__main__":
    unittest.main()
