"""Exercise the setup wizard and demo through the installed CLI entry point."""

import io
import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import EVIDENCE_MAX_CHARS, TEXT_MAX_CHARS
from mem_construct.memory.interface.demo import demo


class OnboardingTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "shop"
        self.state = self.base / "state"
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_", "GIT_"))
        }
        self.env.update(
            HOME=str(self.base),
            MEMORY_STATE=str(self.state),
            MEMORY_SOCKET=str(self.base / "absent.sock"),
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        subprocess.run(
            ["git", "init", "-q", str(self.project)], check=True, env=self.env
        )

    def cli(self, *args: str, answers: str = "", code: int = 0) -> str:
        # macOS can shrink pipes to 512 bytes. A file cannot block long answers.
        with tempfile.TemporaryFile("w+") as stdin:
            stdin.write(answers)
            stdin.seek(0)
            run = subprocess.run(
                [sys.executable, "-m", "mem_construct.cli", *args],
                cwd=self.base if args[0] == "demo" else self.project,
                env=self.env,
                stdin=stdin,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(run.returncode, code, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        return run.stdout

    def test_wizard_reports_apolo_refresh_failure(self) -> None:
        self.env["APOLO_HARNESS_PATH"] = str(self.base / "missing")
        (self.project / "AGENTS.md").write_text("<!-- apolo-agent-harness:start -->")
        output = self.cli("init", "--agent", "codex", "--interactive", answers="\n")
        self.assertIn("role refresh failed", output)
        self.assertTrue((self.project / ".codex/config.toml").is_file())

    def test_terminal_init_starts_the_wizard_without_flags(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen(
            [sys.executable, "-m", "mem_construct.cli", "init"],
            cwd=self.project,
            env=self.env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
        ) as child:
            output = bytearray()
            try:
                # Drain the terminal before answering, even for long project paths.
                while b"Choose an agent" not in output:
                    if not select.select([master], [], [], 10)[0]:
                        self.fail(f"No agent prompt. Output was {output!r}")
                    output.extend(os.read(master, 4096))
                os.write(master, b"q\n")
                self.assertEqual(child.wait(timeout=10), 0, output)
            finally:
                if child.poll() is None:
                    child.kill()
        self.assertFalse(self.state.exists())

    def test_piped_init_stays_json_and_ignores_answers(self) -> None:
        for flags in ((), ("--non-interactive",)):
            result = json.loads(self.cli("init", *flags, answers="codex\n"))
            self.assertEqual(result["root"], str(self.project))
        self.assertFalse((self.project / ".codex").exists())
        self.assertEqual(json.loads(self.cli("list")), [])

    def test_cancel_before_setup_writes_nothing(self) -> None:
        self.cli("init", "--interactive", answers="q\n")
        self.assertFalse(self.state.exists())
        self.cli("init", "--interactive", code=130)
        self.assertFalse(self.state.exists())

    def test_detects_without_executing_and_only_connects_selected_agent(self) -> None:
        for name in ("codex", "claude", "antigravity"):
            executable = self.base / name
            executable.write_text("#!/bin/sh\ntouch launched\n")
            executable.chmod(0o755)
        self.env["PATH"] = (
            str(self.base) + os.pathsep + self.env.get("PATH", os.defpath)
        )
        output = self.cli("init", "--interactive", answers="oops\nclaude\n\n")
        self.assertRegex(output, r"Codex\s+detected")
        self.assertRegex(output, r"Claude Code\s+detected")
        self.assertRegex(output, r"Antigravity\s+detected")
        self.assertIn("Choose a listed option", output)
        self.assertLess(
            output.index("transcript excerpts"), output.index("Choose an agent")
        )
        self.assertIn("MEMORY_SUMMARY_ON_PUSH=off", output)
        self.assertFalse((self.project / "launched").exists())
        self.assertTrue((self.project / ".claude/settings.local.json").exists())
        for path in (".codex", ".agents", ".git/hooks/pre-push"):
            self.assertFalse((self.project / path).exists())
        again = self.cli("init", "--interactive", answers="\n\n")
        self.assertIn("already connected", again)
        self.assertEqual(json.loads(self.cli("list")), [])

    def test_doctor_identifies_only_outdated_hooks_and_refreshes_each_agent(
        self,
    ) -> None:
        def updates() -> dict[str, str]:
            return json.loads(self.cli("doctor"))["worktrees"][0]["hook_updates"]

        self.assertEqual(updates(), {})
        self.cli("init", "--agent", "codex")
        self.cli("init", "--agent", "claude")
        self.cli("init", "--agent", "antigravity")
        self.assertEqual(updates(), {})
        codex = self.project / ".codex/hooks.json"
        claude = self.project / ".claude/settings.local.json"
        antigravity = self.project / ".agents/hooks.json"
        config = json.loads(codex.read_text())
        del config["hooks"]["Stop"]
        codex.write_text(json.dumps(config))
        config = json.loads(claude.read_text())
        config["hooks"]["PostToolUse"][0]["hooks"][0]["if"] = "Bash(git push *)"
        claude.write_text(json.dumps(config))
        config = json.loads(antigravity.read_text())
        del config["mem-construct"]["PostToolUse"]
        antigravity.write_text(json.dumps(config))
        before = (codex.read_bytes(), claude.read_bytes(), antigravity.read_bytes())
        commands = updates()
        self.assertEqual(
            commands,
            {
                "codex": "memc init --agent codex",
                "claude": "memc init --agent claude",
                "antigravity": "memc init --agent antigravity",
            },
        )
        self.assertEqual(
            before, (codex.read_bytes(), claude.read_bytes(), antigravity.read_bytes())
        )
        self.assertIn(
            "select to update hooks", self.cli("init", "--interactive", answers="q\n")
        )
        self.cli(*commands["codex"].split()[1:])
        self.assertEqual(
            updates(),
            {"claude": commands["claude"], "antigravity": commands["antigravity"]},
        )
        self.cli(*commands["claude"].split()[1:])
        self.assertEqual(updates(), {"antigravity": commands["antigravity"]})
        self.cli(*commands["antigravity"].split()[1:])
        self.assertEqual(updates(), {})
        (self.project / ".mcp.json").unlink()
        self.assertEqual(updates(), {})

    def test_doctor_distinguishes_inline_hooks_from_mcp_changes(self) -> None:
        path = self.project / ".codex/config.toml"
        path.parent.mkdir()
        path.write_text('[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ncommand = "echo user"\n')
        self.cli("init", "--agent", "codex")
        current = path.read_text()
        path.write_text(current.replace("timeout = 15", "timeout = 12"))
        state = json.loads(self.cli("doctor"))["worktrees"][0]
        self.assertEqual(state["hook_updates"], {"codex": "memc init --agent codex"})
        path.write_text(
            current.replace('approval_mode = "approve"', 'approval_mode = "ask"')
        )
        state = json.loads(self.cli("doctor"))["worktrees"][0]
        self.assertFalse(state["codex"])
        self.assertEqual(state["hook_updates"], {})

    def test_overlapping_setup_submissions_share_one_candidate(self) -> None:
        with (
            patch.dict(os.environ, self.env, clear=True),
            closing(Store(self.project)) as first,
            closing(Store(self.project)) as second,
        ):
            fact = ("Shipping starts at $50.", "shipping.py")
            start = first.start

            def overlap(task: str, prompt: str) -> dict:
                second.submit_setup_fact(*fact)
                return start(task, prompt)

            with patch.object(first, "start", side_effect=overlap):
                memory = first.submit_setup_fact(*fact)
            self.assertEqual(second.candidate_count(), 1)
            self.assertEqual(second.inspect(memory)["status"], "candidate")

    def test_retry_resumes_only_the_same_pending_fact_and_evidence(self) -> None:
        answers = "0\nShipping starts at $50.\nshipping.py\n"
        self.cli("init", "--interactive", answers=answers, code=130)
        original = json.loads(self.cli("list"))[0]
        self.cli(
            "init",
            "--interactive",
            answers=answers.replace("shipping.py", "test.py") + "n\n",
        )
        self.cli(
            "init", "--interactive", answers=answers + "yes\nChecked shipping.py.\n"
        )
        first, other = json.loads(self.cli("list"))
        self.assertEqual(first["id"], original["id"])
        self.assertEqual(first["status"], "active")
        self.assertEqual(other["status"], "candidate")

    def test_only_confirmed_fact_with_proof_reaches_the_next_task(self) -> None:
        for index, confirmation in enumerate(
            ("", "n\n", "yes\n\n", "yes\nI read the shipping test.\n")
        ):
            answers = f"0\nShipping limit {index} is $50.\nshipping.py\n{confirmation}"
            self.cli(
                "init",
                "--interactive",
                answers=answers,
                code=0 if confirmation else 130,
            )
        rows = json.loads(self.cli("list"))
        self.assertEqual([r["status"] for r in rows], ["candidate"] * 3 + ["active"])
        again = self.cli("init", "--interactive", answers="0\n")
        self.assertIn("already has verified memories", again)
        self.assertEqual(json.loads(self.cli("list")), rows)
        self.cli("start", "checkout", "shipping limit")
        result = json.loads(self.cli("recall", "checkout", "shipping limit"))
        self.assertEqual([r["id"] for r in result["records"]], [rows[-1]["id"]])

    def test_explicit_agent_skips_selection_and_never_touches_other_agents(
        self,
    ) -> None:
        output = self.cli("init", "--agent", "codex", "--interactive", answers="\n")
        self.assertNotIn("Choose an agent", output)
        self.assertLess(
            output.index("transcript excerpts"), output.index("Connected Codex")
        )
        self.assertIn("MEMORY_SUMMARY_ON_PUSH=off", output)
        self.assertTrue((self.project / ".codex/config.toml").is_file())
        self.assertFalse((self.project / ".mcp.json").exists())
        self.assertEqual(json.loads(self.cli("list")), [])

    def test_oversized_inputs_can_be_corrected_in_place(self) -> None:
        fact = "x" * (TEXT_MAX_CHARS + 1)
        evidence = "y" * (EVIDENCE_MAX_CHARS + 1)
        answers = f"0\n{fact}\nShipping is free.\n{evidence}\nshop.py\nn\n"
        output = self.cli("init", "--interactive", answers=answers)
        self.assertIn(str(TEXT_MAX_CHARS), output)
        self.assertIn(str(EVIDENCE_MAX_CHARS), output)
        (saved,) = json.loads(self.cli("list"))
        self.assertEqual(saved["text"], "Shipping is free.")
        self.assertEqual(saved["status"], "candidate")

    def test_blank_evidence_does_not_save_a_candidate(self) -> None:
        output = self.cli("init", "--interactive", answers="0\nUnconfirmed claim\n\n")
        self.assertIn("No memory was saved", output)
        self.assertEqual(json.loads(self.cli("list")), [])

    def test_failed_demo_restores_environment_and_removes_temporary_data(self) -> None:
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch(
                "mem_construct.memory.interface.demo.run_check", return_value=(1, None)
            ) as check,
            redirect_stdout(io.StringIO()) as output,
        ):
            before = dict(os.environ)
            with self.assertRaisesRegex(RuntimeError, "shipping check failed"):
                demo()
            self.assertEqual(dict(os.environ), before)
            store = check.call_args.args[0]
            self.assertFalse(store.root.exists())
            self.assertFalse(store.folder.exists())
            self.assertNotIn("Verified memory", output.getvalue())

    def test_demo_ignores_inherited_project_and_cleans_up(self) -> None:
        self.env.update(
            GIT_DIR=str(self.project / ".git"),
            GIT_WORK_TREE=str(self.project),
            MEMORY_CATALOG=str(self.base / "missing.json"),
            TMPDIR=str(self.base),
        )
        before = set(self.base.iterdir())
        for _ in range(2):
            output = self.cli("demo")
            self.assertIn("no verified memories", output)
            self.assertIn("The check passed", output)
            self.assertRegex(output, r"Verified memory\s+The shop offers free shipping")
            self.assertEqual(set(self.base.iterdir()), before)
            self.assertEqual(list(self.project.iterdir()), [self.project / ".git"])
