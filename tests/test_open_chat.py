"""Open the chat of a memory in its app or in Terminal. No test opens a real app."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_construct.agents.infrastructure import open_chat as chats


class OpenChatTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.ran: list[list[str]] = []
        self.failing: set[str] = set()
        self.enterContext(patch.object(chats.subprocess, "run", self.run_command))

    def run_command(
        self, command: list[str], **_: object
    ) -> subprocess.CompletedProcess:
        self.ran.append(command)
        return subprocess.CompletedProcess(command, int(command[0] in self.failing))

    def transcript(self, *lines: object) -> str:
        path = self.home / "chat.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return str(path)

    def desktop_record(self, name: str, content: str) -> None:
        folder = self.home / "Library/Application Support/Claude"
        path = folder / "claude-code-sessions/a/b" / f"local_{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def test_codex_opens_its_app(self) -> None:
        opened = chats.open_chat("codex", "01a2-b", None)
        self.assertEqual(opened, {"where": "app", "command": "codex resume 01a2-b"})
        self.assertEqual(self.ran, [["open", "codex://threads/01a2-b"]])

    def test_claude_opens_its_app_only_for_a_chat_that_the_app_ran(self) -> None:
        self.desktop_record("broken", "{")
        self.desktop_record("odd", "[]")
        record = {"cliSessionId": "2f39", "sessionId": "local_9-x"}
        self.desktop_record("9-x", json.dumps(record))
        self.assertEqual(chats.open_chat("claude", "2f39", None)["where"], "app")
        self.assertEqual(
            self.ran, [["open", "claude://code/continue?session=local_9-x"]]
        )

        self.ran.clear()
        self.assertEqual(chats.open_chat("claude", "other", None)["where"], "terminal")
        self.assertEqual([command[0] for command in self.ran], ["osascript"])

        # An app record cannot put other text into the link.
        record["sessionId"] = "local_9&x=1"
        self.desktop_record("9-x", json.dumps(record))
        self.assertIsNone(chats.claude_desktop_id("2f39"))

    def test_terminal_resumes_the_chat_in_its_folder(self) -> None:
        folder = self.home / 'a "b\\c'
        folder.mkdir()
        self.failing = {"open"}
        for line in ({"cwd": str(folder)}, {"payload": {"cwd": str(folder)}}):
            path = self.transcript({"type": "title"}, "text", line)
            opened = chats.open_chat("codex", "01a2", path)
            self.assertEqual(opened["where"], "terminal")
            self.assertEqual(opened["command"], f"cd '{folder}' && codex resume 01a2")
        script = self.ran[-1][2]
        self.assertIn('a \\"b\\\\c', script)

        self.failing = {"open", "osascript"}
        self.assertIsNone(chats.open_chat("codex", "01a2", path)["where"])

    def test_an_unusable_folder_is_left_out(self) -> None:
        gone = str(self.home / "gone")
        for path in (
            None,
            str(self.home / "missing.jsonl"),
            self.transcript({"cwd": gone}),
        ):
            command = chats.open_chat("codex", "01a2", path)["command"]
            self.assertEqual(command, "codex resume 01a2")
        strange = self.home / "a\nb"
        strange.mkdir()
        self.assertIsNone(chats.chat_folder(self.transcript({"cwd": str(strange)})))

    def test_an_unsafe_session_runs_nothing(self) -> None:
        for agent, session in (
            ("claude", "--help"),
            ("codex", "a; b"),
            ("codex", "a/../b"),
            ("codex", "a\n"),
            ("agy", "1"),
        ):
            with self.assertRaises(ValueError):
                chats.open_chat(agent, session, None)
        self.assertEqual(self.ran, [])


if __name__ == "__main__":
    unittest.main()
