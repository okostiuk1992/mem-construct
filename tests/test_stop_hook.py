"""The stop hook that asks the agent once per task to submit what it proved."""

import asyncio
import json
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_judge import FAKE_CODEX
from test_repository_install import RepositoryFixture, git, mcp_calls
from test_task_tools import SUMMARY

from mem_construct.agents.infrastructure.install_common import (
    HOOK_MARKER,
    PUSH_MARKER,
    STOP_MARKER,
)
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

    def prompt(
        self,
        session: str = "s1",
        env=None,
        text: str = "Fix the billing rounding.",
        cwd=None,
        turn: str = "turn-1",
    ) -> None:
        cwd = cwd or self.main
        request = {
            "cwd": str(cwd),
            "session_id": session,
            "turn_id": turn,
            "hook_event_name": "UserPromptSubmit",
            "prompt": text,
            "transcript_path": None,
        }
        run = self.cli(cwd, "hook", stdin=json.dumps(request), env=env or self.on)
        self.assertEqual(run.returncode, 0, run.stderr)

    def stop(self, session: str = "s1", active=False, env=None, cwd=None, **extra):
        cwd = cwd or self.main
        # The fields of the Codex stop.command.input schema.
        request = {
            "cwd": str(cwd),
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
        return self.cli(cwd, "hook", stdin=json.dumps(request), env=env or self.on)

    def change(self) -> None:
        (self.main / "billing.py").write_text("ROUND = 2\n")

    def commit(self, message: str = "Billing") -> None:
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-q", "-m", message)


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

    def test_no_reminder_for_a_chat_in_a_worktree_that_was_already_dirty(self):
        env = {**self.on, "MEMORY_AGENT_VERDICTS": "on"}
        self.change()
        self.prompt(env=env)
        self.assertEqual(self.stop(env=env).stdout, "")
        # An edit of the task still asks.
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.assertEqual(json.loads(self.stop(env=env).stdout)["decision"], "block")

    def test_no_reminder_for_a_chat_that_only_accepted_an_alias(self):
        # MemConstruct writes the domain catalog when an alias is accepted.
        for verdicts in ("off", "on"):
            with self.subTest(verdicts=verdicts):
                env = {**self.on, "MEMORY_AGENT_VERDICTS": verdicts}
                session = f"alias-{verdicts}"
                self.prompt(session, env=env)
                catalog = self.main / ".memory" / "domains.json"
                catalog.parent.mkdir(exist_ok=True)
                # A valid catalog with new content, as an accepted alias leaves it.
                catalog.write_text(
                    self.catalog.read_text() + "\n" * (2 + len(verdicts))
                )
                self.assertEqual(self.stop(session, env=env).stdout, "")
                # An edit of the task still asks.
                (self.main / "billing.py").write_text(f"ROUND = {verdicts!r}\n")
                stopped = self.stop(session, env=env).stdout
                self.assertEqual(json.loads(stopped)["decision"], "block")
                (self.main / "billing.py").unlink()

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
        self.commit()
        reason = json.loads(self.stop(env=self.env).stdout)["reason"]
        self.assertIn("submit tool", reason)
        self.assertIn("with the changes from this review", reason)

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

    def antigravity(self, event: str, **fields):
        request = {
            "conversationId": "c1",
            "workspacePaths": [str(self.main)],
            "transcriptPath": "/tmp/transcript.jsonl",
            "modelName": "auto",
            "lastUserInput": "Fix the billing rounding.",
            "hookEventName": event,
            "cwd": str(self.main),
            **fields,
        }
        run = self.cli(
            self.main / ".agents",
            "hook",
            "--host",
            "antigravity",
            stdin=json.dumps(request),
            env=self.on,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_antigravity_request_injects_memory_and_continues_once(self):
        (self.main / ".agents").mkdir()
        reply = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=0)
        [step] = reply["injectSteps"]
        self.assertIn("Project memory:", step["systemMessage"]["systemMessage"])
        # Later model calls of the turn get nothing.
        later = self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=0)
        self.assertEqual(later, {})
        self.change()
        cancel = self.antigravity("Stop", terminationReason="USER_CANCELED")
        self.assertEqual(cancel, {})
        stop = self.antigravity("Stop", terminationReason="NO_TOOL_CALL")
        self.assertEqual(stop["decision"], "continue")
        self.assertIn("Give task c1", stop["reason"])
        again = self.antigravity(
            "Stop", terminationReason="NO_TOOL_CALL", continuationActive=True
        )
        self.assertEqual(again, {})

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
        for path, args, push_filter in (
            (self.main / ".codex/hooks.json", "", None),
            (
                self.main / ".claude/settings.local.json",
                " --host claude",
                "Bash(git push *)",
            ),
        ):
            hooks = self.hooks(path)
            self.assertEqual(sorted(hooks), ["PostToolUse", "Stop", "UserPromptSubmit"])
            [prompt] = hooks["UserPromptSubmit"][0]["hooks"]
            [stop] = hooks["Stop"][0]["hooks"]
            [tool_group] = hooks["PostToolUse"]
            [push] = tool_group["hooks"]
            self.assertEqual(prompt["statusMessage"], HOOK_MARKER)
            self.assertEqual(stop["statusMessage"], STOP_MARKER)
            self.assertEqual(push["statusMessage"], PUSH_MARKER)
            self.assertEqual(tool_group["matcher"], "Bash")
            self.assertEqual(push.get("if"), push_filter)
            self.assertEqual(stop["command"], prompt["command"])
            self.assertEqual(push["command"], prompt["command"])
            self.assertTrue(stop["command"].endswith("mem_construct.cli hook" + args))
        antigravity = json.loads((self.main / ".agents/hooks.json").read_text())
        hook = antigravity["mem-construct"]
        self.assertEqual(sorted(hook), ["PreInvocation", "Stop"])
        self.assertEqual(hook["PreInvocation"], hook["Stop"])
        [handler] = hook["Stop"]
        self.assertTrue(
            handler["command"].endswith("mem_construct.cli hook --host antigravity")
        )
        self.cli(self.main, "uninstall")
        self.assertFalse((self.main / ".codex/hooks.json").exists())
        self.assertFalse((self.main / ".claude/settings.local.json").exists())
        self.assertEqual(list((self.main / ".agents").rglob("*.json")), [])

    def test_antigravity_plugin_starts_the_server_of_its_worktree(self):
        run = self.cli(self.main, "install", "--agent", "antigravity")
        self.assertEqual(run.returncode, 0, run.stderr)
        plugin = self.main / ".agents/plugins/mem-construct"
        self.assertEqual(
            json.loads((plugin / "plugin.json").read_text()), {"name": "mem-construct"}
        )
        server = json.loads((plugin / "mcp_config.json").read_text())["mcpServers"][
            "mem-construct"
        ]

        async def tools():
            # The plugin names the worktree, so another start folder finds the same store.
            params = StdioServerParameters(
                command=server["command"],
                args=server["args"],
                env={**self.env, **server["env"]},
                cwd=self.base,
            )
            async with (
                stdio_client(params) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                listed = await client.list_tools()
                reply = await client.call_tool("get_task_summary", {"task": "none"})
                return [t.name for t in listed.tools], reply.isError

        names, failed = asyncio.run(tools())
        self.assertIn("submit", names)
        self.assertFalse(failed)
        self.assertTrue((self.folder / "store.sqlite3").exists())

        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertTrue(doctor["worktrees"][0]["antigravity"])
        self.cli(self.main, "uninstall")
        self.assertFalse((plugin / "mcp_config.json").exists())
        self.assertFalse((plugin / "plugin.json").exists())

    def test_antigravity_install_keeps_other_hooks_and_refuses_a_foreign_entry(self):
        path = self.main / ".agents/hooks.json"
        path.parent.mkdir()
        other = {"PreInvocation": [{"command": "./remind.sh"}]}
        path.write_text(json.dumps({"reminder": other}))
        run = self.cli(self.main, "install", "--agent", "antigravity")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            sorted(json.loads(path.read_text())), ["mem-construct", "reminder"]
        )
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertTrue(doctor["worktrees"][0]["antigravity"])
        self.cli(self.main, "uninstall")
        self.assertEqual(json.loads(path.read_text()), {"reminder": other})

        path.write_text(json.dumps({"mem-construct": other}))
        run = self.cli(self.main, "install", "--agent", "antigravity")
        self.assertEqual(run.returncode, 1)
        self.assertIn("has another mem-construct hook", run.stderr)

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


class ChangeReviewTests(StopHookFixture):
    def setUp(self):
        super().setUp()
        self.on = {
            **self.env,
            "MEMORY_AGENT_VERDICTS": "on",
            "MEMORY_SUBMIT_REMINDER": "off",
        }

    def tools(self, env):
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
                return {t.name for t in (await client.list_tools()).tools}

        return asyncio.run(exercise())

    def test_asks_once_for_a_review_summary_after_a_commit(self):
        self.prompt()
        self.change()
        # A change without a commit requests no summary.
        self.assertEqual(self.stop().stdout, "")
        self.commit()
        reply = json.loads(self.stop().stdout)
        self.assertIn(
            "update the summary for task s1 with the changes from this review",
            reply["reason"],
        )
        # The agent does not judge its own work.
        self.assertNotIn("verdict", reply["reason"])
        self.assertNotIn("submit tool", reply["reason"])
        self.assertEqual(self.stop().stdout, "")

    def test_asks_for_both_when_both_settings_are_on(self):
        both = {**self.on, "MEMORY_SUBMIT_REMINDER": "on"}
        self.prompt(env=both)
        self.change()
        self.commit()
        reason = json.loads(self.stop(env=both).stdout)["reason"]
        self.assertIn("submit tool", reason)
        self.assertIn("with the changes from this review", reason)

    def test_no_request_for_a_task_with_a_proposal(self):
        self.prompt()
        self.review_store().propose_outcome("s1", True, "Tests pass.")
        self.change()
        self.assertEqual(self.stop().stdout, "")

    def review_store(self):
        store = Store(self.main, self.base / "state", vectors=False)
        self.addCleanup(store.close)
        return store

    def requested_review(self, turn: str = "turn-1"):
        run = self.stop(turn_id=turn)
        self.assertEqual(run.returncode, 0, run.stderr)
        reply = json.loads(run.stdout)
        self.assertEqual(reply["decision"], "block")
        return (
            reply["reason"]
            .split("update the summary for task ", 1)[1]
            .split(" with the changes from this review")[0]
        )

    def test_refinement_updates_one_review_and_commit_and_push_keep_it_actionable(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        review = self.requested_review()
        self.assertEqual(review, "s1")
        store.propose_outcome(review, True, "First checks pass.")
        original_context = store.assessment_context(review)

        self.prompt(turn="refinement", text="Refine billing rounding.")
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.commit("Refine billing")
        self.assertEqual(self.requested_review("refinement"), review)
        self.assertEqual(self.stop(turn_id="refinement").stdout, "")
        self.assertTrue(store.verdict_proposals()[0]["stale"])
        store.propose_outcome(review, True, "Refined checks pass.")
        with self.assertRaisesRegex(ValueError, "The change set changed"):
            store.propose_outcome(
                review, False, "Old checks failed.", assessment_context=original_context
            )

        # A commit of the reviewed contents asks only for the summary.
        self.prompt(turn="commit", text="Record the release note.")
        git("-C", str(self.main), "commit", "-q", "--allow-empty", "-m", "Note")
        self.assertIn(
            f"update the summary for task {review} with the commits",
            json.loads(self.stop(turn_id="commit").stdout)["reason"],
        )
        self.assertEqual(self.stop(turn_id="commit").stdout, "")
        self.prompt(turn="push", text="Push this commit.")
        remote = self.base / "remote.git"
        git("init", "-q", "--bare", str(remote))
        git("-C", str(self.main), "push", "-q", str(remote), "HEAD:refs/heads/main")
        self.assertEqual(self.stop(turn_id="push").stdout, "")
        [pending] = store.verdict_proposals()
        self.assertFalse(pending["stale"])
        self.assertEqual(pending["evidence"], "Refined checks pass.")
        store.decide_verdict(review, "confirm")

    def test_catalog_edit_after_commit_in_the_review_turn_keeps_proposal_current(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        review = self.requested_review()
        store.propose_outcome(review, True, "Checks pass.")
        self.assertFalse(store.verdict_proposals()[0]["stale"])

        (self.main / ".memory").mkdir()
        (self.main / ".memory/domains.json").write_text(
            '{"version": 1, "domains": []}\n'
        )
        self.assertFalse(store.verdict_proposals()[0]["stale"])
        # The review covers its commit. A later edit waits for its own commit.
        (self.main / "billing.py").write_text("ROUND = 40\n")
        self.assertFalse(store.verdict_proposals()[0]["stale"])

    def test_committing_a_catalog_edit_keeps_proposal_current(self):
        store = self.review_store()
        self.prompt()
        self.change()
        (self.main / ".memory").mkdir()
        catalog = self.main / ".memory/domains.json"
        catalog.write_text('{"version": 1, "domains": []}\n')
        self.commit("Billing and catalog")
        review = self.requested_review()
        store.propose_outcome(review, True, "Checks pass.")
        self.assertFalse(store.verdict_proposals()[0]["stale"])
        catalog.write_text('{"version": 1, "domains": [{"id": "b"}]}\n')
        git("-C", str(self.main), "commit", "-qam", "Catalog only")
        self.assertFalse(store.verdict_proposals()[0]["stale"])

    def test_catalog_outside_the_repository_keeps_snapshots_available(self):
        store = self.review_store()
        outside = self.base / "platform-domains.json"
        outside.write_text('{"version": 1, "domains": []}\n')
        self.prompt()
        self.change()
        self.commit()
        review = self.requested_review()
        with patch.dict(os.environ, {"MEMORY_CATALOG": str(outside)}):
            store.propose_outcome(review, True, "Checks pass.")
            [pending] = store.verdict_proposals()
            self.assertFalse(pending["snapshot_unavailable"])
            self.assertFalse(pending["stale"])

    def test_changes_after_a_commit_refine_the_undecided_review(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        original = self.requested_review()
        store.propose_outcome(original, True, "Billing checks pass.")
        self.prompt(turn="followup", text="Add shipping fees.")
        (self.main / "shipping.py").write_text("FEE = 3\n")
        self.commit("Shipping")
        self.assertEqual(self.requested_review("followup"), original)
        self.assertTrue(store.verdict_proposals()[0]["stale"])
        store.propose_outcome(original, True, "Billing and shipping checks pass.")
        [item] = store.task_list()
        self.assertEqual(item["id"], original)
        proposal = item["proposed_verdict"]
        self.assertEqual((proposal["status"], proposal["stale"]), ("pending", False))
        store.decide_verdict(original, "confirm")
        self.assertEqual(store.report()["outcomes"]["judged"], 1)

    def test_followup_after_decision_preserves_the_earlier_outcome(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        original = self.requested_review()
        store.propose_outcome(original, True, "Original checks pass.")
        store.decide_verdict(original, "confirm")
        self.prompt(turn="followup", text="Add another rounding mode.")
        (self.main / "billing.py").write_text("ROUND = 3\nMODE = 'up'\n")
        self.commit("Rounding mode")
        followup = self.requested_review("followup")
        self.assertNotEqual(followup, original)
        store.propose_outcome(followup, False, "The new test fails.")
        store.decide_verdict(followup, "confirm")
        self.assertEqual(
            store.task_verdict_history(original)[0]["evidence"], "Original checks pass."
        )
        self.assertEqual(store.report()["outcomes"]["judged"], 2)

    def test_a_push_drafts_the_review_of_its_turn_when_the_turn_ends(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        original = self.requested_review()
        store.propose_outcome(original, True, "Original checks pass.")
        store.decide_verdict(original, "confirm")
        codex = self.base / "codex"
        codex.write_text(
            FAKE_CODEX.format(python=sys.executable, log=str(self.base / "log.json"))
        )
        codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
        env = {
            **self.on,
            "MEMORY_SUMMARY_ON_PUSH": "on",
            "MEMORY_JUDGE_CODEX": str(codex),
            "FAKE_CODEX_ANSWER": json.dumps(SUMMARY),
        }

        # The turn commits and pushes before the stop opens its review.
        self.prompt(turn="followup", text="Add another rounding mode.", env=env)
        (self.main / "billing.py").write_text("ROUND = 3\nMODE = 'up'\n")
        self.commit("Rounding mode")
        push = {
            "cwd": str(self.main),
            "session_id": "s1",
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "git push"},
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(push), env=env)
        self.assertIn("when the turn ends", json.loads(run.stdout)["systemMessage"])
        self.assertIsNone(store.summary_draft(original))

        # The stop asks for the verdict of the new review. The agent then works.
        reason = json.loads(self.stop(turn_id="followup", env=env).stdout)["reason"]
        followup = store.latest_review_task("s1")
        self.assertNotEqual(followup, original)
        self.assertIn(f"task {followup}", reason)
        self.assertIsNone(store.summary_draft(followup))

        # The continuation ends the turn and starts the draft of the new review.
        run = self.stop(turn_id="followup", active=True, env=env)
        self.assertEqual((run.returncode, run.stdout), (0, ""), run.stderr)
        deadline = time.monotonic() + 30
        while (store.summary_draft(followup) or {}).get("status") != "ready":
            self.assertLess(time.monotonic(), deadline, store.summary_draft(followup))
            time.sleep(0.2)
        self.assertEqual(store.summary_draft(followup)["proposal"], SUMMARY)
        self.assertIsNone(store.summary_draft(original))
        self.assertIsNone(store.pushed_review("s1"))

    def test_a_bad_push_setting_keeps_the_stop_requests(self):
        self.prompt()
        self.change()
        self.commit()
        run = self.stop(env={**self.on, "MEMORY_SUMMARY_ON_PUSH": "yes"})
        self.assertIn(
            "with the changes from this review", json.loads(run.stdout)["reason"]
        )

    def test_edit_and_commit_in_one_turn_opens_a_review(self):
        self.prompt()
        self.change()
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-qm", "New billing change")

        review = self.requested_review()
        store = self.review_store()
        store.propose_outcome(review, True, "Billing checks pass.")
        self.assertFalse(store.verdict_proposals()[0]["stale"])

    def test_changes_wait_for_the_turn_that_commits_them(self):
        self.prompt()
        self.change()
        self.assertEqual(self.stop().stdout, "")
        self.prompt(turn="edit", text="Round to three places.")
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.assertEqual(self.stop(turn_id="edit").stdout, "")

        self.prompt(turn="commit", text="Commit this change.")
        self.commit()
        self.assertEqual(self.requested_review("commit"), "s1")
        self.assertEqual(self.stop(turn_id="commit").stdout, "")

    def test_commit_of_a_preexisting_worktree_change_opens_no_review(self):
        self.change()
        self.prompt()
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-qm", "Commit earlier work")
        reason = json.loads(self.stop().stdout)["reason"]
        self.assertIn("with the commits of this turn", reason)
        self.assertNotIn("with the changes from this review", reason)
        self.assertEqual(self.review_store().verdict_proposals(), [])

    def test_a_summary_saved_in_the_turn_skips_the_review_request(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        store.update_task_summary("s1", SUMMARY)
        self.assertEqual(self.stop().stdout, "")

        # The next turn saves no summary, so its commit gets a request.
        self.prompt(turn="followup", text="Add shipping fees.")
        (self.main / "shipping.py").write_text("FEE = 3\n")
        self.commit("Shipping")
        self.assertEqual(self.requested_review("followup"), "s1")

    def test_a_commit_after_the_saved_summary_keeps_the_request(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        store.update_task_summary("s1", SUMMARY)
        # The agent commits more work after it saved the summary.
        (self.main / "shipping.py").write_text("FEE = 3\n")
        self.commit("Shipping")
        self.assertEqual(self.requested_review(), "s1")

    def test_a_summary_saved_in_the_turn_skips_the_commit_request(self):
        self.change()
        self.prompt()
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-qm", "Commit earlier work")
        self.review_store().update_task_summary("s1", SUMMARY)
        self.assertEqual(self.stop().stdout, "")

    def test_a_turn_without_a_summary_revision_keeps_the_request(self):
        store = self.review_store()
        self.prompt()
        # A turn of an older store recorded no summary revision.
        with store.db:
            store.db.execute("UPDATE review_turns SET summary_revision=NULL")
        self.change()
        self.commit()
        store.update_task_summary("s1", SUMMARY)
        self.assertEqual(self.requested_review(), "s1")

    def test_an_older_store_gets_the_summary_revision_column(self):
        self.prompt()
        db = self.folder / "store.sqlite3"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE review_turns DROP COLUMN summary_revision")
        self.change()
        self.commit()
        # The stop opens the store, which adds the column back. The old turn keeps the request.
        self.assertEqual(self.requested_review(), "s1")
        with closing(sqlite3.connect(db)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(review_turns)")
            }
        self.assertIn("summary_revision", columns)

    def test_agents_have_no_verdict_tool(self):
        # The judge agent proposes a verdict only when the user asks for it.
        self.assertNotIn("propose_verdict", self.tools(self.env))
        self.assertNotIn("propose_verdict", self.tools(self.on))


class ChangedFilesLabelTests(StopHookFixture):
    """A task takes its final label from the files that it changed."""

    DOMAINS = {
        "version": 1,
        "domains": [
            {"id": "billing", "name": "Billing"},
            {"id": "shipping", "name": "Shipping"},
            {"id": "returns", "name": "Returns"},
        ],
    }

    def setUp(self):
        super().setUp()
        self.catalog.write_text(json.dumps(self.DOMAINS))
        self.on["MEMORY_CATALOG"] = str(self.catalog)
        self.off = {
            **self.on,
            "MEMORY_SUBMIT_REMINDER": "off",
            "MEMORY_AGENT_VERDICTS": "off",
        }

    def end(self, session: str = "s1", cwd=None) -> str:
        """End a turn with both stop requests off, and return the hook output."""
        run = self.stop(session, env=self.off, cwd=cwd)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def write(self, *paths: str, root=None) -> None:
        for path in paths:
            target = (root or self.main) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x = 1\n")

    def labels(self, task: str = "s1") -> dict:
        with closing(sqlite3.connect(self.folder / "store.sqlite3")) as db:
            row = db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        return json.loads(row[0])

    def report(self) -> dict:
        run = self.cli(self.main, "report", env=self.on)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)["tasks"]

    def test_an_issue_task_submits_a_record_with_the_domain_of_its_files(self):
        for session, path in (
            ("ts", "billing/export.ts"),
            ("py", "billing/invoice_export.py"),
            ("tf", "infra/billing/main.tf"),
        ):
            self.prompt(session, text="Read APS-504.")
            self.write(path)
            run = self.cli(
                self.main, "submit", session, f"A {session} note.", "Seen.", env=self.on
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            memory = json.loads(run.stdout)["id"]
            record = self.cli(self.main, "inspect", str(memory), env=self.on)
            self.assertEqual(
                json.loads(json.loads(record.stdout)["scopes"]), ["billing"]
            )
            labels = self.labels(session)
            self.assertEqual(
                (labels["scopes"], labels["scope_source"]),
                (["billing"], "changed_files"),
                path,
            )
            (self.main / path).unlink()

    def test_the_mcp_submit_tool_labels_the_task_first(self):
        self.prompt(text="Read APS-504.")
        self.write("shipping/rates.ts")
        [(error, text)] = mcp_calls(
            self.main,
            self.on,
            [
                (
                    "submit",
                    {"task": "s1", "text": "Rates round up.", "evidence": "Seen."},
                )
            ],
        )
        self.assertFalse(error, text)
        self.assertEqual(self.labels()["scopes"], ["shipping"])

    def test_the_stop_hook_labels_with_both_requests_off(self):
        self.prompt(text="Read APS-504.")
        self.write("billing/export.ts")
        self.assertEqual(self.end(), "")
        self.assertEqual(self.labels()["scope_source"], "changed_files")
        with closing(sqlite3.connect(self.folder / "store.sqlite3")) as db:
            stop = db.execute("SELECT worked FROM task_stops WHERE task='s1'")
            self.assertEqual(stop.fetchone(), (1,))

    def test_a_retry_of_the_stop_event_changes_nothing(self):
        self.prompt(text="Read APS-504.")
        self.write("billing/export.ts")
        self.end()
        first = self.labels()
        self.end()
        self.assertEqual(self.labels(), first)

    def test_a_chat_without_changes_keeps_the_task_without_a_domain(self):
        self.prompt(text="Read APS-504.")
        self.end()
        self.assertEqual(self.labels()["scopes"], ["unknown"])

    def test_a_prompt_label_stays_and_the_report_counts_a_disagreement(self):
        self.prompt()
        self.write("shipping/rates.ts")
        self.end()
        labels = self.labels()
        self.assertEqual(
            (labels["scopes"], labels["scope_source"], labels["changed_scopes"]),
            (["billing"], "rules", ["shipping"]),
        )
        self.assertEqual(self.report()["prompt_label_disagreed"], 1)

    def test_the_changed_files_confirm_or_replace_a_recall_label(self):
        self.prompt("confirmed", text="Read APS-504.")
        self.cli(
            self.main, "recall", "confirmed", "Fix the billing export.", env=self.on
        )
        self.prompt("replaced", text="Read APS-505.")
        self.cli(
            self.main, "recall", "replaced", "Fix the shipping label.", env=self.on
        )
        self.assertEqual(self.labels("replaced")["scope_source"], "recall")
        self.write("billing/export.ts")
        self.end("confirmed")
        self.end("replaced")

        labels = self.labels("replaced")
        self.assertEqual(
            {k: labels[k] for k in ("scopes", "scope_source", "provisional_scopes")},
            {
                "scopes": ["billing"],
                "scope_source": "changed_files",
                "provisional_scopes": ["shipping"],
            },
        )
        self.assertEqual(labels["provisional_source"], "recall")
        tasks = self.report()
        self.assertEqual(tasks["provisional_confirmed"]["recall"], 1)
        self.assertEqual(tasks["provisional_replaced"]["recall"], 1)
        self.assertEqual(tasks["prompt_label_disagreed"], 0)

        # More files can update the label. It keeps the provisional label.
        self.write("shipping/a.ts", "shipping/b.ts", "shipping/c.ts")
        self.end("replaced")
        labels = self.labels("replaced")
        self.assertEqual(
            (labels["scopes"], labels["provisional_scopes"]),
            (["shipping"], ["shipping"]),
        )
        self.assertEqual(self.report()["provisional_confirmed"]["recall"], 2)

    def test_a_store_without_the_start_head_uses_the_worktree_changes(self):
        self.prompt(text="Read APS-504.")
        self.write("shipping/rates.ts")
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-q", "-m", "Rates")
        self.write("billing/export.ts")
        with closing(sqlite3.connect(self.folder / "store.sqlite3")) as db, db:
            db.execute("DROP TABLE task_heads")
        self.end()
        self.assertEqual(self.labels()["scopes"], ["billing"])

    def test_the_committed_and_the_worktree_changes_count_from_the_start(self):
        self.prompt(text="Read APS-504.")
        self.write("shipping/rates.ts", "shipping/fees.ts")
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-q", "-m", "Rates")
        self.write("billing/export.ts")
        self.end()
        self.assertEqual(self.labels()["scopes"], ["shipping"])

    def test_more_than_fifty_files_give_no_label(self):
        self.prompt(text="Read APS-504.")
        self.write(*(f"billing/part_{n}.ts" for n in range(51)))
        self.end()
        self.assertEqual(self.labels()["scopes"], ["unknown"])

    def test_no_label_when_no_domain_has_half_of_the_paths(self):
        self.prompt(text="Read APS-504.")
        self.write("billing/a.ts", "shipping/b.ts", "returns/c.ts", "docs/notes.ts")
        self.end()
        self.assertEqual(self.labels()["scopes"], ["unknown"])

    def test_each_worktree_reads_only_its_own_changes(self):
        self.prompt(text="Read APS-504.", cwd=self.linked)
        self.write("shipping/rates.ts")
        self.write("billing/export.ts", root=self.linked)
        self.end(cwd=self.linked)
        self.assertEqual(self.labels()["scopes"], ["billing"])
