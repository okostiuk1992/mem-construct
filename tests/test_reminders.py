"""The command link, the Git reminder hooks, and the remind command, through the CLI."""

import json
import os
import subprocess
import stat
import sys
import time
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_repository_install import RepositoryFixture, git
from test_task_tools import SUMMARY

from mem_construct.memory.interface.review import reminder
from mem_construct.workspace.infrastructure.project import commits_since
from mem_construct.workspace.infrastructure.settings import apply_settings
from mem_construct.memory.application.store import Store


class ReminderTests(RepositoryFixture):
    def setUp(self):
        super().setUp()
        self.env["HOME"] = str(self.base / "home")
        self.link = self.base / "home/.local/bin/mem-construct"
        self.hooks = self.main / ".git/hooks"

    def store(self) -> Store:
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            apply_settings(self.main)
            return Store(self.main)

    def test_link_command(self):
        run = self.cli(self.main, "install", "--link-command")
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        script = Path(sys.executable).parent / "mem-construct"
        new_link = self.link.with_name("memc")
        self.assertEqual((result["linked"], result["on_path"]), (True, False))
        self.assertEqual(Path(os.readlink(self.link)), script)
        self.assertEqual(Path(os.readlink(new_link)), script.with_name("memc"))
        self.assertEqual(self.cli(self.main, "install", "--link-command").returncode, 0)

        self.cli(self.main, "uninstall", "--link-command")
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(new_link.is_symlink())
        self.link.write_text("#!/bin/sh\n")
        run = self.cli(self.main, "install", "--link-command")
        self.assertEqual(run.returncode, 1)
        self.assertIn("is not a link to this mem-construct command", run.stderr)
        # The refusal comes before the first write, so the other link stays absent.
        self.assertFalse(new_link.is_symlink())
        self.cli(self.main, "uninstall", "--link-command")
        self.assertEqual(self.link.read_text(), "#!/bin/sh\n")

        # A link of another install blocks install, and uninstall keeps it.
        self.link.unlink()
        other = self.base / "other-venv/bin/mem-construct"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\n")
        self.link.symlink_to(other)
        run = self.cli(self.main, "install", "--link-command")
        self.assertEqual(run.returncode, 1)
        self.assertIn("links to another install", run.stderr)
        self.cli(self.main, "uninstall", "--link-command")
        self.assertEqual(Path(os.readlink(self.link)), other)

    def test_git_hooks_are_owned_and_executable(self):
        foreign = self.hooks / "post-merge"
        foreign.write_text("#!/bin/sh\necho team\n")
        run = self.cli(self.main, "install", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("post-merge exists", run.stderr)
        self.assertFalse((self.hooks / "post-checkout").exists())
        self.assertFalse((self.main / ".codex").exists())

        foreign.unlink()
        run = self.cli(self.linked, "install", "--git-hooks")
        self.assertEqual(run.returncode, 0, run.stderr)
        for name in ("post-merge", "post-checkout", "pre-push"):
            hook = self.hooks / name
            self.assertIn("mem-construct reminder hook", hook.read_text())
            self.assertTrue(os.access(hook, os.X_OK))
        self.cli(self.main, "uninstall", "--git-hooks")
        self.assertFalse((self.hooks / "post-merge").exists())
        self.assertFalse((self.hooks / "pre-push").exists())

    def test_install_adds_the_git_hooks_by_default(self):
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            [Path(p).name for p in json.loads(run.stdout)["git_hooks"]],
            ["post-merge", "post-checkout", "pre-push"],
        )
        self.assertIn(
            "mem-construct reminder hook", (self.hooks / "pre-push").read_text()
        )

        # uninstall removes them by default, and --no-git-hooks keeps them.
        self.cli(self.main, "uninstall", "--no-git-hooks")
        self.assertTrue((self.hooks / "pre-push").exists())
        self.cli(self.main, "uninstall")
        self.assertFalse((self.hooks / "pre-push").exists())

        run = self.cli(self.main, "install", "--no-git-hooks")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("git_hooks", json.loads(run.stdout))
        self.assertFalse((self.hooks / "pre-push").exists())

    def test_a_team_hook_refuses_the_default_and_names_the_way_out(self):
        team = self.hooks / "pre-push"
        team.write_text("#!/bin/sh\nmake lint\n")
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 1)
        self.assertIn("pre-push exists", run.stderr)
        self.assertIn("--no-git-hooks", run.stderr)
        self.assertFalse((self.main / ".codex").exists())

        run = self.cli(self.main, "install", "--no-git-hooks")
        self.assertEqual(run.returncode, 0, run.stderr)
        # uninstall keeps a hook that install did not write.
        self.assertEqual(self.cli(self.main, "uninstall").returncode, 0)
        self.assertEqual(team.read_text(), "#!/bin/sh\nmake lint\n")

    def test_hooks_path_inside_the_worktree_is_refused(self):
        git("-C", str(self.main), "config", "core.hooksPath", ".githooks")
        run = self.cli(self.main, "install", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("core.hooksPath points to", run.stderr)
        self.assertIn("--no-git-hooks", run.stderr)

        # Install never writes there, so uninstall has nothing to remove there.
        self.assertEqual(self.cli(self.main, "install", "--no-git-hooks").returncode, 0)
        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["git_hooks"], [])
        self.assertFalse((self.main / ".codex/hooks.json").exists())

    def test_link_of_another_install_and_a_blocked_folder(self):
        other = self.base / "other/bin/mem-construct"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\n")
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(other)
        run = self.cli(self.main, "install", "--link-command", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("links to another install", run.stderr)
        self.assertFalse((self.hooks / "post-merge").exists())
        self.assertFalse((self.main / ".codex").exists())
        self.cli(self.main, "uninstall", "--link-command")
        self.assertEqual(Path(os.readlink(self.link)), other)

        self.link.unlink()
        self.link.parent.rmdir()
        self.link.parent.write_text("")
        run = self.cli(self.main, "install", "--link-command", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("is not a folder", run.stderr)
        self.assertFalse((self.hooks / "post-merge").exists())

    def test_shared_hooks_folder_is_refused(self):
        shared = self.base / "githooks"
        git("-C", str(self.main), "config", "core.hooksPath", str(shared))
        run = self.cli(self.main, "install", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("core.hooksPath points to", run.stderr)
        self.assertFalse(shared.exists())

    def test_remind_creates_no_store(self):
        state = self.base / "other-state"
        run = self.cli(
            self.main, "remind", env={**self.env, "MEMORY_STATE": str(state)}
        )
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertFalse(state.exists())

    def test_many_checks_need_one_count_for_each_commit(self):
        store = self.store()
        store.start("t", "Fix the ledger.")
        for number in range(30):
            memory = store.submit("t", f"Rule {number}.", "Seen.", ["unknown"])["id"]
            store.edit(memory, "verify", "Checked.")
            store.save_check(memory, [sys.executable, "-c", "pass"])
        store.db.execute("UPDATE checks SET revision='0123' WHERE memory % 2 = 0")
        store.db.commit()
        with patch(
            "mem_construct.memory.application.store_records.commits_since",
            wraps=commits_since,
        ) as calls:
            self.assertEqual(len(store.stale_checks()), 15)
        self.assertEqual(calls.call_count, 1)
        # An agent runs an old check when it needs the memory, so the user gets no reminder.
        self.assertEqual(reminder(store), "")

    def test_remind_lists_what_waits(self):
        self.assertEqual(self.cli(self.main, "remind").stdout, "")
        (self.main / "pkg").mkdir()
        (self.main / "pkg/ledger.py").write_text("")
        git("-C", str(self.main), "add", ".")
        self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(self.catalog)
        )
        store = self.store()
        store.start("t", "Fix the ledger.")
        old = store.submit("t", "Old rule.", "Seen.", ["billing"])["id"]
        store.edit(old, "verify", "Checked.")
        store.save_check(old, [sys.executable, "-c", "pass"])
        store.db.execute("UPDATE checks SET revision='0123456789abcdef'")
        store.db.commit()
        store.submit("t", "New rule.", "Seen.", ["billing"])
        line = self.cli(self.main, "remind").stdout
        self.assertTrue(line.startswith("mem-construct: 1 candidates to review"), line)
        self.assertIn("modules without a domain: pkg/ledger.py", line)
        self.assertNotIn("saved checks", line)
        self.assertEqual(line.count("\n"), 1)

    def test_hook_runs_on_a_branch_change_and_never_fails_it(self):
        self.cli(self.main, "install", "--git-hooks")
        store = self.store()
        store.start("t", "Fix the ledger.")
        store.submit("t", "New rule.", "Seen.", ["unknown"])
        change = subprocess.run(
            ["git", "-C", str(self.main), "checkout", "-q", "-b", "other"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(change.returncode, 0, change.stderr)
        self.assertIn("1 candidates to review", change.stdout + change.stderr)

        # A store that cannot open prints a note, and Git still succeeds.
        (self.folder / "settings.json").write_text("{broken")
        change = subprocess.run(
            ["git", "-C", str(self.main), "checkout", "-q", "-b", "third"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(change.returncode, 0, change.stderr)
        self.assertIn("no reminder", change.stderr)

    def test_hook_reminds_before_a_push_and_never_blocks_it(self):
        remote = self.base / "remote.git"
        git("init", "-q", "--bare", str(remote))
        self.cli(self.main, "install", "--git-hooks")
        store = self.store()
        store.start("t", "Fix the ledger.")
        store.submit("t", "New rule.", "Seen.", ["unknown"])
        push = subprocess.run(
            ["git", "-C", str(self.main), "push", "-q", str(remote), "HEAD:main"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(push.returncode, 0, push.stderr)
        self.assertIn("1 candidates to review", push.stdout + push.stderr)
        heads = [
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", ref],
                capture_output=True,
                text=True,
            ).stdout
            for repo, ref in ((remote, "main"), (self.main, "HEAD"))
        ]
        self.assertEqual(heads[0], heads[1])


class PushHookTests(RepositoryFixture):
    """The PostToolUse hook shows the reminder to the user after an agent push."""

    def setUp(self):
        super().setUp()
        self.cli(self.main, "install", "--agent", "all")

    def tool(
        self, command, host="codex", tool="Bash", cwd=None, env=None, response=None
    ):
        # The fields that both agents send to a PostToolUse hook.
        request = {
            "session_id": "s1",
            "turn_id": "turn-1",
            "transcript_path": None,
            "cwd": str(cwd or self.main),
            "hook_event_name": "PostToolUse",
            "tool_name": tool,
            "tool_use_id": "call-1",
            "tool_input": {"command": command},
            "tool_response": response or {"stdout": "", "stderr": ""},
        }
        args = ("--host", "claude") if host == "claude" else ()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.main), **(env or {})}
        return self.cli(
            cwd or self.main, "hook", *args, stdin=json.dumps(request), env=env
        )

    def wait_for_review(self):
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            apply_settings(self.main)
            store = Store(self.main)
        store.start("t", "Fix the ledger.")
        store.submit("t", "New rule.", "Seen.", ["unknown"])

    def test_a_push_shows_the_reminder_to_the_user(self):
        self.wait_for_review()
        for host in ("codex", "claude"):
            for command in (
                "git push",
                "git -C ../main push -q origin HEAD:main",
                "make test && /usr/bin/git push --force-with-lease",
                "GIT_TRACE=1 git push",
                "make test\ngit push",
                "make;git push",
                "(cd ../main && git push)",
                "git commit -q -F - <<'EOF'\nFix the ledger.\nEOF\ngit push -q",
            ):
                run = self.tool(command, host=host)
                self.assertEqual(run.returncode, 0, run.stderr)
                reply = json.loads(run.stdout)
                self.assertEqual(list(reply), ["systemMessage"])
                self.assertIn("1 candidates to review", reply["systemMessage"])

    def test_a_push_starts_a_summary_draft_unless_off(self):
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            apply_settings(self.main)
            store = Store(self.main, vectors=False)
        self.addCleanup(store.close)
        # The model answers only after the test reads the running draft.
        answered = self.base / "answered"
        codex = self.base / "codex"
        codex.write_text(
            FAKE_CODEX.format(
                python=sys.executable, log=str(self.base / "log.json")
            ).replace(
                "args = sys.argv[1:]",
                "import time\nargs = sys.argv[1:]\n"
                "end = time.monotonic() + 60\n"
                f"while not os.path.exists({str(answered)!r}) and time.monotonic() < end:\n"
                "    time.sleep(0.05)",
            )
        )
        codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
        env = {
            "MEMORY_JUDGE_CODEX": str(codex),
            "FAKE_CODEX_ANSWER": json.dumps(SUMMARY),
        }

        # The setting is on by default. The fixture turns it off for other tests.
        del self.env["MEMORY_SUMMARY_ON_PUSH"]
        run = self.tool("git push", env=env)
        self.assertEqual((run.returncode, run.stdout), (0, ""), run.stderr)

        store.start("s1", "Fix the refund export.")
        run = self.tool("git push", env=env | {"MEMORY_SUMMARY_ON_PUSH": "off"})
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIsNone(store.summary_draft("s1"))

        active = store.claim_summary_draft("s1")
        for command in ("git push --dry-run", "git push -n origin main", "git status"):
            self.assertEqual(self.tool(command, env=env).stdout, "")
        for response in (
            {"exit_code": 1},
            {"metadata": {"exit_code": 1}},
            {"interrupted": True},
            {"stderr": "error: failed to push some refs"},
            '{"metadata":{"exit_code":1}}',
            "Process exited with code 1",
        ):
            self.assertEqual(
                self.tool("git push", env=env, response=response).stdout, ""
            )
        self.assertEqual(store.summary_draft("s1")["started"], active)

        run = self.tool("git push", host="claude", env=env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(
            "started a summary draft", json.loads(run.stdout)["systemMessage"]
        )
        self.assertIsNone(store.pushed_review("s1"))
        started = store.summary_draft("s1")["started"]
        self.assertNotEqual(started, active)
        self.assertEqual(self.tool("git push", host="claude", env=env).stdout, "")
        self.assertEqual(store.summary_draft("s1")["started"], started)
        store.fail_summary_draft("s1", active, "Late failure.")
        answered.touch()
        deadline = time.monotonic() + 30
        while store.task_summary("s1") is None:
            self.assertLess(time.monotonic(), deadline, store.summary_draft("s1"))
            time.sleep(0.2)
        self.assertEqual(store.task_summary("s1")["title"], SUMMARY["title"])
        self.assertEqual(store.task_item("s1")["automatic_summary"]["run"], started)

    def test_other_commands_and_tools_get_no_reply(self):
        self.wait_for_review()
        for command in (
            "git status",
            "git commit -m 'push the fix'",
            "echo git push",
            "git push --dry-run && git status",
            "true || git push",
            "cat <<'EOF'\ngit push\nEOF",
            "git -C .. push",
            "cd .. && git push",
            "git log; echo push",
            "unclosed 'quote",
            "echo 'one\ngit push'",
            "git commit -m 'Fix.\ngit push later'",
        ):
            run = self.tool(command)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        run = self.tool("git push", tool="apply_patch")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))

    def test_a_push_without_waiting_work_or_store_gets_no_reply(self):
        run = self.tool("git push")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        state = self.base / "other-state"
        request = {
            "cwd": str(self.main),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "git push"},
        }
        run = self.cli(
            self.main,
            "hook",
            stdin=json.dumps(request),
            env={**self.env, "MEMORY_STATE": str(state)},
        )
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertFalse(state.exists())

    def test_an_invalid_request_never_fails(self):
        for request in (
            {"hook_event_name": "PostToolUse", "tool_name": "Bash"},
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(self.main),
                "tool_name": "Bash",
                "tool_input": {"command": ["git", "push"]},
            },
        ):
            run = self.cli(self.main, "hook", stdin=json.dumps(request))
            self.assertEqual((run.returncode, run.stdout), (0, ""))
            self.assertTrue(run.stderr)
