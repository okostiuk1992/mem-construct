"""Exercise project-local skill installation and the read-only MCP tools."""

import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
from contextlib import redirect_stderr
from unittest.mock import patch

from test_repository_install import mcp_calls
from test_store import ProjectFixture

from mem_construct.cli import main
from mem_construct.memory.interface.exchange import format_record


class DistributionTests(ProjectFixture):
    def command(self, *args: str, answers: str = "", error: bool = False) -> str:
        run = subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", *args],
            cwd=self.root,
            input=answers,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run.returncode, 1 if error else 0, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        return run.stderr if error else run.stdout

    @patch.dict(os.environ, {"COLUMNS": "80"})
    def test_help_summarizes_each_command(self) -> None:
        commands = (
            self.command("--help").split("COMMAND\n", 1)[1].split("\noptions:")[0]
        )
        rows = [line for line in commands.splitlines() if line[4:5].strip()]
        self.assertGreater(len(rows), 40)
        for row in rows:
            self.assertGreater(len(row.split()), 1, row)

    def test_a_store_that_cannot_load_extensions_gives_a_message(self) -> None:
        failure = RuntimeError("This Python cannot load SQLite extensions.")
        output = io.StringIO()
        with (
            patch("mem_construct.cli.Store", side_effect=failure),
            patch.object(sys, "argv", ["memc", "--project", str(self.root), "list"]),
            redirect_stderr(output),
            self.assertRaises(SystemExit) as stop,
        ):
            main()
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("cannot open the store: This Python", output.getvalue())

    def test_recheck_reports_a_memory_without_a_check(self) -> None:
        memory = self.record("Round a refund down.", "r")
        error = self.command("recheck", str(memory), error=True)
        self.assertIn("must be active and have a stored check", error)

    def test_an_unknown_id_gives_a_message(self) -> None:
        for command in (
            ("verify", "99", "Read it."),
            ("forget", "99"),
            ("inspect", "99"),
            ("recall", "no-task", "refund"),
        ):
            with self.subTest(command=command):
                self.assertIn("does not exist", self.command(*command, error=True))

    def test_bundle_lifecycle(self) -> None:
        directory = self.root / ".agents/skills"
        initial = json.loads(self.command("skills", "list"))
        self.assertEqual(len(initial), 6)
        self.assertFalse(directory.exists())
        self.command("skills", "install", "architecture")
        checker = directory / "mem-construct-architecture/check_architecture.py"
        self.assertTrue(checker.is_file())
        self.command("skills", "update")
        self.assertEqual(len(list(directory.iterdir())), 1)
        for _ in range(2):
            installed = json.loads(self.command("skills", "install", "--all"))
            self.assertEqual(installed, dict.fromkeys(initial, "installed"))
        self.command("skills", "remove", "architecture")
        self.assertFalse(checker.exists())
        self.assertEqual(len(list(directory.iterdir())), 5)

    def test_update_replaces_an_older_bundle_but_preserves_extra_files(self) -> None:
        self.command("skills", "install", "architecture")
        folder = self.root / ".agents/skills/mem-construct-architecture"
        checker = folder / "check_architecture.py"
        checker.unlink()
        guide = folder / "SKILL.md"
        stamp = {"SKILL.md": hashlib.sha256(guide.read_bytes()).hexdigest()}
        (folder / ".memc-sha256").write_text(json.dumps(stamp))
        failure = self.command("skills", "install", "--all", error=True)
        self.assertIn(
            f"memc --project {shlex.quote(str(self.root.resolve()))} skills update --agent codex",
            failure,
        )
        extra = folder / "local.md"
        extra.write_text("custom")
        self.command("skills", "update", error=True)
        self.assertEqual(extra.read_text(), "custom")
        extra.unlink()
        self.command("skills", "update")
        self.assertTrue(checker.is_file())

    def test_update_reports_interrupted_replacement(self) -> None:
        self.command("skills", "install", "setup")
        path = self.root / ".agents/skills/mem-construct-setup"
        backup = path.parent / ".mem-construct-setup-interrupted" / "old"
        backup.parent.mkdir()
        path.rename(backup)
        self.command("skills", "update", error=True)
        self.assertTrue((backup / "SKILL.md").is_file())
        backup.rename(path)
        self.command("skills", "update")

    def test_edits_and_unmanaged_files_survive(self) -> None:
        folder = self.root / ".agents/skills/mem-construct-setup"
        self.command("skills", "install", "setup")
        path = folder / "SKILL.md"
        path.write_text("custom")
        for args in (("update",), ("install", "setup"), ("remove", "setup")):
            self.command("skills", *args, error=True)
            self.assertEqual(path.read_text(), "custom")
        (folder / ".memc-sha256").unlink()
        self.command("skills", "remove", "setup", error=True)
        self.assertEqual(path.read_text(), "custom")

    def test_symlink_cannot_redirect_install(self) -> None:
        other = self.base / "other"
        other.mkdir()
        (self.root / ".agents").symlink_to(other)
        self.command("skills", "install", "--all", error=True)
        self.assertEqual(list(other.iterdir()), [])

    def test_wizard_installs_only_on_request(self) -> None:
        folder = self.root / ".claude/skills"
        for answer in ("n", "y"):
            self.command("init", "--interactive", answers=f"claude\n\n{answer}\n")
            self.assertEqual(folder.exists(), answer == "y")
        self.assertEqual(len(list(folder.iterdir())), 6)

    def test_wizard_reports_optional_install_failure(self) -> None:
        folder = self.root / ".claude/skills/mem-construct-setup"
        folder.mkdir(parents=True)
        output = self.command("init", "--interactive", answers="claude\n\ny\n")
        self.assertIn("unmanaged", output)
        self.assertIn("Run memc ui", output)
        self.assertEqual(list(folder.iterdir()), [])

    def test_mcp_previews_do_not_mutate_memory(self) -> None:
        mid = self.record("Round a refund down.", "r")
        (record,) = self.s.export_records([mid])
        other = self.record("Shipping starts at 5.", "s")
        (second,) = self.s.export_records([other])
        incoming = "\n".join(map(format_record, (record, record, second)))
        before = self.s.trace_tables()
        exports = self.s.last_team_export()
        catalog = self.s.catalog_path().read_bytes()
        replies = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("memory_health", {}),
                ("analyze_domains", {}),
                ("simulate_domains", {"domain": "s", "prompt": "shipping refund"}),
                ("review_stale", {}),
                ("preview_import", {"jsonl": incoming}),
                ("preview_export", {"memories": [mid]}),
                ("preview_import", {"jsonl": "invalid"}),
                ("simulate_domains", {"domain": "missing", "prompt": "refund"}),
                ("preview_export", {"memories": []}),
            ],
        )
        self.assertEqual([err for err, _ in replies], [False] * 6 + [True] * 3, replies)
        results = [json.loads(body) for _, body in replies[:6]]
        self.assertIn("retrieval", results[0])
        self.assertIn("broad_domains", results[1])
        self.assertIn("s", results[2]["current"])
        self.assertNotIn("s", results[2]["proposed"])
        self.assertEqual(results[3], [])
        self.assertEqual(len(results[4]), 2)
        self.assertEqual(
            {item["lineage"] for item in results[4]},
            {json.loads(format_record(row))["id"] for row in (record, second)},
        )
        self.assertEqual(results[4][0]["memory"], mid)
        self.assertEqual(
            results[4][0]["lineage"], json.loads(format_record(record))["id"]
        )
        self.assertTrue(results[4][0]["revision"])
        self.assertEqual(results[5][0]["memory"], mid)
        self.assertEqual(self.s.trace_tables(), before)
        self.assertEqual(self.s.last_team_export(), exports)
        self.assertEqual(self.s.catalog_path().read_bytes(), catalog)

    def test_doctor_warns_once_on_outdated_managed_skills(self) -> None:
        self.command("skills", "install", "setup")
        folder = self.root / ".agents/skills/mem-construct-setup"
        guide = folder / "SKILL.md"
        guide.write_text("# Old skill\n")
        stamp = {"SKILL.md": hashlib.sha256(guide.read_bytes()).hexdigest()}
        (folder / ".memc-sha256").write_text(json.dumps(stamp))

        doctor = json.loads(self.command("doctor"))
        skill_notes = [
            w for w in doctor["warnings"] if "Outdated MemConstruct skills" in w
        ]
        self.assertEqual(len(skill_notes), 1)
        self.assertIn("setup", skill_notes[0])
        self.assertIn("memc skills update", skill_notes[0])

        self.command("skills", "update")
        after = json.loads(self.command("doctor"))
        self.assertEqual(
            [w for w in after["warnings"] if "Outdated MemConstruct skills" in w],
            [],
        )
