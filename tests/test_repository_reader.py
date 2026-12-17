"""Check that the judge can read one commit and nothing else."""

import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mem_construct.agents.infrastructure.judge import (
    REPOSITORY_TOOLS,
    RepositoryAccess,
    judge_command,
)
from mem_construct.agents.infrastructure.repository_evidence import (
    FILE_LINES_MAX,
    SEARCH_MATCHES_MAX,
    read_commit_file,
    search_commit,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


class RepositoryReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        (base / "outside.txt").write_text("OUTSIDE\n")
        self.root = base / "repo"
        (self.root / "app").mkdir(parents=True)
        (self.root / "app/limits.py").write_text("LIMIT = 7\n\nprint(LIMIT)\n")
        (self.root / "app/long.py").write_text("repeated\n" * 500)
        (self.root / "app/data.bin").write_bytes(b"LIMIT\0")
        (self.root / "app/server.pem").write_text("LIMIT_KEY dummy\n")
        (self.root / "app/separators.py").write_text("one\x0ctwo\u2028three\nmarker\n")
        (self.root / "app/wide.py").write_text("wide" + "x" * 400 + "\n")
        (self.root / ".env").write_text("LIMIT_KEY=dummy\n")
        (self.root / ".private.py").write_text("LIMIT_KEY = 1\n")
        (self.root / "link.py").symlink_to("../outside.txt")
        (self.root / "folder.py").mkdir()
        (self.root / "folder.py/file.py").write_text("")
        (self.root / "py").write_text("LIMIT_KEY dummy\n")
        (self.root / "app/upper.PY").write_text("LIMIT_KEY dummy\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "Add files.")
        self.commit = self.git("rev-parse", "HEAD")
        (self.root / "app/limits.py").write_text("LIMIT = 8\n")
        (self.root / "app/new.py").write_text("LIMIT = 9\n")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        return subprocess.check_output(
            ["git", "-C", str(self.root), *identity, *args], text=True
        ).strip()

    def test_search_returns_only_committed_public_lines(self) -> None:
        found = search_commit(self.root, self.commit, "limit")
        self.assertEqual(
            found.splitlines(),
            ["app/limits.py:1: LIMIT = 7", "app/limits.py:3: print(LIMIT)"],
        )
        self.assertIn("No readable", search_commit(self.root, self.commit, "OUTSIDE"))
        self.assertIn("No readable", search_commit(self.root, self.commit, "--help"))
        # User settings can add colors and columns to the output of Git.
        for setting in ("color.ui", "color.grep"):
            self.git("config", setting, "always")
        self.git("config", "grep.column", "true")
        self.assertEqual(search_commit(self.root, self.commit, "limit"), found)
        self.assertIn("No readable", search_commit(self.root, self.commit, "LIMIT_KEY"))
        many = search_commit(self.root, self.commit, "repeated").splitlines()
        self.assertEqual(len(many), SEARCH_MATCHES_MAX + 1)
        for text in ("", "a\nb", "x" * 201):
            with self.subTest(text=text[:5]), self.assertRaises(ValueError):
                search_commit(self.root, self.commit, text)

    def test_read_returns_numbered_lines_of_the_commit(self) -> None:
        text = read_commit_file(self.root, self.commit, "app/limits.py", 1)
        self.assertEqual(
            text.splitlines()[:2], ["app/limits.py, lines 1 to 3 of 3", "1: LIMIT = 7"]
        )
        page = read_commit_file(self.root, self.commit, "app/long.py", 401).splitlines()
        self.assertEqual((len(page), page[-1]), (101, "500: repeated"))
        first = read_commit_file(self.root, self.commit, "app/long.py", 1)
        self.assertEqual(len(first.splitlines()), FILE_LINES_MAX + 1)

    def test_cut_results_say_so_and_line_numbers_agree(self) -> None:
        evidence = "mem_construct.agents.infrastructure.repository_evidence"
        with patch(evidence + ".MATCH_LIST_BYTES", 200):
            found = search_commit(self.root, self.commit, "repeated")
        self.assertIn("The search was cut off", found)
        with patch(evidence + ".FILE_BYTES", 100):
            text = read_commit_file(self.root, self.commit, "app/long.py", 1)
        self.assertIn("The file is longer", text.splitlines()[0])
        self.assertIn(" [cut]", search_commit(self.root, self.commit, "wide"))
        found = search_commit(self.root, self.commit, "marker")
        self.assertEqual(found, "app/separators.py:2: marker")
        text = read_commit_file(self.root, self.commit, "app/separators.py", 2)
        self.assertTrue(text.endswith("\n2: marker"))

    def test_read_refuses_everything_else(self) -> None:
        for path in (
            ".env",
            ".private.py",
            "app/server.pem",
            "../outside.txt",
            str(self.root.parent / "outside.txt"),
            "link.py",
            "folder.py",
            "py",
            "app/upper.PY",
            "app",
            "app/",
            "app/new.py",
            "app/data.bin",
            "app/*.py",
            ":(glob)app/limits.py",
            "",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                read_commit_file(self.root, self.commit, path, 1)

    def test_a_replacement_reference_does_not_change_the_commit(self) -> None:
        blob = self.git("rev-parse", "HEAD:app/limits.py")
        other = self.git("hash-object", "-w", "app/limits.py")
        self.git("replace", blob, other)
        text = read_commit_file(self.root, self.commit, "app/limits.py", 1)
        self.assertIn("LIMIT = 7", text)

    def test_the_server_offers_only_the_two_readers(self) -> None:
        # The branch moves after the start, and the reader keeps its commit.
        command, *args = RepositoryAccess(self.root, "HEAD").command()

        async def session() -> tuple[set[str], str]:
            server = StdioServerParameters(command=command, args=args)
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                self.git("commit", "-qam", "Raise the limit.")
                tools = {tool.name for tool in (await client.list_tools()).tools}
                reply = await client.call_tool("search", {"text": "LIMIT = "})
                return tools, reply.content[0].text  # type: ignore[union-attr]

        tools, found = asyncio.run(session())
        self.assertEqual(tools, set(REPOSITORY_TOOLS))
        self.assertEqual(found, "app/limits.py:1: LIMIT = 7")

    def test_the_judge_gets_the_reader_and_no_connected_apps(self) -> None:
        access = RepositoryAccess(self.root, self.commit)
        codex = JudgeAgent("codex", "codex")
        for repository in (None, access):
            command = judge_command(codex, Path("folder"), "{}", repository)
            for feature in ("shell_tool", "unified_exec", "apps", "plugins", "hooks"):
                self.assertIn(f"features.{feature}=false", command)
            self.assertEqual(command[-1], "-")
            self.assertEqual(
                any("mcp_servers.repository" in part for part in command),
                repository is not None,
            )
            # Codex must stop when the reader does not start.
            self.assertEqual(
                "mcp_servers.repository.required=true" in command,
                repository is not None,
            )
        claude = JudgeAgent("claude", "claude")
        command = judge_command(claude, Path("folder"), "{}", access)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", command)
        servers = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]
        self.assertEqual(list(servers), ["repository"])
        self.assertEqual(
            command[command.index("--allowedTools") + 1],
            "mcp__repository__search,mcp__repository__read_file",
        )


if __name__ == "__main__":
    unittest.main()
