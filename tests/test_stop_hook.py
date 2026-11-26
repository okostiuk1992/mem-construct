"""The stop hook that asks the agent once per task to submit what it proved."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_repository_install import RepositoryFixture, git

from mem_construct.agents.infrastructure.install import HOOK_MARKER, STOP_MARKER
from mem_construct.memory.application.store import Store


class StopHookFixture(RepositoryFixture):
    def setUp(self):
        super().setUp()
        # Both requests are on by default. Each test class tests one of them.
        self.on = {
            **self.env,
            "MEMORY_SUBMIT_REMINDER": "on",
            "MEMORY_AGENT_VERDICTS": "off",
        }

    def prompt(self, session: str = "s1", env=None) -> None:
        request = {
            "cwd": str(self.main),
            "session_id": session,
            "turn_id": "turn-1",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Fix the billing rounding.",
            "transcript_path": None,
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request), env=env or self.on)
        self.assertEqual(run.returncode, 0, run.stderr)

    def stop(self, session: str = "s1", active=False, env=None, **extra):
        # The fields of the Codex stop.command.input schema.
        request = {
            "cwd": str(self.main),
            "session_id": session,
            "turn_id": "turn-1",
            "hook_event_name": "Stop",
            "stop_hook_active": active,
            "last_assistant_message": "Done.",
            "model": "test",
            "permission_mode": "default",
            "transcript_path": None,
            **extra,
        }
        return self.cli(
            self.main, "hook", stdin=json.dumps(request), env=env or self.on
        )

    def change(self) -> None:
        (self.main / "billing.py").write_text("ROUND = 2\n")


class StopHookTests(StopHookFixture):
    def test_reminds_once_after_a_change_without_a_submission(self):
        self.prompt()
        self.change()
        run = self.stop()
        self.assertEqual(run.returncode, 0, run.stderr)
        reply = json.loads(run.stdout)
        self.assertEqual(reply["decision"], "block")
        self.assertIn("Give task s1", reply["reason"])
        self.assertIn("mem-construct submit tool", reply["reason"])
        # The continuation that the reminder started, and later stops, end normally.
        self.assertEqual(self.stop(active=True).stdout, "")
        self.assertEqual(self.stop().stdout, "")

    def test_no_reminder_without_changes_or_after_a_submission(self):
        self.prompt()
        self.assertEqual(self.stop().stdout, "")
        submit = self.cli(
            self.main, "submit", "s1", "Round totals to cents.", "Seen.", env=self.on
        )
        self.assertEqual(submit.returncode, 0, submit.stderr)
        self.change()
        self.assertEqual(self.stop().stdout, "")

    def commit(self, message: str = "Billing") -> None:
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-q", "-m", message)

    def test_reminds_once_after_the_task_committed_its_change(self):
        self.prompt()
        self.change()
        self.commit()
        run = self.stop()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["decision"], "block")
        self.assertEqual(self.stop().stdout, "")

    def test_no_reminder_after_a_checkout_without_task_commits(self):
        git("-C", str(self.main), "branch", "-q", "start")
        git("-C", str(self.main), "switch", "-q", "--orphan", "other")
        git("-C", str(self.main), "commit", "-q", "--allow-empty", "-m", "Other")
        self.prompt()
        git("-C", str(self.main), "switch", "-q", "start")
        self.assertEqual(self.stop().stdout, "")

    def test_a_task_from_an_older_store_has_no_known_commits(self):
        self.prompt()
        db = self.folder / "store.sqlite3"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE task_heads")
        self.change()
        self.commit()
        self.assertEqual(self.stop().stdout, "")

    def test_both_requests_are_on_by_default_and_each_can_be_off(self):
        self.prompt(env=self.env)
        self.change()
        reason = json.loads(self.stop(env=self.env).stdout)["reason"]
        self.assertIn("submit tool", reason)
        self.assertIn("propose_verdict tool", reason)

        off = {
            **self.env,
            "MEMORY_SUBMIT_REMINDER": "off",
            "MEMORY_AGENT_VERDICTS": "off",
        }
        self.prompt("s2", env=off)
        self.assertEqual(self.stop("s2", env=off).stdout, "")
        bad = {**self.env, "MEMORY_SUBMIT_REMINDER": "yes"}
        run = self.stop(env=bad)
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIn("MEMORY_SUBMIT_REMINDER must be off or on", run.stderr)

    def test_the_guarded_profile_turns_it_on(self):
        run = self.cli(self.main, "install", "--profile", "guarded", "--agent", "all")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.prompt(env=self.env)
        # The agent files of the install are excluded, so they are no change.
        self.assertEqual(self.stop(env=self.env).stdout, "")
        self.change()
        self.assertEqual(
            json.loads(self.stop(env=self.env).stdout)["decision"], "block"
        )

    def test_a_chat_only_task_is_dismissed_until_it_changes_files(self):
        def task():
            store = Store(self.main, self.base / "state", vectors=False)
            self.addCleanup(store.db.close)
            return next(t for t in store.task_list() if t["id"] == "s1")

        self.prompt()
        self.assertEqual(self.stop().stdout, "")
        self.assertEqual((task()["chat_only"], task()["dismissed"]), (True, True))

        self.change()
        self.assertEqual(json.loads(self.stop().stdout)["decision"], "block")
        self.assertEqual((task()["chat_only"], task()["dismissed"]), (False, False))
        # A task that worked once stays a task that worked.
        self.commit()
        git("-C", str(self.main), "reset", "-q", "--hard", "HEAD~1")
        self.stop()
        self.assertFalse(task()["chat_only"])

    def test_unknown_task_or_store_sends_nothing_and_creates_nothing(self):
        self.change()
        other = {**self.on, "MEMORY_STATE": str(self.base / "other-state")}
        self.assertEqual(self.stop(env=other).stdout, "")
        self.assertFalse((self.base / "other-state").exists())
        self.prompt()
        self.assertEqual(self.stop(session="s2").stdout, "")
        self.assertEqual(json.loads(self.stop().stdout)["decision"], "block")

    def test_invalid_requests_never_fail(self):
        for stdin in (
            "not json",
            json.dumps({"hook_event_name": "Stop", "cwd": str(self.main)}),
        ):
            run = self.cli(self.main, "hook", stdin=stdin, env=self.on)
            self.assertEqual((run.returncode, run.stdout), (0, ""))
            self.assertTrue(run.stderr)
        run = self.stop(active="yes")
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIn("stop_hook_active must be true or false", run.stderr)

    def test_claude_code_request_uses_the_project_folder(self):
        nested = self.main / "vendor/lib"
        git("init", "-q", str(nested))
        self.prompt()
        self.change()
        # Claude Code sends no turn_id, and its cwd follows the shell.
        request = {
            "session_id": "s1",
            "transcript_path": "/tmp/t.jsonl",
            "cwd": str(nested),
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
        }
        env = {**self.on, "CLAUDE_PROJECT_DIR": str(self.main)}
        run = self.cli(
            nested, "hook", "--host", "claude", stdin=json.dumps(request), env=env
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["decision"], "block")

    def test_a_store_of_an_earlier_version_gets_the_table(self):
        self.prompt()
        db = self.folder / "store.sqlite3"
        # The Python module, not the sqlite3 command: the Linux test image has no command.
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE submit_reminders")
        self.change()
        self.assertEqual(json.loads(self.stop().stdout)["decision"], "block")


class StopHookInstallTests(RepositoryFixture):
    def hooks(self, path):
        return json.loads(path.read_text())["hooks"]

    def test_install_writes_both_hooks_for_both_agents(self):
        run = self.cli(self.main, "install", "--agent", "all")
        self.assertEqual(run.returncode, 0, run.stderr)
        for path, args in (
            (self.main / ".codex/hooks.json", ""),
            (self.main / ".claude/settings.local.json", " --host claude"),
        ):
            hooks = self.hooks(path)
            self.assertEqual(sorted(hooks), ["Stop", "UserPromptSubmit"])
            [prompt] = hooks["UserPromptSubmit"][0]["hooks"]
            [stop] = hooks["Stop"][0]["hooks"]
            self.assertEqual(prompt["statusMessage"], HOOK_MARKER)
            self.assertEqual(stop["statusMessage"], STOP_MARKER)
            self.assertEqual(stop["command"], prompt["command"])
            self.assertTrue(stop["command"].endswith("mem_construct.cli hook" + args))
        self.cli(self.main, "uninstall")
        self.assertFalse((self.main / ".codex/hooks.json").exists())
        self.assertFalse((self.main / ".claude/settings.local.json").exists())

    def test_an_install_without_the_stop_hook_is_completed(self):
        self.cli(self.main, "install", "--agent", "claude")
        settings = self.main / ".claude/settings.local.json"
        doc = json.loads(settings.read_text())
        # An earlier version wrote only the prompt hook. A Stop hook of the user stays.
        user_stop = {"hooks": [{"type": "command", "command": "echo done"}]}
        doc["hooks"]["Stop"] = [user_stop]
        settings.write_text(json.dumps(doc))
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertFalse(doctor["worktrees"][0]["claude"])

        run = self.cli(self.main, "install", "--agent", "claude")
        self.assertEqual(run.returncode, 0, run.stderr)
        stops = self.hooks(settings)["Stop"]
        self.assertEqual(stops[0], user_stop)
        self.assertEqual(stops[1]["hooks"][0]["statusMessage"], STOP_MARKER)
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertTrue(doctor["worktrees"][0]["claude"])

        self.cli(self.main, "uninstall", "--agent", "claude")
        self.assertEqual(self.hooks(settings), {"Stop": [user_stop]})


class AgentVerdictTests(StopHookFixture):
    def setUp(self):
        super().setUp()
        self.on = {
            **self.env,
            "MEMORY_AGENT_VERDICTS": "on",
            "MEMORY_SUBMIT_REMINDER": "off",
        }

    def tools(self, env, calls=()):
        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=["-m", "mem_construct.cli", "--project", str(self.main), "mcp"],
                env=env,
            )
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                names = {t.name for t in (await client.list_tools()).tools}
                replies = []
                for args in calls:
                    reply = await client.call_tool("propose_verdict", args)
                    replies.append((reply.isError, reply.content[0].text))
                return names, replies

        return asyncio.run(exercise())

    def test_asks_once_for_a_verdict_after_a_change(self):
        self.prompt()
        self.change()
        reply = json.loads(self.stop().stdout)
        self.assertIn("propose_verdict tool once with task s1", reply["reason"])
        self.assertNotIn("submit tool", reply["reason"])
        self.assertEqual(self.stop().stdout, "")

    def test_asks_for_both_when_both_settings_are_on(self):
        both = {**self.on, "MEMORY_SUBMIT_REMINDER": "on"}
        self.prompt(env=both)
        self.change()
        reason = json.loads(self.stop(env=both).stdout)["reason"]
        self.assertIn("submit tool", reason)
        self.assertIn("propose_verdict tool", reason)

    def test_no_request_for_a_task_with_a_proposal(self):
        self.prompt()
        names, replies = self.tools(
            self.on,
            [
                {"task": "s1", "verdict": "pass", "evidence": "Tests pass."},
                {"task": "s1", "verdict": "maybe", "evidence": "Unsure."},
            ],
        )
        self.assertIn("propose_verdict", names)
        self.assertEqual([error for error, _ in replies], [False, True])
        self.change()
        self.assertEqual(self.stop().stdout, "")

    def test_the_tool_is_on_by_default_and_can_be_off(self):
        names, _ = self.tools(self.env)
        self.assertIn("propose_verdict", names)
        names, _ = self.tools({**self.env, "MEMORY_AGENT_VERDICTS": "off"})
        self.assertNotIn("propose_verdict", names)
