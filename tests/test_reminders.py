"""The command link, the Git reminder hooks, and the remind command, through the CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from test_repository_install import RepositoryFixture, git

from mem_construct.review import reminder
from mem_construct.store import Store, apply_settings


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
        for name in ("post-merge", "post-checkout"):
            hook = self.hooks / name
            self.assertIn("mem-construct reminder hook", hook.read_text())
            self.assertTrue(os.access(hook, os.X_OK))
        self.cli(self.main, "uninstall", "--git-hooks")
        self.assertFalse((self.hooks / "post-merge").exists())

    def test_hooks_path_inside_the_worktree_is_refused(self):
        git("-C", str(self.main), "config", "core.hooksPath", ".githooks")
        run = self.cli(self.main, "install", "--git-hooks")
        self.assertEqual(run.returncode, 1)
        self.assertIn("core.hooksPath points to", run.stderr)

    def test_link_command_removes_the_retired_link_of_this_install(self):
        folder = self.link.parent
        folder.mkdir(parents=True)
        retired = folder / "project-memory"
        # An earlier version linked this name. Its script is gone from the venv.
        retired.symlink_to(Path(sys.executable).parent / "project-memory")
        run = self.cli(self.main, "install", "--link-command")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["removed_links"], [str(retired)])
        self.assertFalse(retired.is_symlink())
        # A retired link of another installation stays.
        other = self.base / "other-venv/bin/project-memory"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\n")
        retired.symlink_to(other)
        run = self.cli(self.main, "install", "--link-command")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("removed_links", json.loads(run.stdout))
        self.assertEqual(Path(os.readlink(retired)), other)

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

    def test_many_checks_need_one_git_call(self):
        store = self.store()
        store.start("t", "Fix the ledger.")
        for number in range(30):
            memory = store.submit("t", f"Rule {number}.", "Seen.", ["unknown"])["id"]
            store.edit(memory, "verify", "Checked.")
            store.save_check(memory, [sys.executable, "-c", "pass"])
        store.db.execute("UPDATE checks SET revision='0123' WHERE memory % 2 = 0")
        store.db.commit()
        with patch("subprocess.run", wraps=subprocess.run) as calls:
            with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
                line = reminder(Store(self.main))
        self.assertIn("15 saved checks ran 20+ commits ago", line)
        self.assertEqual(sum("rev-list" in c.args[0] for c in calls.call_args_list), 1)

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
        self.assertIn("1 saved checks ran 20+ commits ago", line)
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
