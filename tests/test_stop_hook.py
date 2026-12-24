"""Test silent turn tracking and automatic drafts after pushes."""

import asyncio
import json
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_judge import FAKE_CODEX
from test_repository_install import RepositoryFixture, git, mcp_calls
from test_task_tools import SUMMARY

from mem_construct.classification.domain.changes import DomainEdit, DomainMerge
from mem_construct.classification.domain.modules import has_other_changes
from mem_construct.classification.infrastructure.catalog_files import (
    worktree_code_files,
)
from mem_construct.workspace.infrastructure.settings import (
    save_choice,
)
from mem_construct.agents.interface.hooks import (
    CAPTURE_USE,
    MODULES_PER_REQUEST,
    antigravity_tool_request,
    confirmed_push_head,
    push_hook,
    stop_hook,
)
from mem_construct.agents.infrastructure.install_common import (
    HOOK_MARKER,
    PUSH_MARKER,
    STOP_MARKER,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_modules import UNPLACED_MODULES_MAX


class StopHookFixture(RepositoryFixture):
    def setUp(self):
        super().setUp()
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
    ) -> str:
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

        return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"]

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

    def antigravity(self, event: str, env=None, **fields):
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
            env=env or self.on,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)


class StopHookTests(StopHookFixture):
    def test_stop_ignores_validation_before_an_edit(self) -> None:
        self.prompt()
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            store.record_milestone("s1", "Baseline", "Tests passed.", "passed")
            self.change()
            self.assertEqual(self.stop().stdout, "")
            store.record_milestone("s1", "Validation", "Tests passed.", "passed")
            self.assertEqual(json.loads(self.stop().stdout)["decision"], "block")

    def test_validation_covers_the_current_turn_after_a_review(self) -> None:
        env = {**self.on, "MEMORY_TASK_SUMMARIES": "on"}
        self.prompt(env=env)
        self.change()
        self.commit()
        self.assertEqual(self.stop(env=env).stdout, "")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            store.record_milestone("s1", "First", "Tests passed.", "passed")
            store.record_host_turn("s1", "s1", "next", None)
            self.assertEqual(self.stop(env=env, turn_id="next").stdout, "")
            (self.main / "billing.py").write_text("ROUND = 3\n")
            store.record_milestone("s1", "Second", "Tests passed.", "passed")
            self.assertEqual(
                json.loads(self.stop(env=env, turn_id="next").stdout)["decision"],
                "block",
            )

    def test_claude_push_uses_the_linked_worktree_head(self) -> None:
        self.prompt()
        remote = str(self.base / "origin.git")
        git("init", "--bare", "-q", remote)
        git("-C", str(self.main), "remote", "add", "origin", remote)
        for root in (self.main, self.linked):
            git("-C", str(root), "commit", "--allow-empty", "-qm", root.name)
            git("-C", str(root), "push", "-q", "-u", "origin", "HEAD")
        event = dict(
            cwd=str(self.linked),
            session_id="s1",
            tool_name="Bash",
            tool_input={"command": "git push origin HEAD"},
        )
        with (
            patch.dict(
                "os.environ",
                {
                    **self.on,
                    "CLAUDE_PROJECT_DIR": str(self.main),
                    "MEMORY_SUMMARY_ON_PUSH": "on",
                },
            ),
            patch(
                "mem_construct.agents.application.summarize_task.start_summary_draft"
            ) as start,
            closing(Store(self.linked, self.base / "state", vectors=False)) as store,
        ):
            push_hook(event, host="claude")
            self.assertEqual(
                store.push_range("s1", start.call_args.args[2])[1], store.head()
            )

    def test_extraction_requires_a_matching_pushed_branch(self):
        project = str(self.main)
        remote = str(self.base / "remote.git")
        git("init", "--bare", "-q", remote)
        git("-C", project, "remote", "add", "origin", remote)
        git("-C", project, "push", "-q", "-u", "origin", "HEAD")
        head = confirmed_push_head("git push origin HEAD", project)
        self.assertIsNotNone(head)
        self.assertEqual(confirmed_push_head("git push", project), head)
        self.assertIsNone(confirmed_push_head("git push origin linked", project))
        self.assertIsNone(
            confirmed_push_head("git push origin --delete linked", project)
        )
        git("-C", project, "commit", "-q", "--allow-empty", "-m", "Unpublished")
        self.assertIsNone(confirmed_push_head("git push origin HEAD", project))

    def test_stop_is_silent_and_a_later_prompt_can_remind_once(self):
        self.assertNotIn("mem-construct submit tool", self.prompt())
        self.change()
        for active in (False, True, False):
            run = self.stop(active=active)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertIn("mem-construct submit tool", self.prompt(turn="next"))
        self.assertNotIn("mem-construct submit tool", self.prompt(turn="later"))

    def test_passed_validation_requests_one_decision_without_a_stop_loop(self):
        self.prompt()
        self.change()
        store = Store(self.main, self.base / "state", vectors=False)
        self.addCleanup(store.db.close)
        store.record_milestone("s1", "Validation", "Tests passed.", "passed")
        reply = json.loads(self.stop().stdout)
        self.assertEqual(reply["decision"], "block")
        self.assertIn("skip_memory", reply["reason"])
        self.assertEqual(self.stop(active=True).stdout, "")
        self.assertEqual(self.stop().stdout, "")
        store.skip_memory("s1", "The tests cover an existing rule.")
        self.assertEqual(self.stop().stdout, "")
        self.assertNotIn("mem-construct submit tool", self.prompt(turn="next"))

    def test_a_reminder_on_a_prompt_replaces_the_request_of_the_stop_hook(self):
        self.prompt()
        self.change()
        self.assertEqual(self.stop().stdout, "")
        self.assertIn("mem-construct submit tool", self.prompt(turn="next"))
        store = Store(self.main, self.base / "state", vectors=False)
        self.addCleanup(store.db.close)
        store.record_milestone("s1", "Validation", "Tests passed.", "passed")
        self.assertEqual(self.stop(turn="next").stdout, "")

    def test_a_routine_task_gets_no_request_for_a_decision(self):
        prompt = self.prompt()
        self.assertIn(CAPTURE_USE, prompt)
        self.assertNotIn("skip_memory", prompt)
        self.assertNotIn("skip-memory", prompt)
        self.change()
        self.assertEqual(self.stop().stdout, "")
        off = {**self.on, "MEMORY_SUBMIT_REMINDER": "off"}
        self.assertNotIn(CAPTURE_USE, self.prompt(env=off, turn="next"))

    def test_no_reminder_without_changes_or_after_a_submission(self):
        self.prompt()
        self.assertEqual(self.stop().stdout, "")
        submit = self.cli(
            self.main, "submit", "s1", "Round totals to cents.", "Seen.", env=self.on
        )
        self.assertEqual(submit.returncode, 0, submit.stderr)
        self.change()
        self.assertEqual(self.stop().stdout, "")
        self.assertNotIn("mem-construct submit tool", self.prompt(turn="next"))

    def test_no_reminder_for_a_chat_in_a_worktree_that_was_already_dirty(self):
        env = {**self.on, "MEMORY_TASK_SUMMARIES": "on"}
        self.change()
        self.prompt(env=env)
        self.assertEqual(self.stop(env=env).stdout, "")
        # A later edit must also stay silent.
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.assertEqual(self.stop(env=env).stdout, "")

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
                # A later edit must also stay silent.
                (self.main / "billing.py").write_text(f"ROUND = {verdicts!r}\n")
                stopped = self.stop(session, env=env).stdout
                self.assertEqual(stopped, "")
                (self.main / "billing.py").unlink()

    def test_stops_silently_after_the_task_committed_its_change(self):
        self.prompt()
        self.change()
        self.commit()
        run = self.stop()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, "")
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

    def test_stop_is_silent_with_both_settings_on(self):
        self.prompt(env=self.env)
        self.change()
        self.commit()
        run = self.stop(env=self.env)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        off = {**self.env, "MEMORY_SUBMIT_REMINDER": "off"}
        self.assertNotIn("mem-construct submit tool", self.prompt(env=off, turn="next"))
        self.assertIn(
            "mem-construct submit tool", self.prompt(env=self.env, turn="again")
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
        self.assertEqual(self.stop().stdout, "")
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
        self.assertEqual(self.stop().stdout, "")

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
        self.assertEqual(run.stdout, "")

    def test_antigravity_request_injects_memory_and_stops_on_validated_turn(self):
        (self.main / ".agents").mkdir()
        reply = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=0)
        [step] = reply["injectSteps"]
        self.assertIn("Project memory:", step["systemMessage"]["systemMessage"])
        # Later model calls of the turn get nothing.
        later = self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=0)
        self.assertEqual(later, {})
        # Blank transcript paths normalize to None in host_turns.
        blank = self.antigravity(
            "PreInvocation", invocationNum=0, initialNumSteps=1, transcriptPath="   "
        )
        self.assertIn("injectSteps", blank)
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            turns = store.db.execute(
                "SELECT turn, transcript FROM host_turns WHERE session='c1' ORDER BY rowid"
            ).fetchall()
            self.assertEqual(
                [(r["turn"], r["transcript"]) for r in turns],
                [("0", "/tmp/transcript.jsonl"), ("1", None)],
            )
            self.change()
            cancel = self.antigravity("Stop", terminationReason="USER_CANCELED")
            self.assertEqual(cancel, {})
            # No passing milestone yet: Stop stays silent.
            self.assertEqual(
                self.antigravity("Stop", terminationReason="NO_TOOL_CALL"), {}
            )
            store.record_milestone("c1", "Validation", "Tests passed.", "passed")
            # Non-normal stops do not force continuation or consume submit_reminders.
            self.assertEqual(
                self.antigravity("Stop", terminationReason="TERMINAL_STEP_TYPE"), {}
            )
            stop = self.antigravity("Stop", terminationReason="NO_TOOL_CALL")
            self.assertEqual(stop["decision"], "continue")
            self.assertIn("skip_memory", stop["reason"])
            again = self.antigravity(
                "Stop", terminationReason="NO_TOOL_CALL", continuationActive=True
            )
            self.assertEqual(again, {})
            self.assertEqual(
                self.antigravity("Stop", terminationReason="NO_TOOL_CALL"), {}
            )
            for bad_fields in (
                {"invocationNum": False, "initialNumSteps": 0},
                {"invocationNum": 0, "initialNumSteps": True},
            ):
                bad = self.cli(
                    self.main / ".agents",
                    "hook",
                    "--host",
                    "antigravity",
                    stdin=json.dumps(
                        {
                            "conversationId": "c1",
                            "hookEventName": "PreInvocation",
                            "cwd": str(self.main),
                            "lastUserInput": "Fix it.",
                            **bad_fields,
                        }
                    ),
                    env=self.on,
                )
                self.assertEqual((bad.returncode, bad.stdout), (0, ""))
                self.assertIn("invocationNum", bad.stderr)

    def test_antigravity_tool_request_uses_step_idx_fallback(self):
        parsed = antigravity_tool_request(
            {
                "cwd": str(self.main),
                "conversationId": "c1",
                "stepIdx": 7,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "git push"},
                },
            }
        )
        self.assertEqual(parsed["event"], "step-7")
        ignored_bool = antigravity_tool_request(
            {
                "cwd": str(self.main),
                "conversationId": "c1",
                "stepIdx": True,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "git push"},
                },
            }
        )
        self.assertIsNone(ignored_bool["event"])

    def test_a_store_of_an_earlier_version_gets_the_table(self):
        self.prompt()
        db = self.folder / "store.sqlite3"
        # The Python module, not the sqlite3 command: the Linux test image has no command.
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE submit_reminders")
        self.change()
        self.assertEqual(self.stop().stdout, "")


class ModuleRequestTests(StopHookFixture):
    """The stop hook asks the agent that added a module for its domain."""

    def setUp(self) -> None:
        super().setUp()
        self.on["MEMORY_DOMAIN_PROPOSALS"] = "on"
        self.on["MEMORY_CATALOG"] = str(self.catalog)
        # The hook counts only the commits of the user of the checkout.
        self.on["GIT_COMMITTER_NAME"] = "Test"
        self.on["GIT_COMMITTER_EMAIL"] = "test@example.com"
        # The tests also open the store in this process.
        catalog = patch.dict("os.environ", {"MEMORY_CATALOG": str(self.catalog)})
        catalog.start()
        self.addCleanup(catalog.stop)
        (self.main / "earlier.py").write_text("")
        self.commit("Earlier")

    def add(self, *names: str) -> None:
        for name in names:
            (self.main / name).write_text("RATE = 1\n")

    def asked(self, **options) -> str:
        run = self.stop(**options)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return json.loads(run.stdout)["reason"] if run.stdout else ""

    def suggest(self, **fields) -> tuple[bool, str]:
        call = {"task": "s1", "module": "ledger.py", "reason": "Rates.", **fields}
        [reply] = mcp_calls(self.main, self.on, [("suggest_module_domain", call)])
        return reply

    def test_the_agent_places_each_new_module_once(self) -> None:
        self.prompt()
        # An edit of an earlier module adds no module.
        self.add("earlier.py")
        self.assertEqual(self.asked(), "")
        self.add("ledger.py", "test_ledger.py", "billing.py")
        (self.main / "blob.dat").write_bytes(b"\0\1")
        self.assertEqual(self.asked(active=True), "")
        reason = self.asked()
        self.assertIn('["ledger.py"]', reason)
        self.assertIn("task s1", reason)
        self.assertIn("Catalog domain IDs: billing.", reason)
        self.assertEqual(self.asked(), "")
        # The commit gives no second request, but a second module gives one.
        self.commit()
        self.add("shipping.py")
        self.commit("Shipping")
        self.assertIn('["shipping.py"]', self.asked())

        catalog = self.catalog.read_text()
        new = {"id": "rates", "name": "Rates", "description": "Tax rates."}
        for fields, problem in (
            ({}, "Supply one of"),
            ({"domain": "billing", "shared": True}, "Supply one of"),
            ({"domain": "gone"}, "Select an existing"),
            ({"new_domain": {"id": "rates"}}, "id, name, and description"),
            ({"new_domain": {**new, "id": "billing"}}, "exists"),
            ({"shared": True, "module": "earlier.py"}, "this task added"),
            ({"shared": True, "task": "other"}, "which files this task added"),
        ):
            with self.subTest(fields=fields):
                failed, text = self.suggest(**fields)
                self.assertTrue(failed)
                self.assertIn(problem, text)
        self.assertFalse(self.suggest(domain="billing")[0])
        # A later answer replaces the first one.
        self.assertFalse(self.suggest(new_domain=new)[0])
        self.assertEqual(self.catalog.read_text(), catalog)
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            self.assertEqual(
                store.module_suggestions(["ledger.py", "shipping.py"]),
                {"ledger.py": {"domain": None, "new_domain": new, "reason": "Rates."}},
            )
            store.dismiss_task("s1", True)
            version = store.task_deletion_preview("s1")["effects_version"]
            store.delete_task("s1", expected_effects_version=version)
            self.assertEqual(store.module_suggestions(["ledger.py"]), {})

    def commit_catalog(self) -> Path:
        """Put the catalog in the worktree, so an agent can add a module to it."""
        catalog = self.main / ".memory/domains.json"
        catalog.parent.mkdir(exist_ok=True)
        catalog.write_text(self.catalog.read_text())
        self.on["MEMORY_CATALOG"] = str(catalog)
        self.commit("Catalog")
        return catalog

    def aliases(self, catalog: Path) -> list[str]:
        return json.loads(catalog.read_text())["domains"][0].get("aliases", [])

    def answer(self, **fields: object) -> dict:
        failed, text = self.suggest(**fields)
        self.assertFalse(failed, text)
        return json.loads(text)

    def test_sessions_share_the_hook_text_before_the_memory_data(self) -> None:
        # Hosts cache a prompt up to its first difference, so a task ID comes last.
        self.commit_catalog()
        shared = [
            self.prompt(session=session).partition("\nProject memory:\n")
            for session in ("first-session", "second-session")
        ]
        self.assertIn("suggest_module_domain", shared[0][0])
        self.assertEqual(shared[0][0], shared[1][0])
        self.assertIn('"task":"first-session"', shared[0][2])

    def test_an_agent_places_a_new_module_before_its_commit(self) -> None:
        catalog = self.commit_catalog()
        before = self.aliases(catalog)
        self.assertIn("Before you commit a new source file", self.prompt())
        self.add("ledger.py", "tax_ledger.py", "rates.py")
        # The stop hook has not asked yet.
        answer = self.answer(domain="billing")
        self.assertEqual(answer["status"], "placed")
        self.assertIn("commit the module", answer["next"])
        self.assertEqual(self.aliases(catalog), [*before, "ledger"])
        # The own change of the first module does not block the second one.
        second = self.answer(domain="billing", module="tax_ledger.py")
        self.assertEqual(second["status"], "placed")
        # Git does not track the file yet, but its name is not out of date.
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
        ):
            stale = store.module_gaps()["stale_module_aliases"]
        self.assertNotIn({"domain": "billing", "alias": "tax_ledger"}, stale)
        # A repeated call gives the same answer.
        self.assertEqual(self.answer(domain="billing"), answer)
        self.assertIn("in domain billing", self.answer(shared=True)["next"])
        self.assertEqual(
            self.answer(module="rates.py", shared=True)["status"], "pending"
        )
        self.assertEqual(self.asked(), "")

    def test_other_catalog_changes_and_an_undo_keep_the_module_pending(self) -> None:
        catalog = self.commit_catalog()
        before = self.aliases(catalog)
        self.prompt()
        self.add("ledger.py")
        committed = catalog.read_text()
        data = json.loads(committed)
        data["domains"].append({"id": "own", "name": "Own edit"})
        catalog.write_text(json.dumps(data))
        answer = self.answer(domain="billing")
        self.assertEqual(answer["status"], "pending")
        self.assertIn("other changes", answer["next"])
        catalog.write_text(committed)
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
        ):
            self.assertEqual(store.module_gaps()["stale_module_aliases"], [])
            [placed] = store.placed_modules()
            self.assertEqual(
                (placed["path"], placed["domain"]), ("ledger.py", "billing")
            )
            store.undo_placed_module("ledger.py")
            self.assertEqual(store.placed_modules(), [])
            self.assertIn("ledger.py", store.module_suggestions(["ledger.py"]))
            with self.assertRaisesRegex(ValueError, "Reload"):
                store.undo_placed_module("ledger.py")
        self.assertEqual(self.aliases(catalog), before)
        answer = self.answer(domain="billing")
        self.assertEqual(answer["status"], "pending")
        self.assertIn("The user removed", answer["next"])

    @contextmanager
    def store(self, catalog: Path) -> Iterator[Store]:
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
        ):
            yield store

    def undo(self, catalog: Path, module: str) -> None:
        with self.store(catalog) as store:
            store.undo_placed_module(module)

    def test_two_worktrees_can_place_the_same_path(self) -> None:
        # Each worktree reads its own catalog.
        catalog, linked = self.share_catalog()
        self.prompt()
        self.prompt("s2", cwd=self.linked)
        self.add("ledger.py", "rates.py")
        for name in ("ledger.py", "rates.py"):
            (self.linked / name).write_text("RATE = 2\n")
            answer = self.answer(domain="billing", module=name)
            self.assertEqual(answer["status"], "placed")

        call = {"task": "s2", "module": "ledger.py", "reason": "Rates."}
        replies = mcp_calls(
            self.linked,
            self.on,
            [
                ("suggest_module_domain", {**call, "domain": "billing"}),
                (
                    "suggest_module_domain",
                    {**call, "module": "rates.py", "shared": True},
                ),
            ],
        )
        self.assertEqual(
            [json.loads(text)["status"] for _, text in replies], ["placed", "pending"]
        )
        self.assertIn("ledger", self.aliases(linked))
        self.assertNotIn("rates", self.aliases(linked))
        self.assertEqual(self.aliases(catalog), ["ledger", "rates"])
        # The store keeps only the latest answer for a path.
        with self.store(catalog) as store:
            self.assertEqual(
                [item["path"] for item in store.placed_modules()], ["ledger.py"]
            )

    def claude(
        self,
        event: str,
        session: str,
        cwd: Path,
        turn: str = "one",
        prompt: str = "Fix the billing rounding.",
    ) -> str:
        """Run a Claude Code hook. The session starts in the main worktree."""
        request = {
            "session_id": session,
            "prompt_id": turn,
            "transcript_path": None,
            "cwd": str(cwd),
            "hook_event_name": event,
            "prompt": prompt,
            "stop_hook_active": False,
        }
        env = {**self.on, "CLAUDE_PROJECT_DIR": str(self.main)}
        run = self.cli(
            cwd, "hook", "--host", "claude", stdin=json.dumps(request), env=env
        )
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return run.stdout

    def share_catalog(self) -> tuple[Path, Path]:
        """Commit the catalog in both worktrees. Return their catalog files."""
        catalog = self.commit_catalog()
        git("-C", str(self.linked), "reset", "-q", "--hard", "main-worktree/HEAD")
        self.on["MEMORY_CATALOG"] = ".memory/domains.json"
        return catalog, self.linked / ".memory/domains.json"

    def test_a_claude_chat_in_a_linked_worktree_places_its_own_module(self) -> None:
        catalog, linked = self.share_catalog()
        before = self.aliases(catalog)
        self.claude("UserPromptSubmit", "s1", self.linked)
        # Another chat adds a file in the main worktree.
        self.add("shipping.py")
        self.assertEqual(self.claude("Stop", "s1", self.linked), "")

        (self.linked / "src").mkdir()
        (self.linked / "src/ledger.py").write_text("RATE = 1\n")
        # The shell can be in a folder of the worktree.
        reply = self.claude("Stop", "s1", self.linked / "src")
        self.assertIn('["src/ledger.py"]', json.loads(reply)["reason"])
        # The server runs in the main worktree.
        answer = self.answer(domain="billing", module="src/ledger.py")
        self.assertEqual(answer["status"], "placed")
        self.assertEqual(self.aliases(linked), [*before, "ledger"])
        self.assertEqual(self.aliases(catalog), before)

    def test_a_chat_that_moves_does_not_own_the_files_of_the_new_worktree(self) -> None:
        self.share_catalog()
        # The first contents of each turn are known only with the change reviews.
        self.on["MEMORY_AGENT_VERDICTS"] = "on"
        self.claude("UserPromptSubmit", "s1", self.main)
        (self.linked / "shipping.py").write_text("RATE = 1\n")
        git("-C", str(self.linked), "add", "-A")
        git("-C", str(self.linked), "commit", "-q", "-m", "Shipping")
        (self.linked / "rates.py").write_text("RATE = 1\n")
        # Only the shell is in the linked worktree until the next prompt.
        self.assertEqual(self.claude("Stop", "s1", self.linked), "")
        self.assertEqual(self.worked("s1"), 0)
        self.claude("UserPromptSubmit", "s1", self.linked, "two")
        self.assertEqual(self.claude("Stop", "s1", self.linked, "two"), "")
        self.assertEqual(self.worked("s1"), 0)
        # A retry of the first prompt does not move the task back.
        self.claude("UserPromptSubmit", "s1", self.main, "one")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            turns = store.db.execute("SELECT turn FROM review_turns").fetchall()
        self.assertEqual([row["turn"] for row in turns], ["two"])
        (self.linked / "ledger.py").write_text("RATE = 1\n")
        reply = self.claude("Stop", "s1", self.linked, "two")
        self.assertIn('["ledger.py"]', json.loads(reply)["reason"])
        for module in ("shipping.py", "rates.py"):
            failed, text = self.suggest(domain="billing", module=module)
            self.assertTrue(failed)
            self.assertIn("older than its work", text)

    def worked(self, task: str) -> int:
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            return store.one("SELECT worked FROM task_stops WHERE task=?", (task,))[
                "worked"
            ]

    def test_a_move_drops_the_unanswered_requests(self) -> None:
        self.share_catalog()
        (self.linked / "ledger.py").write_text("RATE = 1\n")
        self.claude("UserPromptSubmit", "s1", self.main)
        self.add("ledger.py")
        self.assertIn("ledger.py", self.claude("Stop", "s1", self.main))
        self.claude("UserPromptSubmit", "s1", self.linked, "two")
        failed, text = self.suggest(domain="billing")
        self.assertTrue(failed)
        self.assertIn("older than its work", text)

    def test_the_approval_runs_in_the_worktree_of_the_task(self) -> None:
        self.share_catalog()
        self.claude("UserPromptSubmit", "s1", self.linked)
        request = {
            "session_id": "s1",
            "cwd": str(self.main),
            "hook_event_name": "Stop",
            "stop_hook_active": False,
        }
        hooks = "mem_construct.agents.interface.hooks"
        with (
            patch.dict("os.environ", {**self.on, "CLAUDE_PROJECT_DIR": str(self.main)}),
            patch(f"{hooks}.automatic_approval_setting", return_value=True),
            patch.object(Store, "automatic_candidates", return_value=iter([{}])),
            patch(f"{hooks}.start_in_background") as start,
        ):
            stop_hook(request, host="claude")
        self.assertEqual(Path(start.call_args.args[0]).resolve(), self.linked.resolve())

    def test_the_hooks_work_after_the_worktree_of_the_task_is_removed(self) -> None:
        self.share_catalog()
        self.claude("UserPromptSubmit", "s1", self.linked)
        git("-C", str(self.main), "worktree", "remove", "--force", str(self.linked))
        self.add("shipping.py")
        self.assertEqual(self.claude("Stop", "s1", self.main), "")
        event = {
            "cwd": str(self.main),
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "git push origin HEAD"},
        }
        summary = "mem_construct.agents.application.summarize_task.start_summary_draft"
        env = {
            **self.on,
            "CLAUDE_PROJECT_DIR": str(self.main),
            "MEMORY_AGENT_VERDICTS": "on",
            "MEMORY_SUMMARY_ON_PUSH": "on",
        }
        with patch.dict("os.environ", env), patch(summary) as start:
            self.assertIn("summary draft", push_hook(event, host="claude") or "")
        start.assert_called_once()

    def test_a_task_from_an_older_store_gets_its_worktree(self) -> None:
        self.share_catalog()
        self.claude("UserPromptSubmit", "s1", self.main)
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            with store.db:
                store.db.execute("DELETE FROM task_worktrees")
        self.claude("UserPromptSubmit", "s1", self.linked, "two")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            root = store.task_worktree("s1")
        self.assertEqual(root.resolve(), self.linked.resolve())

    def test_a_move_starts_no_review_range_from_the_new_worktree(self) -> None:
        self.share_catalog()
        git("-C", str(self.main), "commit", "-q", "--allow-empty", "-m", "Foreign")
        self.on["MEMORY_AGENT_VERDICTS"] = "on"
        self.claude("UserPromptSubmit", "s1", self.main)
        self.add("ledger.py")
        self.commit("Own")
        self.claude("Stop", "s1", self.main)

        def commits() -> list[str]:
            with closing(Store(self.main, self.base / "state", vectors=False)) as store:
                return [line.split(" ", 1)[1] for line in store.review_commits("s1")]

        self.assertEqual(commits(), ["Own"])
        self.claude("UserPromptSubmit", "s1", self.linked, "two")
        self.assertEqual(commits(), [])

    def test_a_shell_in_the_git_folder_uses_the_project_folder(self) -> None:
        self.claude("UserPromptSubmit", "s1", self.main / ".git")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            self.assertTrue(store.has_task("s1"))

    def test_the_task_that_added_a_module_takes_an_unanswered_request(self) -> None:
        catalog = self.commit_catalog()
        self.prompt("other")
        self.prompt("s1")
        self.add("ledger.py", "rates.py")
        self.assertIn("ledger.py", self.asked(session="other"))
        answer = self.answer(domain="billing")
        self.assertEqual(answer["status"], "placed")
        self.assertIn("ledger", self.aliases(catalog))
        # An answer of another task stays.
        shared = {"module": "rates.py", "shared": True}
        self.assertEqual(self.answer(**shared, task="other")["status"], "pending")
        failed, text = self.suggest(domain="billing", module="rates.py")
        self.assertTrue(failed)
        self.assertIn("Another task already suggested", text)

    def test_the_answer_names_the_reason_for_a_file_without_a_request(self) -> None:
        self.commit_catalog()
        self.prompt()
        (self.main / "scripts").mkdir()
        self.add("billing.py", "test_ledger.py", "scripts/deploy.py")
        for module in ("billing.py", "test_ledger.py", "scripts/deploy.py"):
            answer = self.answer(domain="billing", module=module)
            self.assertEqual(answer["status"], "covered")
        self.add("ledger.py", "rates.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        (self.main / "ledger.py").unlink()
        for fields, problem in (
            ({"module": "ledger.py"}, "has no code file ledger.py"),
            ({"module": "rates.py", "task": "other"}, "does not know which files"),
        ):
            failed, text = self.suggest(domain="billing", **fields)
            self.assertTrue(failed)
            self.assertIn(problem, text)

    def test_a_removed_worktree_is_reported(self) -> None:
        self.share_catalog()
        self.claude("UserPromptSubmit", "s1", self.linked)
        git("-C", str(self.main), "worktree", "remove", "--force", str(self.linked))
        for reuse in (None, "folder", "repository"):
            with self.subTest(reuse=reuse):
                if reuse:
                    self.linked.mkdir(exist_ok=True)
                if reuse == "repository":
                    git("init", "-q", str(self.linked))
                failed, text = self.suggest(domain="billing")
                self.assertTrue(failed)
                self.assertIn("does not exist", text)
        self.assertEqual(len(list((self.base / "state").glob("*/store.sqlite3"))), 1)

    def set_task_scope(self, store: Store, scope: str) -> None:
        with store.db:
            store.db.execute(
                "UPDATE tasks SET labels=json_set(labels,'$.scopes',json_array(?))",
                (scope,),
            )

    def test_submit_reads_the_worktree_of_the_task(self) -> None:
        self.share_catalog()
        git("-C", str(self.linked), "commit", "-q", "--allow-empty", "-m", "Linked")
        with closing(Store(self.linked, self.base / "state", vectors=False)) as store:
            head = store.head()
        self.claude("UserPromptSubmit", "s1", self.linked, prompt="Continue.")
        # Another chat changes a billing file in the main worktree.
        self.add("billing.py")

        def submit(text: str) -> tuple[str, str]:
            call = {"task": "s1", "text": text, "evidence": "A test shows it."}
            [(failed, reply)] = mcp_calls(self.main, self.on, [("submit", call)])
            self.assertFalse(failed, reply)
            with closing(Store(self.main, self.base / "state", vectors=False)) as store:
                row = store.one(
                    "SELECT revision,scopes FROM memories WHERE id=?",
                    (json.loads(reply)["id"],),
                )
            return row["revision"], row["scopes"]

        self.assertEqual(submit("Alpha holds."), (head, '["unknown"]'))
        (self.linked / "billing.py").write_text("RATE = 2\n")
        self.assertEqual(submit("Beta holds."), (head, '["billing"]'))

    def test_submit_saves_after_the_worktree_is_removed(self) -> None:
        self.share_catalog()
        self.claude("UserPromptSubmit", "s1", self.linked, prompt="Continue.")
        git("-C", str(self.main), "worktree", "remove", "--force", str(self.linked))
        self.add("billing.py")
        # Only the catalog of the removed worktree had this domain.
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            self.set_task_scope(store, "rates")
        call = {"task": "s1", "text": "Alpha holds.", "evidence": "A test shows it."}
        [(failed, reply)] = mcp_calls(self.main, self.on, [("submit", call)])
        self.assertFalse(failed, reply)
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            [row] = store.db.execute("SELECT scopes FROM memories").fetchall()
        self.assertEqual(row["scopes"], '["unknown"]')

    def test_submit_keeps_the_project_scope_of_a_task(self) -> None:
        self.share_catalog()
        with closing(Store(self.main, self.base / "state")) as store:
            store.start("s1", "Continue.")
            self.set_task_scope(store, "project")
            memory = store.submit("s1", "Alpha holds.", "A test shows it.")["id"]
            row = store.one("SELECT scopes FROM memories WHERE id=?", (memory,))
        self.assertEqual(row["scopes"], '["project"]')

    def test_a_symlinked_catalog_changes_only_inside_the_worktree(self) -> None:
        catalog = self.commit_catalog()
        inside = self.main / "config/domains.json"
        inside.parent.mkdir()
        catalog.rename(inside)
        catalog.symlink_to("../config/domains.json")
        self.commit("Link the catalog")
        self.prompt()
        self.add("ledger.py", "rates.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        self.assertTrue(catalog.is_symlink())
        self.assertIn("ledger", self.aliases(inside))
        self.commit("Ledger")

        outside = self.catalog.read_text()
        catalog.unlink()
        catalog.symlink_to(self.catalog)
        self.commit("Link an outside catalog")
        answer = self.answer(domain="billing", module="rates.py")
        self.assertIn("not in this worktree", answer["next"])
        self.assertEqual(self.catalog.read_text(), outside)

    def test_a_domain_merge_keeps_the_undo_of_a_module(self) -> None:
        catalog = self.commit_catalog()
        data = json.loads(catalog.read_text())
        data["domains"].append({"id": "books", "name": "Books"})
        catalog.write_text(json.dumps(data))
        self.commit("Books")
        self.prompt()
        self.add("ledger.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        with self.store(catalog) as store:
            merge = DomainMerge("billing", "books")
            store.change_domain(merge, store.current_catalog_version())
            [placed] = store.placed_modules()
            self.assertEqual(placed["domain"], "books")
            self.assertIn("ledger", self.aliases(catalog))
            store.undo_placed_module("ledger.py")
            self.assertEqual(store.placed_modules(), [])
        self.assertNotIn("ledger", self.aliases(catalog))

    def test_a_deleted_task_leaves_its_module_in_the_catalog(self) -> None:
        catalog = self.commit_catalog()
        self.prompt()
        self.add("ledger.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        with self.store(catalog) as store:
            store.dismiss_task("s1", True)
            version = store.task_deletion_preview("s1")["effects_version"]
            store.delete_task("s1", expected_effects_version=version)
            self.assertEqual(store.placed_modules(), [])
        self.assertIn("ledger", self.aliases(catalog))

        # The name has no owner now, so it blocks other modules until a commit.
        self.prompt("s2")
        self.add("rates.py")
        call = {"domain": "billing", "module": "rates.py", "task": "s2"}
        self.assertIn("other changes", self.answer(**call)["next"])
        git("-C", str(self.main), "commit", "-q", "-m", "Catalog", str(catalog))
        self.assertEqual(self.answer(**call)["status"], "placed")

    def test_a_running_server_follows_the_setting(self) -> None:
        catalog = self.commit_catalog()
        self.on["MEMORY_DOMAIN_PROPOSALS"] = "off"
        self.prompt()
        self.add("ledger.py", "rates.py")

        def calls() -> Iterator[tuple[str, dict]]:
            call = {"task": "s1", "domain": "billing", "reason": "Rates."}
            yield "suggest_module_domain", {**call, "module": "ledger.py"}
            # The server runs while the user changes the setting.
            save_choice(self.base / "state", "MEMORY_PLACE_MODULES", "off")
            yield "suggest_module_domain", {**call, "module": "rates.py"}

        replies = mcp_calls(self.main, self.on, calls())
        self.assertEqual(
            [json.loads(text)["status"] for _, text in replies], ["placed", "pending"]
        )
        self.assertIn("ledger", self.aliases(catalog))
        self.assertNotIn("rates", self.aliases(catalog))

    def test_an_undo_of_a_committed_module_stays_out_of_the_next_commit(self) -> None:
        catalog = self.commit_catalog()
        self.prompt()
        self.add("ledger.py", "shipping.py")
        (self.main / "parts").mkdir()
        self.add("parts/ledger.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        self.commit("Add the modules")
        self.undo(catalog, "ledger.py")
        undone = catalog.read_text()
        answer = self.answer(domain="billing", module="shipping.py")
        self.assertIn("other changes", answer["next"])
        # The Undo covers another file with the same name.
        answer = self.answer(domain="billing", module="parts/ledger.py")
        self.assertIn("The user removed", answer["next"])
        self.assertEqual(catalog.read_text(), undone)

    def test_a_restored_catalog_takes_the_module_again(self) -> None:
        catalog = self.commit_catalog()
        committed = catalog.read_text()
        self.prompt()
        self.add("ledger.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        catalog.write_text(committed)
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        self.assertIn("ledger", self.aliases(catalog))

    def test_a_name_that_the_user_removed_from_the_domain_stays_out(self) -> None:
        catalog = self.commit_catalog()
        before = self.aliases(catalog)
        self.prompt()
        self.add("ledger.py")
        self.assertEqual(self.answer(domain="billing")["status"], "placed")
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
        ):
            node = store.nodes["billing"]
            shown = tuple(node["aliases"])
            kept = tuple(alias for alias in shown if alias != "ledger")
            edit = DomainEdit("billing", node["name"], "", kept, shown)
            store.change_domain(edit, store.current_catalog_version())
        self.assertEqual(self.asked(), "")
        self.assertIn("The user removed", self.answer(domain="billing")["next"])
        self.assertEqual(self.aliases(catalog), before)

    def test_a_failed_formatter_leaves_the_module_to_the_user(self) -> None:
        catalog = self.commit_catalog()
        self.on["MEMORY_CATALOG_FORMATTER"] = "no-such-formatter"
        self.prompt()
        self.add("ledger.py")
        answer = self.answer(domain="billing")
        self.assertEqual(answer["status"], "pending")
        self.assertNotIn("ledger", self.aliases(catalog))

    def test_a_failed_flag_keeps_the_catalog(self) -> None:
        catalog = self.commit_catalog()
        committed = catalog.read_text()
        self.prompt()
        self.add("ledger.py")
        self.assertIn('["ledger.py"]', self.asked())
        suggestion = {"domain": "billing", "new_domain": None, "reason": "Rates."}
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
        ):
            [(task,)] = store.db.execute("SELECT task FROM module_suggestions")
            write = store._write_suggestion

            def fail_when_placed(path, saved):
                if saved["state"] == "placed":
                    raise sqlite3.OperationalError
                write(path, saved)

            with (
                patch.object(store, "_write_suggestion", fail_when_placed),
                self.assertRaises(sqlite3.OperationalError),
            ):
                store.suggest_module(task, "ledger.py", suggestion, place=True)
            self.assertEqual(catalog.read_text(), committed)
            # A change of the user between the check and the save stays alone.
            check = store._placement_refusal

            def edit_after_check(*args):
                refusal = check(*args)
                catalog.write_text(committed + "\n")
                return refusal

            with patch.object(store, "_placement_refusal", edit_after_check):
                answer = store.suggest_module(task, "ledger.py", suggestion, place=True)
            self.assertEqual(answer["status"], "pending")
            self.assertEqual(catalog.read_text(), committed + "\n")

    def test_one_call_lists_the_files_once(self) -> None:
        catalog = self.commit_catalog()
        self.prompt()
        self.add("ledger.py")
        suggestion = {"domain": "billing", "new_domain": None, "reason": "Rates."}
        scan = "mem_construct.memory.application.store_modules.worktree_code_files"
        with (
            patch.dict("os.environ", {"MEMORY_CATALOG": str(catalog)}),
            closing(Store(self.main, self.base / "state", vectors=False)) as store,
            patch(scan, wraps=worktree_code_files) as files,
        ):
            answer = store.suggest_module("s1", "ledger.py", suggestion, place=True)
        self.assertEqual(answer["status"], "placed")
        self.assertEqual(files.call_count, 1)

    def test_only_the_names_that_an_agent_added_are_ignored(self) -> None:
        def books(*aliases: str) -> dict:
            return {"domains": [{"id": "books", "name": "Books", "aliases": aliases}]}

        placed = {("books", "ledger")}
        for current, committed, changed in (
            (["ledger"], [], False),
            (["ledger", "own"], [], True),
            # The user removed a committed name.
            ([], ["ledger"], True),
        ):
            with self.subTest(current=current, committed=committed):
                result = has_other_changes(books(*current), books(*committed), placed)
                self.assertEqual(result, changed)

    def test_a_catalog_with_too_few_domains_takes_no_module(self) -> None:
        catalog = self.commit_catalog()
        self.prompt()
        self.add("ledger.py", *(f"area{n}.py" for n in range(51)))
        self.assertIn("Too many modules", self.answer(domain="billing")["next"])
        self.assertNotIn("ledger", self.aliases(catalog))

    def test_a_catalog_outside_the_worktree_stays_unchanged(self) -> None:
        # The placement needs no other setting.
        self.on["MEMORY_DOMAIN_PROPOSALS"] = "off"
        catalog = self.catalog.read_text()
        self.prompt()
        self.add("ledger.py")
        self.assertIn('["ledger.py"]', self.asked())
        self.assertIn("not in this worktree", self.answer(domain="billing")["next"])
        self.assertEqual(self.catalog.read_text(), catalog)

    def test_only_files_that_the_task_added_count(self) -> None:
        self.add("scratch.py")
        git("-C", str(self.main), "add", "-N", "scratch.py")
        self.add("draft.py")
        self.prompt()
        # A pull brings the commit of another person.
        self.add("colleague.py")
        git("-C", str(self.main), "add", "colleague.py")
        other = {"GIT_COMMITTER_EMAIL": "other@example.com"}
        with patch.dict("os.environ", other):
            git("-C", str(self.main), "commit", "-q", "-m", "Pulled")
        self.assertEqual(self.asked(), "")
        self.add("staged.py", "own file.py")
        git("-C", str(self.main), "add", "staged.py")
        self.assertIn('["own file.py", "staged.py"]', self.asked())
        # A commit on a branch without the start commit counts too.
        git("-C", str(self.main), "checkout", "-q", "-b", "side", "linked")
        self.add("side.py")
        self.commit("Side")
        self.add("notes.txt")
        self.assertIn('["side.py"]', self.asked())

    def test_a_file_that_needs_no_request_starts_no_scan(self) -> None:
        self.prompt()
        self.add("ledger.py", "notes.txt")
        self.assertIn('["ledger.py"]', self.asked())
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            scan = "mem_construct.memory.application.store_modules.worktree_code_files"
            with patch(scan, side_effect=AssertionError):
                self.assertEqual(store.new_modules("s1"), [])

    def test_a_rewritten_commit_adds_no_module(self) -> None:
        self.prompt()
        self.add("ledger.py")
        git("-C", str(self.main), "add", "ledger.py")
        # The amended commit adds earlier.py again.
        git("-C", str(self.main), "commit", "-q", "--amend", "-m", "Amended")
        self.add("notes.txt")
        self.assertIn('["ledger.py"]', self.asked())

    def test_a_mailmap_does_not_hide_the_commits_of_the_user(self) -> None:
        (self.main / ".mailmap").write_text("T <t@example.org> <test@example.com>\n")
        self.prompt()
        self.add("ledger.py")
        self.commit("Ledger")
        self.assertIn('["ledger.py"]', self.asked())

    def test_a_missing_start_commit_keeps_the_uncommitted_modules(self) -> None:
        self.prompt()
        self.add("ledger.py")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            with store.db:
                store.db.execute("UPDATE task_heads SET head=?", ("0" * 40,))
        self.assertIn('["ledger.py"]', self.asked())

    def test_a_task_that_started_without_a_catalog_gets_no_request(self) -> None:
        catalog = self.catalog.read_text()
        self.catalog.unlink()
        self.add("scratch.py")
        self.prompt()
        self.catalog.write_text(catalog)
        self.assertEqual(self.asked(), "")

    def test_a_name_that_is_not_utf8_stops_no_prompt(self) -> None:
        name = b"? caf\xe9.py\0? ledger.py\0"
        fake = self.base / "bin/git"
        fake.parent.mkdir()
        # macOS refuses such a file name, so a fake Git lists it.
        real = shutil.which("git")
        fake.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            "if 'status' in sys.argv and '--porcelain=v2' in sys.argv:\n"
            f"    os.write(1, {name!r})\n    sys.exit()\n"
            f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n"
        )
        fake.chmod(0o755)
        env = {**self.on, "PATH": f"{fake.parent}:{self.on['PATH']}"}
        self.assertIn("Verified records", self.prompt(env=env))

    def test_a_later_stop_asks_about_the_remaining_modules(self) -> None:
        self.prompt()
        names = [f"module{number}.py" for number in range(MODULES_PER_REQUEST + 2)]
        self.add(*names)
        first, second = self.asked(), self.asked()
        self.assertEqual(sum(name in first for name in names), MODULES_PER_REQUEST)
        self.assertEqual(sum(name in second for name in names), 2)
        self.assertEqual(self.asked(), "")

    def test_the_request_joins_the_memory_decision(self) -> None:
        self.prompt()
        self.add("ledger.py")
        with closing(Store(self.main, self.base / "state", vectors=False)) as store:
            store.record_milestone("s1", "Validation", "Tests passed.", "passed")
        reason = self.asked()
        self.assertIn("Finish the memory decision", reason)
        self.assertIn("ledger.py", reason)

    def test_no_request_without_the_setting_or_without_enough_domains(self) -> None:
        self.prompt()
        self.add("ledger.py")
        off = {
            **self.on,
            "MEMORY_DOMAIN_PROPOSALS": "off",
            "MEMORY_PLACE_MODULES": "off",
        }
        self.assertEqual(self.asked(env=off), "")
        self.add(*(f"module{number}.py" for number in range(UNPLACED_MODULES_MAX)))
        self.assertEqual(self.asked(), "")
        for number in range(UNPLACED_MODULES_MAX):
            (self.main / f"module{number}.py").unlink()
        self.assertIn('["ledger.py"]', self.asked())

    def test_an_invalid_setting_uses_up_no_request(self) -> None:
        self.prompt()
        self.add("ledger.py")
        bad = {**self.on, "MEMORY_SUBMIT_REMINDER": "maybe"}
        self.assertIn("must be off or on", self.stop(env=bad).stderr)
        self.assertIn("ledger.py", self.asked())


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
            self.assertEqual(sorted(hooks), ["PostToolUse", "Stop", "UserPromptSubmit"])
            [prompt] = hooks["UserPromptSubmit"][0]["hooks"]
            [stop] = hooks["Stop"][0]["hooks"]
            [tool_group] = hooks["PostToolUse"]
            [push] = tool_group["hooks"]
            self.assertEqual(prompt["statusMessage"], HOOK_MARKER)
            self.assertNotIn("statusMessage", stop)
            self.assertEqual(push["statusMessage"], PUSH_MARKER)
            self.assertEqual(tool_group["matcher"], "Bash")
            self.assertNotIn("if", push)
            self.assertEqual(stop["command"], prompt["command"])
            self.assertEqual(push["command"], prompt["command"])
            self.assertTrue(stop["command"].endswith("mem_construct.cli hook" + args))
        antigravity = json.loads((self.main / ".agents/hooks.json").read_text())
        hook = antigravity["mem-construct"]
        self.assertEqual(sorted(hook), ["PostToolUse", "PreInvocation", "Stop"])
        self.assertEqual(hook["PreInvocation"], hook["Stop"])
        [handler] = hook["Stop"]
        self.assertEqual(
            hook["PostToolUse"], [{"matcher": "run_command", "hooks": [handler]}]
        )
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

        # An unknown event or a foreign PostToolUse entry is also refused and kept on uninstall.
        for foreign in (
            {
                "PreInvocation": [
                    {"command": "python -m mem_construct.cli hook --host antigravity"}
                ],
                "PreToolUse": [
                    {"matcher": "run_command", "hooks": [{"command": "echo other"}]}
                ],
            },
            {
                "PreInvocation": [
                    {"command": "python -m mem_construct.cli hook --host antigravity"}
                ],
                "PostToolUse": [
                    {"matcher": "run_command", "hooks": [{"command": "echo other"}]}
                ],
            },
        ):
            path.write_text(json.dumps({"mem-construct": foreign}))
            run = self.cli(self.main, "install", "--agent", "antigravity")
            self.assertEqual(run.returncode, 1)
            self.assertIn("has another mem-construct hook", run.stderr)
            self.cli(self.main, "uninstall", "--agent", "antigravity")
            self.assertEqual(json.loads(path.read_text()), {"mem-construct": foreign})

    def test_antigravity_upgrade_detects_legacy_hooks_and_installs_post_tool_use(self):
        path = self.main / ".agents/hooks.json"
        path.parent.mkdir()
        legacy = {
            "mem-construct": {
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": f"{sys.executable} -m mem_construct.cli hook --host antigravity",
                        "timeout": 15,
                    }
                ],
                "Stop": [
                    {
                        "type": "command",
                        "command": f"{sys.executable} -m mem_construct.cli hook --host antigravity",
                        "timeout": 15,
                    }
                ],
            }
        }
        path.write_text(json.dumps(legacy))
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(
            doctor["worktrees"][0]["hook_updates"],
            {"antigravity": "memc init --agent antigravity"},
        )
        run = self.cli(self.main, "init", "--agent", "antigravity")
        self.assertEqual(run.returncode, 0, run.stderr)
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertTrue(doctor["worktrees"][0]["antigravity"])
        self.assertEqual(doctor["worktrees"][0]["hook_updates"], {})

    def test_upgrade_replaces_legacy_stop_and_filtered_push_once(self):
        self.cli(self.main, "install", "--agent", "claude")
        path = self.main / ".claude/settings.local.json"
        original = json.loads(path.read_text())
        legacy = json.loads(path.read_text())
        hooks = legacy["hooks"]
        hooks["Stop"][0]["hooks"][0]["statusMessage"] = STOP_MARKER
        hooks["Stop"].append(hooks["Stop"][0])
        hooks["PostToolUse"][0]["hooks"][0]["if"] = "Bash(git push *)"
        path.write_text(json.dumps(legacy))
        for _ in range(2):
            run = self.cli(self.main, "install", "--agent", "claude")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(path.read_text()), original)

    def test_an_install_without_the_stop_hook_is_completed(self):
        self.cli(self.main, "install", "--agent", "claude")
        settings = self.main / ".claude/settings.local.json"
        doc = json.loads(settings.read_text())
        # An earlier version wrote only the prompt hook. A Stop hook of the user stays.
        user_stop = {
            "hooks": [{"type": "command", "command": "echo -m mem_construct.cli hook"}]
        }
        doc["hooks"]["Stop"] = [user_stop]
        settings.write_text(json.dumps(doc))
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertFalse(doctor["worktrees"][0]["claude"])

        run = self.cli(self.main, "install", "--agent", "claude")
        self.assertEqual(run.returncode, 0, run.stderr)
        stops = self.hooks(settings)["Stop"]
        self.assertEqual(stops[0], user_stop)
        self.assertNotIn("statusMessage", stops[1]["hooks"][0])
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

    def test_commit_and_stop_never_generate_a_summary(self):
        self.prompt()
        self.change()
        self.commit()
        store = self.review_store()
        store.record_summary_push("s1")
        for active in (False, True):
            run = self.stop(
                active=active, env={**self.on, "MEMORY_SUMMARY_ON_PUSH": "on"}
            )
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
            self.assertIsNone(store.summary_draft("s1"))
            self.assertIsNone(store.task_summary("s1"))

    def review_store(self):
        store = Store(self.main, self.base / "state", vectors=False)
        self.addCleanup(store.close)
        return store

    def recorded_review(self, turn: str = "turn-1"):
        run = self.stop(turn_id=turn)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((run.stdout, run.stderr), ("", ""))
        store = self.review_store()
        row = store.db.execute(
            "SELECT task FROM change_reviews WHERE source_task='s1'"
        ).fetchone()
        self.assertIsNotNone(row)
        return row[0]

    def test_refinement_updates_one_review_and_commit_and_push_keep_it_actionable(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        review = self.recorded_review()
        self.assertEqual(review, "s1")

        self.prompt(turn="refinement", text="Refine billing rounding.")
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.commit("Refine billing")
        self.assertEqual(self.recorded_review("refinement"), review)
        self.assertEqual(self.stop(turn_id="refinement").stdout, "")

        # An empty commit does not interrupt the agent.
        self.prompt(turn="commit", text="Record the release note.")
        git("-C", str(self.main), "commit", "-q", "--allow-empty", "-m", "Note")
        self.assertEqual(self.stop(turn_id="commit").stdout, "")
        self.prompt(turn="push", text="Push this commit.")
        remote = self.base / "remote.git"
        git("init", "-q", "--bare", str(remote))
        git("-C", str(self.main), "push", "-q", str(remote), "HEAD:refs/heads/main")
        self.assertEqual(self.stop(turn_id="push").stdout, "")
        self.assertEqual(store.latest_review_task("s1"), review)

    def test_changes_after_a_commit_refine_the_same_review(self) -> None:
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        original = self.recorded_review()
        self.prompt(turn="followup", text="Add shipping fees.")
        (self.main / "shipping.py").write_text("FEE = 3\n")
        self.commit("Shipping")
        self.assertEqual(self.recorded_review("followup"), original)
        [item] = store.task_list()
        self.assertEqual(item["id"], original)
        self.assertEqual(store.summary_evidence(original)["covered_turn"], "followup")

    def test_push_drafts_the_current_review_before_stop(self):
        store = self.review_store()
        self.prompt()
        self.change()
        self.commit()
        original = self.recorded_review()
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
        self.assertIn(
            "started a summary draft", json.loads(run.stdout)["systemMessage"]
        )
        followup = store.latest_review_task("s1")
        self.assertEqual(followup, original)
        self.assertEqual(store.summary_evidence(followup)["covered_turn"], "followup")
        self.assertIsNotNone(store.summary_draft(followup))
        deadline = time.monotonic() + 30
        while store.task_summary(followup) is None:
            self.assertLess(time.monotonic(), deadline, store.summary_draft(followup))
            time.sleep(0.2)
        self.assertEqual(store.task_summary(followup)["title"], SUMMARY["title"])
        self.assertIsNone(store.pushed_review("s1"))

    def test_antigravity_push_drafts_summary_with_transcript(self):
        store = self.review_store()
        (self.main / ".agents").mkdir()
        transcript = self.base / "agy-transcript.jsonl"
        transcript.write_text(
            "\n".join(
                json.dumps(entry)
                for entry in (
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nRound billing to cents.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal\n</ADDITIONAL_METADATA>",
                    },
                    {"type": "SYSTEM_MESSAGE", "content": "Hidden system prompt"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "thinking": "Secret chain of thought",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "make test"},
                            }
                        ],
                    },
                    {
                        "type": "GENERIC",
                        "content": "Created At: 2026-12-18T10:00:00Z\nCompleted At: 2026-12-18T10:00:05Z\n12 passed",
                    },
                    {"type": "PLANNER_RESPONSE", "content": "Done. Tests pass."},
                )
            )
        )
        remote = self.base / "remote.git"
        git("init", "-q", "--bare", str(remote))
        git("-C", str(self.main), "remote", "add", "origin", str(remote))
        git("-C", str(self.main), "push", "-q", "-u", "origin", "HEAD")
        log = self.base / "agy-log.jsonl"
        codex = self.base / "codex"
        candidate = {
            "text": "Round billing amounts to cents.",
            "evidence": "12 passed",
            "example": "1.005 -> 1.01",
            "kind": "rule",
        }
        codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = sys.stdin.read()\n"
            f"with open({str(log)!r}, 'a') as f:\n"
            "    f.write(json.dumps(prompt) + '\\n')\n"
            "with open(args[args.index('--output-schema') + 1]) as s:\n"
            "    props = json.load(s)['properties']\n"
            "answer = args[args.index('--output-last-message') + 1]\n"
            "with open(answer, 'w') as out:\n"
            f"    out.write(json.dumps({SUMMARY!r} if 'title' in props else {candidate!r}))\n"
        )
        codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
        env = {
            **self.on,
            "MEMORY_SUMMARY_ON_PUSH": "on",
            "MEMORY_JUDGE_CODEX": str(codex),
        }

        self.antigravity(
            "PreInvocation",
            env=env,
            invocationNum=0,
            initialNumSteps=0,
            transcriptPath=str(transcript),
            lastUserInput="Round billing to cents.",
        )
        self.change()
        self.commit("Billing rounding")
        git("-C", str(self.main), "push", "-q", "origin", "HEAD")

        # Non-run_command or failed run_command starts no draft.
        for extra in (
            {
                "stepIdx": 1,
                "toolCall": {"id": "call-read", "name": "read_file", "args": {}},
            },
            {
                "stepIdx": 2,
                "toolCall": {
                    "id": "call-fail",
                    "name": "run_command",
                    "args": {"CommandLine": "git push origin HEAD"},
                },
                "error": "exit status 1",
            },
        ):
            self.assertEqual(self.antigravity("PostToolUse", env=env, **extra), {})
            self.assertIsNone(store.summary_draft("c1"))

        reply = self.antigravity(
            "PostToolUse",
            env=env,
            stepIdx=3,
            toolCall={
                "id": "call-push",
                "name": "run_command",
                "args": {"CommandLine": "git push origin HEAD"},
            },
        )
        self.assertEqual(reply, {})
        deadline = time.monotonic() + 30
        while store.task_summary("c1") is None:
            self.assertLess(time.monotonic(), deadline, store.summary_draft("c1"))
            time.sleep(0.2)
        self.assertEqual(store.task_summary("c1")["title"], SUMMARY["title"])
        prompts = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(prompts), 2)
        prompt_sent = prompts[0]
        self.assertIn("USER: Round billing to cents.", prompt_sent)
        self.assertIn("ASSISTANT: Done. Tests pass.", prompt_sent)
        self.assertIn("TOOL: [tool result] 12 passed", prompt_sent)
        self.assertNotIn("Hidden system prompt", prompt_sent)
        self.assertNotIn("Secret chain of thought", prompt_sent)
        self.assertEqual(store.one("SELECT count(*) AS n FROM push_candidates")["n"], 1)
        # A duplicate delivery of the same PostToolUse event does not trigger another judge run.
        self.assertEqual(
            self.antigravity(
                "PostToolUse",
                env=env,
                stepIdx=3,
                toolCall={
                    "id": "call-push",
                    "name": "run_command",
                    "args": {"CommandLine": "git push origin HEAD"},
                },
            ),
            {},
        )
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_edit_and_commit_in_one_turn_opens_a_review(self):
        self.prompt()
        self.change()
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-qm", "New billing change")

        review = self.recorded_review()
        store = self.review_store()
        self.assertEqual(store.latest_review_task("s1"), review)

    def test_changes_wait_for_the_turn_that_commits_them(self):
        self.prompt()
        self.change()
        self.assertEqual(self.stop().stdout, "")
        self.prompt(turn="edit", text="Round to three places.")
        (self.main / "billing.py").write_text("ROUND = 3\n")
        self.assertEqual(self.stop(turn_id="edit").stdout, "")

        self.prompt(turn="commit", text="Commit this change.")
        self.commit()
        self.assertEqual(self.recorded_review("commit"), "s1")
        self.assertEqual(self.stop(turn_id="commit").stdout, "")

    def test_commit_of_a_preexisting_worktree_change_opens_no_review(self):
        self.change()
        self.prompt()
        git("-C", str(self.main), "add", "-A")
        git("-C", str(self.main), "commit", "-qm", "Commit earlier work")
        self.assertEqual(self.stop().stdout, "")
        self.assertIsNone(
            self.review_store().db.execute("SELECT task FROM change_reviews").fetchone()
        )

    def test_an_older_store_gets_the_summary_revision_column(self):
        self.prompt()
        db = self.folder / "store.sqlite3"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE review_turns DROP COLUMN summary_revision")
        self.change()
        self.commit()
        # Opening the store restores the column.
        self.assertEqual(self.recorded_review(), "s1")
        with closing(sqlite3.connect(db)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(review_turns)")
            }
        self.assertIn("summary_revision", columns)

    def test_agents_have_no_verdict_tool(self):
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
            "MEMORY_DOMAIN_PROPOSALS": "off",
            "MEMORY_PLACE_MODULES": "off",
        }

    def end(self, session: str = "s1", cwd=None) -> str:
        """End a turn with each stop request off, and return the hook output."""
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

    def test_the_stop_hook_labels_with_each_request_off(self):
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
