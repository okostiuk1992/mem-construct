import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_construct.agents.interface import codex


class IsolatedHomeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # A fake user home, so the test never reads or writes the real sign-in.
        self.user = Path(folder.name) / "user-codex"
        self.user.mkdir()
        (self.user / "AGENTS.md").write_text("Read the style guide before work.")
        self.auth = self.user / "auth.json"
        self.auth.write_text('{"token": "old"}')
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.user)})
        env.start()
        self.addCleanup(env.stop)

    def test_the_home_holds_only_a_link_to_the_sign_in(self):
        with codex.isolated_home() as home:
            self.assertEqual(sorted(p.name for p in home.iterdir()), ["auth.json"])
            self.assertTrue((home / "auth.json").is_symlink())
            self.assertEqual((home / "auth.json").resolve(), self.auth.resolve())
            self.assertFalse((home / "AGENTS.md").exists())
        self.assertFalse(home.exists())
        self.assertEqual(self.auth.read_text(), '{"token": "old"}')

    def test_a_named_skill_is_the_only_skill_in_the_home(self):
        skill = self.user.parent / "project-notes"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: project-notes\n---\n")
        with codex.isolated_home([skill]) as home:
            self.assertEqual(
                sorted(p.name for p in (home / "skills").iterdir()), ["project-notes"]
            )
            self.assertTrue((home / "skills/project-notes/SKILL.md").is_file())
        self.assertTrue((skill / "SKILL.md").is_file())

    def test_a_refreshed_sign_in_goes_back_to_the_user_home(self):
        with codex.isolated_home() as home:
            # Codex can replace the link with a new file when it refreshes the token.
            (home / "auth.json").unlink()
            (home / "auth.json").write_text('{"token": "new"}')
        self.assertEqual(self.auth.read_text(), '{"token": "new"}')
        self.assertFalse(self.auth.is_symlink())
        self.assertFalse(home.exists())

    def test_a_missing_sign_in_is_an_error(self):
        self.auth.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Sign in to Codex first"):
            with codex.isolated_home():
                pass

    def test_run_passes_the_home_to_codex_only_when_given(self):
        reply = "\n".join(
            json.dumps(e)
            for e in (
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "ok"},
                },
                {"type": "turn.completed", "usage": {"input_tokens": 1}},
            )
        )
        done = subprocess.CompletedProcess([], 0, stdout=reply, stderr="")
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "trace.jsonl"
            with (
                patch.object(codex, "binary", return_value="codex"),
                patch.object(codex.subprocess, "run", return_value=done) as call,
            ):
                codex.run(folder, "task", trace=trace, home=Path("/private/home"))
                codex.run(folder, "task", trace=trace)
        isolated, default = (c.kwargs["env"] for c in call.call_args_list)
        self.assertEqual(isolated["CODEX_HOME"], "/private/home")
        self.assertIsNone(default)


if __name__ == "__main__":
    unittest.main()
