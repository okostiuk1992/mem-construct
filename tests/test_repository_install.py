"""Repository settings, the install of every worktree, and the draft catalog, through the CLI."""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import tomlkit
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_hybrid import HAS_VECTORS, FakeWorker

from mem_construct.agents.infrastructure.install import (
    cli_command,
    install_repository,
    refresh_apolo_roles,
    write_or_restore,
)
from mem_construct.classification.domain.catalog import (
    background_scoped_records,
    broad_domains,
    crowded_domains,
    catalog_overlaps,
)
from mem_construct.classification.infrastructure.catalog_files import (
    format_catalog,
    read_catalog,
)
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import store_folder
from mem_construct.workspace.infrastructure.settings import (
    FIXED_SETTINGS,
    PROFILES,
    SETTINGS_FILE,
    apply_settings,
    read_settings,
    change_reviews_setting,
    settings_text,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.interface.review import reminder

SAVED_DEFAULT = {"MEMORY_SUBMIT_REMINDER": "on", "MEMORY_AGENT_VERDICTS": "on"}
CATALOG = {"version": 1, "domains": [{"id": "billing", "name": "Billing"}]}


def git(*args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
    )


def mcp_calls(project, env, calls):
    """Call MCP tools of the server of a project. Return (is_error, text) for each call."""

    async def exercise():
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mem_construct.cli", "--project", str(project), "mcp"],
            env=env,
        )
        async with stdio_client(server) as streams, ClientSession(*streams) as client:
            await client.initialize()
            replies = []
            for name, args in calls:
                reply = await client.call_tool(name, args)
                replies.append((reply.isError, reply.content[0].text))
            return replies

    return asyncio.run(exercise())


class RepositoryFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.main = self.base / "main"
        git("init", "-q", str(self.main))
        git("-C", str(self.main), "commit", "-q", "--allow-empty", "-m", "Start")
        self.linked = self.base / "linked"
        git("-C", str(self.main), "worktree", "add", "-q", str(self.linked))
        self.catalog = self.base / "domains.json"
        self.catalog.write_text(json.dumps(CATALOG))
        # Only the settings of this test reach the CLI.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MEMORY_")}
        self.env["MEMORY_STATE"] = str(self.base / "state")
        # A push must not start a real Codex. The push hook test turns this on.
        self.env["MEMORY_SUMMARY_ON_PUSH"] = "off"
        # The frozen configuration needs the worker, so install checks that it answers.
        self.worker = FakeWorker(self.base / "w.sock")
        self.addCleanup(self.worker.close)
        self.env["MEMORY_SOCKET"] = str(self.base / "w.sock")
        # Keep the global Git ignore file of this machine out of the ignore checks.
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.env["XDG_CONFIG_HOME"] = str(self.base / "xdg")
        self.folder = store_folder(self.main, self.base / "state")

    def cli(self, cwd: Path, *args: str, stdin: str | None = None, env=None):
        return subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", "--project", str(cwd), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=env or self.env,
        )

    def codex_files(self, root: Path) -> dict[str, str]:
        folder = root / ".codex"
        return {p.name: p.read_text() for p in sorted(folder.glob("*"))}


class RepositoryInstallTests(RepositoryFixture):
    def test_apolo_refresh_follows_registration_changes(self) -> None:
        harness = self.base / "trusted harness"
        script = harness / "scripts/refresh_memory.py"
        script.parent.mkdir(parents=True)
        script.write_text(
            "import sys\nfrom pathlib import Path\n"
            "assert sys.flags.isolated and sys.dont_write_bytecode\n"
            "root = Path(sys.argv[1])\n"
            "with (root / 'refresh').open('a') as f:\n"
            "    f.write('on ' if (root / '.mcp.json').exists() else 'off ')\n"
        )
        self.env["APOLO_HARNESS_PATH"] = str(harness)
        for root in (self.main, self.linked):
            (root / "AGENTS.md").write_text("<!-- apolo-agent-harness:start -->")
        (self.linked / "AGENTS.md").rename(self.linked / "AGENTS.override.md")
        for op in ("install", "uninstall"):
            run = self.cli(
                self.main, op, "--agent", "claude", "--all-worktrees", "--no-git-hooks"
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            json.loads(run.stdout)
        for root in (self.main, self.linked):
            self.assertEqual((root / "refresh").read_text(), "on off ")
        (self.linked / ".apolo-agent-harness-ignore").touch()
        run = self.cli(self.linked, "install", "--no-git-hooks")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.linked / "refresh").read_text(), "on off ")

    def test_apolo_refresh_skips_inactive_guides_and_reports_timeouts(self) -> None:
        harness = self.base / "trusted"
        script = harness / "scripts/refresh_memory.py"
        script.parent.mkdir(parents=True)
        script.touch()
        guide = self.main / "AGENTS.md"
        override = self.main / "AGENTS.override.md"
        guide.write_text("<!-- apolo-agent-harness:start -->")
        override.write_text("Local guidance")
        with (
            patch.dict(os.environ, APOLO_HARNESS_PATH=str(harness)),
            patch(
                "mem_construct.agents.infrastructure.install.worktrees",
                return_value=[self.main],
            ),
            patch(
                "subprocess.run", side_effect=subprocess.TimeoutExpired("refresh", 30)
            ) as run,
        ):
            self.assertEqual(refresh_apolo_roles(self.main), [])
            override.unlink()
            override.symlink_to(guide)
            self.assertEqual(refresh_apolo_roles(self.main), [])
            run.assert_not_called()
            override.unlink()
            self.assertIn("30 seconds", refresh_apolo_roles(self.main)[0])

    def test_apolo_refresh_failure_preserves_the_agent_change(self) -> None:
        harness = self.base / "trusted"
        script = harness / "scripts/refresh_memory.py"
        script.parent.mkdir(parents=True)
        script.write_text("raise SystemExit(7)\n")
        self.env["APOLO_HARNESS_PATH"] = str(harness)
        (self.main / "AGENTS.md").write_text("<!-- apolo-agent-harness:start -->")
        for op in ("install", "uninstall"):
            run = self.cli(self.main, op, "--agent", "claude", "--no-git-hooks")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual((self.main / ".mcp.json").exists(), op == "install")
            self.assertIn("role refresh failed", run.stdout)
            self.assertIn("exit code 7", run.stdout)

    def test_apolo_refresh_does_not_run_repository_code(self) -> None:
        self.env["APOLO_HARNESS_PATH"] = str(self.main)
        script = self.main / "scripts/refresh_memory.py"
        script.parent.mkdir()
        script.write_text("from pathlib import Path\nPath('ran').touch()\n")
        for connected in (False, True):
            if connected:
                for root in (self.main, self.linked):
                    (root / "AGENTS.md").write_text(
                        "<!-- apolo-agent-harness:start -->"
                    )
            run = self.cli(self.main, "install", "--all-worktrees", "--no-git-hooks")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual("role refresh failed" in run.stdout, connected)
            self.assertEqual("outside all project worktrees" in run.stdout, connected)
            self.assertFalse((self.main / "ran").exists())
            self.assertIn(
                "mem-construct", (self.main / ".codex/config.toml").read_text()
            )

    def test_init_without_worker_shares_only_the_local_store(self) -> None:
        self.env["MEMORY_SOCKET"] = str(self.base / "offline.sock")
        for root in (self.main, self.linked):
            run = self.cli(root, "init")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(Path(json.loads(run.stdout)["store"]), self.folder)
            self.assertEqual(self.codex_files(root), {})
        self.assertTrue((self.folder / "store.sqlite3").is_file())
        self.assertEqual(
            json.loads((self.folder / "project.json").read_text())["root"],
            str(self.main.resolve()),
        )
        self.assertFalse((self.main / ".git/hooks/pre-push").exists())

    def test_init_connects_only_the_requested_agent_and_worktree(self) -> None:
        for _ in range(2):
            run = self.cli(self.linked, "init", "--agent", "codex")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(
                json.loads(run.stdout)["worktrees"][0]["agents"], ["codex"]
            )
        self.assertEqual(self.codex_files(self.main), {})
        self.assertIn("mem_construct.cli", self.codex_files(self.linked)["config.toml"])
        self.assertFalse((self.linked / ".mcp.json").exists())
        self.assertFalse((self.main / ".git/hooks/pre-push").exists())

    def codex_warnings(self, cwd: Path, *args: str) -> list[str]:
        run = self.cli(cwd, *args)
        self.assertEqual(run.returncode, 0, run.stderr)
        return [
            text
            for text in json.loads(run.stdout).get("warnings", [])
            if "In a linked worktree, Codex" in text
        ]

    def test_codex_hooks_only_in_a_linked_worktree_give_a_warning(self) -> None:
        for args in (("init", "--agent", "codex"), ("install",), ("doctor",)):
            with self.subTest(args=args):
                [warning] = self.codex_warnings(self.linked, *args)
                self.assertIn(f"no memory hooks in {self.linked.resolve()}.", warning)
        self.assertEqual(self.codex_files(self.main), {})

        # The command in the warning ends it.
        command = shlex.split(warning.split("`")[1])
        run = subprocess.run(command, capture_output=True, text=True, env=self.env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("hooks.json", self.codex_files(self.main))
        self.assertEqual(self.codex_warnings(self.linked, "doctor"), [])

        # A removal from the main checkout stops the hooks of the worktree again.
        self.assertEqual(len(self.codex_warnings(self.main, "uninstall")), 1)
        run = self.cli(self.main, "uninstall")
        self.assertIn(
            f"`{cli_command()} uninstall --agent codex --no-git-hooks`", run.stdout
        )
        self.assertEqual(self.codex_warnings(self.linked, "uninstall"), [])

    def test_no_codex_warning_when_the_worktree_hooks_can_run(self) -> None:
        self.assertEqual(len(self.codex_warnings(self.linked, "install")), 1)
        # Claude Code runs the hooks of the worktree.
        self.assertEqual(
            self.codex_warnings(self.linked, "init", "--agent", "claude"), []
        )
        self.assertEqual(self.codex_warnings(self.main, "install"), [])
        # One unreadable file does not hide the hook in the other file.
        config = self.main / ".codex/config.toml"
        config.write_text("[broken")
        self.assertEqual(self.codex_warnings(self.linked, "install"), [])

        # The main checkout can hold its hooks in config.toml.
        hooks = self.main / ".codex/hooks.json"
        [hook] = json.loads(hooks.read_text())["hooks"]["UserPromptSubmit"][0]["hooks"]
        hooks.unlink()
        self.assertEqual(len(self.codex_warnings(self.linked, "install")), 1)
        config.write_text(
            tomlkit.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [hook]}]}})
        )
        self.assertEqual(self.codex_warnings(self.linked, "install"), [])

    def test_codex_warning_in_worktrees_of_a_bare_repository(self) -> None:
        # Codex uses the parent of a .git folder, and the worktree for another folder.
        for name, count in (("repo.git", 0), ("project/.git", 1)):
            with self.subTest(name=name):
                bare = self.base / name
                tree = self.base / f"tree{count}"
                git("clone", "-q", "--bare", str(self.main), str(bare))
                git("-C", str(bare), "worktree", "add", "-q", str(tree))
                self.assertEqual(len(self.codex_warnings(tree, "install")), count)

        [warning] = self.codex_warnings(tree, "doctor")
        folder = bare.resolve().parent / ".codex"
        self.assertIn(f"of a worktree to {folder / 'hooks.json'}.", warning)
        shutil.copytree(tree / ".codex", folder)
        self.assertEqual(self.codex_warnings(tree, "doctor"), [])

    @unittest.skipIf(os.geteuid() == 0, "root reads each folder")
    def test_an_unreadable_worktree_does_not_stop_an_install(self) -> None:
        closed = self.base / "closed"
        git("-C", str(self.main), "worktree", "add", "-q", str(closed / "tree"))
        git("-C", str(self.main), "worktree", "lock", str(closed / "tree"))
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        # The warning lists the worktrees after the install wrote its files.
        self.assertEqual(len(self.codex_warnings(self.linked, "install")), 1)

    def test_init_reports_a_missing_repository(self) -> None:
        run = self.cli(self.base, "init")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Git repository", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_install_every_worktree_with_one_settings_file(self):
        run = self.cli(
            self.linked,
            "install",
            "--all-worktrees",
            "--profile",
            "default",
            "--catalog",
            str(self.catalog),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(
            {Path(w["worktree"]).resolve() for w in result["worktrees"]},
            {self.main.resolve(), self.linked.resolve()},
        )
        self.assertEqual(Path(result["settings_file"]), self.folder / SETTINGS_FILE)
        saved = json.loads((self.folder / SETTINGS_FILE).read_text())
        self.assertEqual(
            saved,
            {
                "version": 1,
                "profile": "default",
                "settings": {
                    **SAVED_DEFAULT,
                    "MEMORY_CATALOG": str(self.catalog.resolve()),
                },
            },
        )

        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(doctor["settings"]["profile"], "default")
        self.assertEqual(doctor["domains"], ["billing"])
        self.assertEqual(
            doctor["settings"]["values"]["MEMORY_CATALOG"]["source"], "settings file"
        )
        self.assertTrue(all(w["codex"] for w in doctor["worktrees"]))
        self.assertEqual(doctor["settings"]["overridden"], {})
        self.assertEqual(doctor["problems"], [])

        # A shell export wins, and doctor names the hidden value.
        other = self.base / "other.json"
        other.write_text(
            json.dumps({"version": 1, "domains": [{"id": "x", "name": "X"}]})
        )
        doctor = json.loads(
            self.cli(
                self.main, "doctor", env={**self.env, "MEMORY_CATALOG": str(other)}
            ).stdout
        )
        self.assertEqual(doctor["domains"], ["x"])
        self.assertEqual(doctor["warnings"], [])

        # A retired value still loads, and doctor says that it has no effect.
        retired = json.loads(
            self.cli(
                self.main, "doctor", env={**self.env, "MEMORY_ADAPTIVE_POLICY": "ucb"}
            ).stdout
        )
        self.assertEqual(
            retired["warnings"],
            [
                "MEMORY_ADAPTIVE_POLICY is a retired setting. It has no effect. Remove it."
            ],
        )
        self.assertEqual(
            doctor["settings"]["overridden"]["MEMORY_CATALOG"]["settings file"],
            str(self.catalog.resolve()),
        )

    def test_hook_in_a_linked_worktree_uses_the_settings_file(self):
        self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(self.catalog)
        )
        request = {
            "cwd": str(self.linked),
            "session_id": "pilot",
            "turn_id": "turn",
            "prompt": "Fix the billing rounding.",
            "transcript_path": None,
        }
        run = self.cli(self.linked, "hook", stdin=json.dumps(request))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("skipped", run.stderr)
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            store = Store(self.linked)
            labels = json.loads(
                store.one("SELECT labels FROM tasks WHERE id='pilot'")["labels"]
            )
        self.assertEqual(labels["scopes"], ["billing"])

    def test_codex_hook_ignores_app_generated_message_suggestions(self) -> None:
        suggestion = (
            "This is an app-generated request for a suggested next user message. "
            "The user did not write this message.\n\nYour suggestion will appear in the "
            "user's empty message composer. They can accept it, edit it, or ignore it."
        )
        request = {
            "cwd": str(self.main),
            "session_id": "suggestion",
            "turn_id": "turn",
            "hook_event_name": "UserPromptSubmit",
            "prompt": suggestion,
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request))
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        self.assertFalse((self.folder / "store.sqlite3").exists())

        request["prompt"] = f"Why did Codex send this? {suggestion}"
        run = self.cli(self.main, "hook", stdin=json.dumps(request))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("hookSpecificOutput", json.loads(run.stdout))

    def test_bad_settings_file_skips_recall_and_installer_repairs_it(self):
        (self.folder).mkdir(parents=True)
        (self.folder / SETTINGS_FILE).write_text(
            json.dumps(
                {"version": 1, "profile": "x", "settings": {"MEMORY_STATE": "/"}}
            )
        )
        request = {
            "cwd": str(self.main),
            "session_id": "s",
            "turn_id": "t",
            "prompt": "Fix the billing rounding.",
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request))
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIn("unsupported setting: MEMORY_STATE", run.stderr)
        run = self.cli(self.main, "install", "--profile", "default")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads((self.folder / SETTINGS_FILE).read_text())["settings"],
            SAVED_DEFAULT,
        )

    def test_guarded_profile_without_worker_changes_nothing(self):
        env = {**self.env, "MEMORY_SOCKET": str(self.base / "missing.sock")}
        run = self.cli(
            self.main, "install", "--all-worktrees", "--profile", "guarded", env=env
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("The worker does not answer", run.stderr)
        self.assertFalse((self.folder / SETTINGS_FILE).exists())
        self.assertFalse((self.main / ".codex").exists())
        self.assertFalse((self.linked / ".codex").exists())

    @unittest.skipUnless(HAS_VECTORS, "Needs sqlite-vec and SQLite extensions.")
    def test_guarded_profile_with_worker(self):
        run = self.cli(self.main, "install", "--profile", "guarded")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout)["settings"],
            {
                "MEMORY_TASK_SUMMARIES": "on",
                "MEMORY_DOMAIN_PROPOSALS": "on",
                "MEMORY_SUBMIT_REMINDER": "on",
            },
        )
        doctor = json.loads(self.cli(self.linked, "doctor").stdout)
        self.assertEqual(doctor["problems"], [])
        self.assertEqual(doctor["frozen_settings"], FIXED_SETTINGS)
        self.assertEqual(
            doctor["settings"]["values"]["MEMORY_DOMAIN_PROPOSALS"]["source"],
            "settings file",
        )
        self.assertEqual([w["codex"] for w in doctor["worktrees"]], [True, False])

    def test_conflict_in_one_worktree_writes_no_worktree(self):
        (self.linked / ".codex").mkdir()
        (self.linked / ".codex/config.toml").write_text(
            '[mcp_servers.mem-construct]\ncommand = "other"\n'
        )
        before = self.codex_files(self.linked)
        run = self.cli(self.main, "install", "--all-worktrees", "--profile", "default")
        self.assertEqual(run.returncode, 1)
        self.assertIn("has another mem-construct MCP server", run.stderr)
        self.assertFalse((self.main / ".codex").exists())
        self.assertEqual(self.codex_files(self.linked), before)
        self.assertFalse((self.folder / SETTINGS_FILE).exists())

    def test_uninstall_every_worktree_keeps_the_settings(self):
        self.cli(self.main, "install", "--all-worktrees", "--profile", "default")
        run = self.cli(self.main, "uninstall", "--all-worktrees")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue((self.folder / SETTINGS_FILE).exists())
        for root in (self.main, self.linked):
            # Install created both files, and uninstall removes them when they hold nothing.
            self.assertEqual(sorted((root / ".codex").iterdir()), [])

    def test_claude_install_keeps_other_entries(self):
        settings = self.linked / ".claude/settings.local.json"
        settings.parent.mkdir()
        other_hook = {"type": "command", "command": "echo other"}
        settings.write_text(
            json.dumps(
                {
                    "permissions": {"allow": ["Bash(make test)"]},
                    "hooks": {"UserPromptSubmit": [{"hooks": [other_hook]}]},
                }
            )
        )
        (self.linked / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"docs": {"command": "docs-server"}}})
        )
        run = self.cli(
            self.main,
            "install",
            "--all-worktrees",
            "--agent",
            "claude",
            "--no-git-exclude",
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(
            sorted(Path(p).name for p in result["not_ignored"]),
            [".mcp.json", ".mcp.json", "settings.local.json", "settings.local.json"],
        )
        self.assertFalse((self.main / ".codex").exists())
        doc = json.loads(settings.read_text())
        self.assertEqual(doc["permissions"], {"allow": ["Bash(make test)"]})
        groups = doc["hooks"]["UserPromptSubmit"]
        self.assertEqual(groups[0], {"hooks": [other_hook]})
        self.assertTrue(
            groups[1]["hooks"][0]["command"].endswith(
                "mem_construct.cli hook --host claude"
            )
        )
        servers = json.loads((self.linked / ".mcp.json").read_text())["mcpServers"]
        self.assertEqual(list(servers), ["docs", "mem-construct"])
        self.assertEqual(
            servers["mem-construct"],
            {
                "command": sys.executable,
                "args": ["-m", "mem_construct.cli", "mcp"],
                "env": {
                    "MEMORY_STATE": "${MEMORY_STATE:-}",
                    "MEM_CONSTRUCT_INSTALL": "managed",
                },
            },
        )

        doctor = json.loads(self.cli(self.linked, "doctor").stdout)
        self.assertEqual(
            [(w["codex"], w["claude"]) for w in doctor["worktrees"]],
            [(False, True), (False, True)],
        )

        # Uninstall removes the entries of both agents by default.
        run = self.cli(self.main, "uninstall", "--all-worktrees")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(settings.read_text()),
            {
                "permissions": {"allow": ["Bash(make test)"]},
                "hooks": {"UserPromptSubmit": [{"hooks": [other_hook]}]},
            },
        )
        self.assertEqual(
            json.loads((self.linked / ".mcp.json").read_text()),
            {"mcpServers": {"docs": {"command": "docs-server"}}},
        )
        self.assertFalse((self.main / ".mcp.json").exists())
        self.assertFalse((self.main / ".claude/settings.local.json").exists())
        self.assertFalse((self.main / ".codex").exists())

    def test_team_mcp_entry_is_never_claimed(self):
        team = {
            "mcpServers": {
                "mem-construct": {
                    "command": "python3",
                    "args": ["-m", "mem_construct.cli", "mcp"],
                    "env": {"MEMORY_STATE": "/team/state"},
                }
            }
        }
        (self.main / ".mcp.json").write_text(json.dumps(team))
        git("-C", str(self.main), "add", ".mcp.json")
        git("-C", str(self.main), "commit", "-q", "-m", "Team server")
        run = self.cli(self.main, "install", "--agent", "claude")
        self.assertEqual(run.returncode, 1)
        self.assertIn("has another mem-construct MCP server", run.stderr)
        run = self.cli(self.main, "uninstall", "--agent", "claude")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads((self.main / ".mcp.json").read_text()), team)

    def test_tracked_mcp_file_is_reported(self):
        (self.main / ".gitignore").write_text(".claude/settings.local.json\n")
        (self.main / ".mcp.json").write_text(json.dumps({"mcpServers": {}}))
        git("-C", str(self.main), "add", ".mcp.json", ".gitignore")
        git("-C", str(self.main), "commit", "-q", "-m", "Servers")
        run = self.cli(self.main, "install", "--agent", "claude")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            [Path(p).resolve() for p in json.loads(run.stdout)["not_ignored"]],
            [(self.main / ".mcp.json").resolve()],
        )

    def test_claude_hook_uses_the_project_folder(self):
        nested = self.main / "vendor/lib"
        git("init", "-q", str(nested))
        request = {
            "session_id": "claude-session",
            "prompt_id": "prompt-1",
            "cwd": str(nested),
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Fix the billing rounding.",
        }
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.main)}
        run = self.cli(
            nested, "hook", "--host", "claude", stdin=json.dumps(request), env=env
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            outer = Store(self.main).one("SELECT count(*) AS n FROM tasks")["n"]
            inner = Store(nested).one("SELECT count(*) AS n FROM tasks")["n"]
        self.assertEqual((outer, inner), (1, 0))

    def test_doctor_reads_entries_not_bytes(self):
        settings = self.main / ".claude/settings.local.json"
        settings.parent.mkdir()
        empty_group = {"matcher": "", "hooks": []}
        settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [empty_group]}}))
        self.cli(self.main, "install", "--agent", "all")
        doc = json.loads(settings.read_text())
        doc["permissions"] = {"allow": ["Bash(echo café)"]}
        settings.write_text(json.dumps(doc, ensure_ascii=False))
        config = self.main / ".codex/config.toml"
        config.write_text(config.read_text() + '\n[mcp_servers.other]\ncommand = "x"\n')
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(
            (doctor["worktrees"][0]["codex"], doctor["worktrees"][0]["claude"]),
            (True, True),
        )
        self.cli(self.main, "uninstall")
        # A group of the user stays, even when it holds no hook.
        self.assertEqual(
            json.loads(settings.read_text())["hooks"]["UserPromptSubmit"],
            [empty_group],
        )
        self.assertIn("[mcp_servers.other]", config.read_text())
        self.assertNotIn("mcp_servers.mem-construct", config.read_text())

    def test_reinstall_updates_entries_in_place(self):
        self.cli(self.main, "install", "--agent", "all")
        settings = self.main / ".claude/settings.local.json"
        doc = json.loads(settings.read_text())
        later = {"hooks": [{"type": "command", "command": "echo later"}]}
        doc["hooks"]["UserPromptSubmit"].append(later)
        memory = doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        memory["timeout"] = 99
        settings.write_text(json.dumps(doc))
        config = self.main / ".codex/config.toml"
        config.write_text(config.read_text() + '\n[mcp_servers.other]\ncommand = "x"\n')
        before = config.read_text()

        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(
            (doctor["worktrees"][0]["codex"], doctor["worktrees"][0]["claude"]),
            (True, False),
        )
        run = self.cli(self.main, "install", "--agent", "all")
        self.assertEqual(run.returncode, 0, run.stderr)
        groups = json.loads(settings.read_text())["hooks"]["UserPromptSubmit"]
        self.assertEqual(groups[0]["hooks"][0]["timeout"], 15)
        self.assertEqual(groups[1], later)
        self.assertEqual(config.read_text(), before)

    def test_codex_install_reinstall_and_uninstall_with_inline_hooks(self) -> None:
        config = self.main / ".codex/config.toml"
        config.parent.mkdir()
        standalone = config.with_name("hooks.json")
        standalone.write_text('{"description": "Project hooks", "hooks": {"Stop": []}}')
        original = (
            "# Keep the project hook.\n"
            "[[hooks.Stop]]\n[[hooks.Stop.hooks]]\n"
            'type = "command"\ncommand = "echo project"\n'
            '[hooks.state."project"]\ntrusted_hash = "example"\n'
        )
        config.write_text(original)

        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        installed = config.read_text()
        doc = tomllib.loads(installed)
        self.assertEqual(
            set(doc["hooks"]), {"Stop", "state", "UserPromptSubmit", "PostToolUse"}
        )
        self.assertEqual(
            doc["hooks"]["Stop"][0], tomllib.loads(original)["hooks"]["Stop"][0]
        )
        server = doc["mcp_servers"]["mem-construct"]
        self.assertNotIn("default_tools_approval_mode", server)
        self.assertEqual(
            server["tools"],
            {
                "update_task_summary": {"approval_mode": "approve"},
            },
        )
        self.assertEqual(json.loads(standalone.read_text())["hooks"], {"Stop": []})
        self.assertIn("# Keep the project hook.", installed)

        config.write_text(
            installed.replace("timeout = 15", "timeout = 99").replace(
                'matcher = "Bash"', 'matcher = "Read"'
            )
        )
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(tomllib.loads(config.read_text()), doc)
        before = config.stat().st_mtime_ns
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(config.stat().st_mtime_ns, before)

        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertTrue(
            next(
                w
                for w in doctor["worktrees"]
                if Path(w["path"]).resolve() == self.main.resolve()
            )["codex"]
        )
        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(tomllib.loads(config.read_text()), tomllib.loads(original))
        self.assertIn("# Keep the project hook.", config.read_text())
        self.assertEqual(
            standalone.read_text(),
            '{"description": "Project hooks", "hooks": {"Stop": []}}',
        )

    def test_codex_install_reinstall_and_uninstall_with_json_hooks(self) -> None:
        config = self.main / ".codex/config.toml"
        config.parent.mkdir()
        standalone = config.with_name("hooks.json")
        # Codex stores hook approvals here even with standalone hooks.
        config.write_text(
            '[hooks]\nStop = []\n[hooks.state."project"]\ntrusted_hash = "example"\n'
        )
        original_config = tomllib.loads(config.read_text())
        original = {
            "description": "Project hooks",
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "echo project"}]}]
            },
        }
        standalone.write_text(json.dumps(original))

        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        installed = json.loads(standalone.read_text())
        self.assertEqual(installed["hooks"]["Stop"][0], original["hooks"]["Stop"][0])
        self.assertEqual(
            set(installed["hooks"]), {"UserPromptSubmit", "Stop", "PostToolUse"}
        )
        self.assertEqual(
            tomllib.loads(config.read_text())["hooks"], original_config["hooks"]
        )

        installed["hooks"]["Stop"][1]["hooks"][0]["timeout"] = 99
        standalone.write_text(json.dumps(installed))
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        installed["hooks"]["Stop"][1]["hooks"][0]["timeout"] = 15
        self.assertEqual(json.loads(standalone.read_text()), installed)
        before = standalone.stat().st_mtime_ns
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(standalone.stat().st_mtime_ns, before)

        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(tomllib.loads(config.read_text()), original_config)
        self.assertEqual(json.loads(standalone.read_text()), original)

    def test_codex_reinstall_repairs_the_matcher_of_a_memc_group(self) -> None:
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        path = self.main / ".codex/hooks.json"
        doc = json.loads(path.read_text())
        group = doc["hooks"]["PostToolUse"][0]
        del group["matcher"]
        path.write_text(json.dumps(doc))

        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertFalse(doctor["worktrees"][0]["codex"])
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        group["matcher"] = "Bash"
        self.assertEqual(json.loads(path.read_text()), doc)

    def test_codex_reinstall_protects_the_matcher_of_a_shared_group(self) -> None:
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        path = self.main / ".codex/hooks.json"
        doc = json.loads(path.read_text())
        group = doc["hooks"]["PostToolUse"][0]
        external = {"type": "command", "command": "echo project"}
        group["hooks"].append(external)
        path.write_text(json.dumps(doc))
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(path.read_text()), doc)

        group["matcher"] = "Read"
        before = json.dumps(doc)
        path.write_text(before)
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("shared PostToolUse group with a different matcher", run.stderr)
        self.assertIn("matcher 'Bash'", run.stderr)
        self.assertEqual(path.read_text(), before)
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertFalse(doctor["worktrees"][0]["codex"])
        self.assertIn("shared PostToolUse group", " ".join(doctor["problems"]))

        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(path.read_text())["hooks"]["PostToolUse"],
            [{"matcher": "Read", "hooks": [external]}],
        )

    def test_codex_install_refuses_mixed_hook_formats_before_writing(self) -> None:
        config = self.linked / ".codex/config.toml"
        config.parent.mkdir()
        config.write_text(
            '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "true"\n'
        )
        standalone = config.with_name("hooks.json")
        standalone.write_text(
            '{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"true"}]}]}}'
        )
        before = self.codex_files(self.linked)
        exclude = self.main / ".git/info/exclude"
        original_exclude = exclude.read_text()

        run = self.cli(self.main, "install", "--all-worktrees", "--agent", "all")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("both define Codex hooks", run.stderr)
        self.assertIn(str(config), run.stderr)
        self.assertIn(str(standalone), run.stderr)
        self.assertEqual(self.codex_files(self.linked), before)
        self.assertEqual(exclude.read_text(), original_exclude)
        self.assertFalse((self.main / ".codex").exists())
        self.assertFalse((self.main / ".mcp.json").exists())
        self.assertFalse(self.folder.exists())

        run = self.cli(self.main, "doctor")
        self.assertEqual(run.returncode, 0, run.stderr)
        doctor = json.loads(run.stdout)
        linked = next(
            w
            for w in doctor["worktrees"]
            if Path(w["path"]).resolve() == self.linked.resolve()
        )
        self.assertFalse(linked["codex"])
        problem = next(p for p in doctor["problems"] if "both define Codex hooks" in p)
        self.assertIn(str(config), problem)
        self.assertIn(str(standalone), problem)

    def test_codex_uninstall_removes_owned_hooks_from_both_formats(self) -> None:
        config = self.main / ".codex/config.toml"
        config.parent.mkdir()
        original = (
            'hooks = {Stop = [{hooks = [{type = "command", command = "true"}]}]}\n'
        )
        config.write_text(original)
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        standalone = config.with_name("hooks.json")
        self.assertFalse(standalone.exists())

        run = self.cli(self.linked, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        standalone.write_text((self.linked / ".codex/hooks.json").read_text())

        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(standalone.exists())
        self.assertEqual(tomllib.loads(config.read_text()), tomllib.loads(original))

    def test_doctor_lists_committable_agent_files(self):
        (self.main / ".gitignore").write_text(".codex/\n")
        self.cli(self.main, "install", "--agent", "all", "--no-git-exclude")
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(
            sorted(Path(p).name for p in doctor["worktrees"][0]["not_ignored"]),
            [
                ".mcp.json",
                "hooks.json",
                "mcp_config.json",
                "plugin.json",
                "settings.local.json",
            ],
        )
        self.assertEqual(doctor["worktrees"][1]["not_ignored"], [])

    def test_catalog_with_wrong_types_is_a_problem(self):
        bad = self.base / "bad.json"
        bad.write_text(
            json.dumps(
                {"version": 1, "domains": [{"id": "x", "name": "X", "aliases": "x"}]}
            )
        )
        run = self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(bad)
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(
            "is not valid: Each domain needs a string id and name", run.stderr
        )

    def test_uninstall_keeps_files_without_owned_entries(self):
        files = {
            ".mcp.json": "{}",
            ".claude/settings.local.json": "{}",
            ".codex/config.toml": "",
            ".codex/hooks.json": json.dumps(
                {"hooks": {"UserPromptSubmit": []}, "x": 1}
            ),
        }
        for name, text in files.items():
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        run = self.cli(self.main, "uninstall")
        self.assertEqual(run.returncode, 0, run.stderr)
        for name, text in files.items():
            self.assertEqual((self.main / name).read_text(), text)

    def test_unusual_files_never_crash_doctor(self):
        (self.main / ".codex").mkdir()
        (self.main / ".codex/config.toml").write_text("mcp_servers = 1\n")
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 1)
        self.assertIn("invalid mcp_servers table", run.stderr)
        (self.linked / ".codex/hooks.json").mkdir(parents=True)
        run = self.cli(self.main, "doctor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            [w["codex"] for w in json.loads(run.stdout)["worktrees"]], [False, False]
        )

    def test_block_without_end_names_the_file(self):
        (self.main / ".codex").mkdir()
        config = self.main / ".codex/config.toml"
        config.write_text('# BEGIN mem-construct\n[mcp_servers.x]\ncommand = "x"\n')
        run = self.cli(self.main, "uninstall", "--agent", "codex")
        self.assertEqual(run.returncode, 1)
        self.assertIn(str(config.name), run.stderr)
        self.assertIn("without '# END mem-construct'", run.stderr)

    def test_rewrite_keeps_file_mode_and_merges_two_blocks(self):
        mcp = self.main / ".mcp.json"
        mcp.write_text("{}")
        mcp.chmod(0o644)
        self.cli(self.main, "install", "--agent", "claude")
        self.assertEqual(mcp.stat().st_mode & 0o777, 0o644)

        self.cli(self.main, "install")
        config = self.main / ".codex/config.toml"
        block = config.read_text()
        config.write_text(
            "[a]\nx = 1\n" + block + "startup_timeout_sec = 60\n\n[b]\ny = 2\n" + block
        )
        run = self.cli(self.main, "install")
        self.assertEqual(run.returncode, 0, run.stderr)
        text = config.read_text()
        self.assertEqual(text.count("# BEGIN mem-construct"), 1)
        self.assertLess(text.index("[a]"), text.index("# BEGIN"))
        self.assertLess(text.index("# BEGIN"), text.index("[b]"))
        self.assertEqual(
            tomllib.loads(text)["mcp_servers"]["mem-construct"]["startup_timeout_sec"],
            60,
        )

    def test_catalog_version_must_be_the_integer_one(self):
        bad = self.base / "bad.json"
        bad.write_text(json.dumps({"version": True, "domains": []}))
        run = self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(bad)
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("Unsupported domain catalog version", run.stderr)

    def test_git_exclude_covers_every_worktree(self):
        exclude = self.main / ".git/info/exclude"
        original = exclude.read_text()
        run = self.cli(self.main, "install", "--all-worktrees", "--agent", "all")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("not_ignored", json.loads(run.stdout))
        self.assertTrue(exclude.read_text().startswith(original))
        self.assertIn(
            "# BEGIN mem-construct\n/.agents/hooks.json\n"
            "/.agents/plugins/mem-construct/mcp_config.json\n"
            "/.agents/plugins/mem-construct/plugin.json\n"
            "/.claude/settings.local.json\n/.codex/config.toml\n"
            "/.codex/hooks.json\n/.mcp.json\n# END mem-construct\n",
            exclude.read_text(),
        )
        for root in (self.main, self.linked):
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                env=self.env,
            ).stdout
            self.assertEqual(status, "")
        before = exclude.read_text()
        self.cli(self.main, "install", "--all-worktrees", "--agent", "all")
        self.assertEqual(exclude.read_text(), before)

        self.cli(self.main, "uninstall", "--all-worktrees", "--agent", "claude")
        self.assertNotIn(".mcp.json", exclude.read_text())
        self.assertIn("/.codex/hooks.json", exclude.read_text())
        self.cli(self.main, "uninstall", "--all-worktrees")
        self.assertEqual(exclude.read_text(), original)

    def status(self, root):
        return subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            env=self.env,
        ).stdout

    def test_uninstall_in_one_worktree_keeps_other_exclusions(self):
        self.cli(self.main, "install", "--all-worktrees", "--agent", "all")
        self.cli(self.main, "uninstall")
        self.assertEqual(self.status(self.linked), "")
        self.cli(self.linked, "uninstall")
        self.assertNotIn("mem-construct", (self.main / ".git/info/exclude").read_text())

    def test_exclude_keeps_user_lines_and_the_file(self):
        exclude = self.main / ".git/info/exclude"
        exclude.write_text("")
        self.cli(self.main, "install", "--agent", "claude")
        text = exclude.read_text().replace(
            "# END", "/build/*\n!/build/keep\n# note\n# END"
        )
        exclude.write_text(text)
        self.cli(self.main, "install", "--agent", "all")
        block = exclude.read_text()
        self.assertLess(block.index("/build/*"), block.index("!/build/keep"))
        self.assertIn("# note", block)
        self.cli(self.main, "uninstall")
        self.assertEqual(
            exclude.read_text(),
            "# BEGIN mem-construct\n/build/*\n!/build/keep\n# note\n# END mem-construct\n",
        )

        exclude.write_text("")
        self.cli(self.main, "install", "--agent", "codex")
        self.cli(self.main, "uninstall")
        self.assertTrue(exclude.exists())
        self.assertEqual(exclude.read_text(), "")

    def test_uninstall_ignores_user_files_in_other_worktrees(self):
        (self.linked / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"docs": {"command": "docs"}}})
        )
        self.cli(self.main, "install", "--agent", "claude")
        self.cli(self.main, "uninstall", "--agent", "claude")
        self.assertNotIn("/.mcp.json", (self.main / ".git/info/exclude").read_text())
        self.assertIn("?? .mcp.json", self.status(self.linked))

    def test_no_git_exclude_leaves_the_file(self):
        exclude = self.main / ".git/info/exclude"
        original = exclude.read_text()
        run = self.cli(self.main, "install", "--agent", "claude", "--no-git-exclude")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(exclude.read_text(), original)
        self.assertIn("not_ignored", json.loads(run.stdout))

    def test_claude_conflict_writes_nothing(self):
        (self.linked / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"mem-construct": {"command": "other"}}})
        )
        run = self.cli(self.main, "install", "--all-worktrees", "--agent", "all")
        self.assertEqual(run.returncode, 1)
        self.assertIn(".mcp.json has another mem-construct MCP server", run.stderr)
        self.assertFalse((self.main / ".mcp.json").exists())
        self.assertFalse((self.main / ".claude").exists())
        self.assertFalse((self.main / ".codex").exists())

    def test_claude_hook_payload(self):
        # The fields that Claude Code sends to a UserPromptSubmit hook. No turn_id.
        request = {
            "session_id": "claude-session",
            "prompt_id": "5d0c3f1e-prompt",
            "transcript_path": str(self.base / "transcript.jsonl"),
            "cwd": str(self.linked),
            "permission_mode": "default",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Fix the billing rounding.",
        }
        run = self.cli(
            self.linked, "hook", "--host", "claude", stdin=json.dumps(request)
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        output = json.loads(run.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertIn("Project memory:", output["additionalContext"])
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            store = Store(self.linked)
            turn = store.one("SELECT session,turn FROM host_turns")
        self.assertEqual(
            (turn["session"], turn["turn"]), ("claude-session", "5d0c3f1e-prompt")
        )

        del request["prompt_id"]
        run = self.cli(self.linked, "hook", stdin=json.dumps(request))
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIn("needs a turn ID", run.stderr)

    def test_catalog_needs_a_profile(self):
        run = self.cli(self.main, "install", "--catalog", str(self.catalog))
        self.assertEqual(run.returncode, 2)
        self.assertIn("--catalog and --no-catalog need --profile", run.stderr)

    def test_reinstall_keeps_the_saved_catalog(self):
        self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(self.catalog)
        )
        self.cli(self.main, "install", "--profile", "default")
        saved = json.loads((self.folder / SETTINGS_FILE).read_text())["settings"]
        self.assertEqual(
            saved,
            {**SAVED_DEFAULT, "MEMORY_CATALOG": str(self.catalog.resolve())},
        )

    def test_catalog_draft_includes_flat_modules(self):
        self.track({"sessions.py": "", "src/alerts.py": "", "setup.py": ""})
        self.assertEqual(
            {d["id"] for d in self.draft()["domains"]}, {"sessions", "alerts"}
        )

    def test_catalog_draft(self):
        for name in (
            "pkg/__init__.py",
            "pkg/permission_service.py",
            "pkg/apis/__init__.py",
            "pkg/apis/price_catalog.py",
            "pkg/_private.py",
            "tests/test_permission_service.py",
            "alembic/versions/001_start.py",
            "setup.py",
        ):
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        git("-C", str(self.main), "add", ".")
        run = self.cli(self.main, "catalog-draft")
        self.assertEqual(run.returncode, 0, run.stderr)
        draft = json.loads(run.stdout)
        self.assertEqual(
            draft["domains"],
            [
                {"id": "apis", "name": "Apis"},
                {
                    "id": "price_catalog",
                    "name": "Price catalog",
                    "parent": "apis",
                    "source": "pkg/apis/price_catalog.py",
                },
                {
                    "id": "permission_service",
                    "name": "Permission service",
                    "source": "pkg/permission_service.py",
                },
            ],
        )
        path = self.base / "draft.json"
        path.write_text(run.stdout)
        self.assertEqual(len(read_catalog(path)), 3)

    def track(self, files: dict[str, str | bytes]) -> None:
        for name, content in files.items():
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content)
        git("-C", str(self.main), "add", ".")

    def draft(self) -> dict:
        run = self.cli(self.main, "catalog-draft")
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_catalog_draft_reads_the_source_files_of_each_language(self):
        self.track(
            {
                "web/rates/price_rules.ts": "export const x = 1;\n",
                "infra/network.tf": 'resource "x" "y" {}\n',
                "web/rates/logo.bin": b"\x00\x01\x02binary",
                "web/README.md": "# Web\n",
                "web/config.yaml": "a: 1\n",
                "web/rates/x.test.ts": "test();\n",
                "web/rates/y.spec.ts": "test();\n",
                "web/_private.ts": "x;\n",
                "web/.eslintrc": "{}\n",
                "web/Dockerfile": "FROM x\n",
                "web/rates/types.d.ts": "type T = 1;\n",
            }
        )
        domains = {d["id"]: d for d in self.draft()["domains"]}
        self.assertEqual(
            domains,
            {
                "rates": {"id": "rates", "name": "Rates"},
                "price_rules": {
                    "id": "price_rules",
                    "name": "Price rules",
                    "parent": "rates",
                    "source": "web/rates/price_rules.ts",
                },
                "types": {
                    "id": "types",
                    "name": "Types",
                    "parent": "rates",
                    "source": "web/rates/types.d.ts",
                },
                "network": {
                    "id": "network",
                    "name": "Network",
                    "source": "infra/network.tf",
                },
            },
        )

    def test_files_of_other_languages_keep_the_python_domains(self):
        python = {
            "pkg/billing.py": "",
            "pkg/apis/ledger.py": "",
            "pkg/apis/price.py": "",
            "pkg/shipping.py": "",
        }
        self.track(python)
        before = self.draft()["domains"]
        # These names come first by path, and they would give other parents.
        self.track(
            {
                "app/billing.ts": "x;\n",
                "app/apis.ts": "x;\n",
                "app/ledger/ledger.tf": "x\n",
                "app/quotes.ts": "x;\n",
            }
        )
        after = self.draft()
        ids = {d["id"] for d in before}
        self.assertEqual([d for d in after["domains"] if d["id"] in ids], before)
        self.assertEqual(
            [d["id"] for d in after["domains"] if d["id"] not in ids], ["quotes"]
        )

    def test_catalog_draft_keeps_one_parent_level(self):
        for name in ("a_pkg/y/x.py", "b_pkg/x/m.py", "pkg/project/z.py", "pkg/s/s.py"):
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        git("-C", str(self.main), "add", ".")
        run = self.cli(self.main, "catalog-draft")
        draft = json.loads(run.stdout)
        self.assertEqual(draft["skipped_files"], ["b_pkg/x/m.py"])
        path = self.base / "draft.json"
        path.write_text(run.stdout)
        nodes = read_catalog(path)
        self.assertEqual(nodes["x"]["parent"], "y")
        self.assertNotIn("parent", nodes["z"])
        self.assertNotIn("parent", nodes["s"])

    def test_catalog_draft_marks_a_top_level_folder_as_background(self):
        self.track(
            {
                "web/web.ts": "x;\n",
                "web/rates/price_rules.ts": "x;\n",
                "pkg/billing.py": "",
                "ledger/ledger.go": "x\n",
                "ledger/entries.go": "x\n",
            }
        )
        domains = {d["id"]: d for d in self.draft()["domains"]}
        # Most tasks in web name the folder, so the web domain is background. The flat
        # ledger folder holds one feature, so its domain stays a feature domain.
        self.assertIn("ledger", domains)
        self.assertTrue(domains["web"]["background"])
        self.assertEqual(
            [key for key, d in domains.items() if d.get("background")], ["web"]
        )

    def test_failed_write_restores_every_worktree(self):
        self.linked.chmod(0o555)
        self.addCleanup(self.linked.chmod, 0o755)
        run = self.cli(self.main, "install", "--all-worktrees", "--profile", "default")
        self.assertEqual(run.returncode, 1)
        self.assertIn("Permission denied", run.stderr)
        self.assertFalse((self.main / ".codex").exists())
        self.assertFalse((self.folder / SETTINGS_FILE).exists())

    def test_write_failure_restores_non_utf8_and_crlf_files(self) -> None:
        settings = self.base / SETTINGS_FILE
        settings.write_bytes(b"\xff")
        original = b'{"version":1,"domains":[]}\r\n'
        self.catalog.write_bytes(original)
        missing = self.base / "missing"

        with self.assertRaises(FileNotFoundError):
            write_or_restore(
                [(self.catalog, "{}\n"), (settings, "{}\n"), (missing, None)]
            )

        self.assertEqual(self.catalog.read_bytes(), original)
        self.assertEqual(settings.read_bytes(), b"\xff")

    def test_uninstall_creates_no_file(self):
        run = self.cli(self.main, "uninstall", "--all-worktrees")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse((self.main / ".codex").exists())
        self.assertFalse((self.linked / ".codex").exists())

    def test_saved_relative_catalog_and_clearing_a_missing_catalog(self):
        (self.main / ".memory").mkdir()
        (self.main / ".memory/domains.json").write_text(json.dumps(CATALOG))
        self.folder.mkdir(parents=True)
        (self.folder / SETTINGS_FILE).write_text(
            json.dumps(
                {
                    "version": 1,
                    "profile": "default",
                    "settings": {
                        "MEMORY_CATALOG": ".memory/domains.json",
                        "MEMORY_SOCKET": str(self.base / "w.sock"),
                    },
                }
            )
        )
        run = self.cli(self.main, "install", "--profile", "default")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout)["settings"],
            {
                **PROFILES["default"],
                "MEMORY_CATALOG": ".memory/domains.json",
                "MEMORY_SOCKET": str(self.base / "w.sock"),
            },
        )

        (self.main / ".memory/domains.json").unlink()
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertIn("does not exist", " ".join(doctor["problems"]))
        run = self.cli(self.main, "install", "--profile", "default")
        self.assertEqual(run.returncode, 1)
        self.assertIn("does not exist", run.stderr)
        run = self.cli(self.main, "install", "--profile", "default", "--no-catalog")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout)["settings"],
            {**PROFILES["default"], "MEMORY_SOCKET": str(self.base / "w.sock")},
        )

    def test_doctor_reports_unreadable_files(self):
        self.folder.mkdir(parents=True)
        (self.folder / SETTINGS_FILE).write_text("{not json")
        (self.main / ".codex").mkdir()
        (self.main / ".codex/config.toml").write_text("# BEGIN mem-construct\n")
        (self.main / ".codex/hooks.json").write_text("[]")
        run = self.cli(self.main, "doctor")
        self.assertEqual(run.returncode, 0, run.stderr)
        doctor = json.loads(run.stdout)
        self.assertIsNotNone(doctor["settings"]["error"])
        self.assertEqual([w["codex"] for w in doctor["worktrees"]], [False, False])
        run = self.cli(self.main, "list")
        self.assertEqual(run.returncode, 1)
        self.assertIn("mem-construct list:", run.stderr)


class AliasProposalTests(RepositoryFixture):
    """Agents propose aliases when no domain matched, and the user reviews them."""

    def setUp(self):
        super().setUp()
        atomic(
            self.folder / SETTINGS_FILE,
            settings_text(
                "guarded",
                {
                    "MEMORY_CATALOG": str(self.catalog),
                    "MEMORY_DOMAIN_PROPOSALS": "on",
                },
            ),
        )

    def prompt(self, session, text):
        request = {
            "cwd": str(self.main),
            "session_id": session,
            "turn_id": "turn",
            "prompt": text,
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request))
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"]

    def mcp_tools(self, calls):
        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=["-m", "mem_construct.cli", "--project", str(self.main), "mcp"],
                env=self.env,
            )
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                names = {t.name for t in (await client.list_tools()).tools}
                results = []
                for args in calls:
                    reply = await client.call_tool("propose_aliases", args)
                    results.append((reply.isError, reply.content[0].text))
                return names, results

        return asyncio.run(exercise())

    def mcp_recalls(self, queries, env=None):
        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=["-m", "mem_construct.cli", "--project", str(self.main), "mcp"],
                env=env or self.env,
            )
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                replies = []
                for query in queries:
                    reply = await client.call_tool(
                        "recall", {"task": "s1", "query": query}
                    )
                    replies.append(json.loads(reply.content[0].text))
                return replies

        return asyncio.run(exercise())

    def test_a_recall_without_a_domain_asks_for_aliases_from_the_query(self):
        self.prompt("s1", "Read APS-505.")
        unknown, labeled = self.mcp_recalls(
            ["Unify the tax rounding label.", "Fix the billing export."]
        )
        self.assertIn("No catalog domain matched this query", unknown["guidance"])
        self.assertIn("names of functions, files or modules", unknown["guidance"])
        self.assertNotIn("s1", unknown["guidance"])
        # The second recall names a domain, so the task has one and needs no alias.
        self.assertNotIn("guidance", labeled)

    def test_no_alias_request_after_a_recall_when_proposals_are_off(self):
        self.prompt("s1", "Read APS-505.")
        off = {**self.env, "MEMORY_DOMAIN_PROPOSALS": "off"}
        [reply] = self.mcp_recalls(["Unify the tax rounding label."], env=off)
        self.assertNotIn("guidance", reply)

    def test_only_the_guarded_profile_changes_the_saved_choice(self):
        key = "MEMORY_DOMAIN_PROPOSALS"
        atomic(self.folder / SETTINGS_FILE, settings_text("default", {key: "off"}))
        for profile, value in (("default", "off"), ("guarded", "on")):
            run = self.cli(self.main, "install", "--profile", profile)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(read_settings(self.folder)["settings"][key], value)

    def test_alias_requests_are_on_without_a_setting(self):
        atomic(
            self.folder / SETTINGS_FILE,
            settings_text("default", {"MEMORY_CATALOG": str(self.catalog)}),
        )
        self.assertIn("propose_aliases", self.prompt("s1", "Fix the tax rounding."))
        self.assertIn("propose_aliases", self.mcp_tools([])[0])

    def test_a_prompt_with_little_user_text_gets_no_alias_request(self) -> None:
        for number, text in enumerate(
            (
                "Fix the rounding.",
                "Yes, yes, yes, continue.",
                "<task-notification>\nThe tax rounding run is complete.\n</task-notification>",
                '<agent-message from="a1">The tax rounding review is complete.</agent-message>',
                " <bash-input>git status --short</bash-input><bash-stdout>a b c d</bash-stdout>",
                '<cross-session-message from="s">Check the tax rounding.</cross-session-message>',
                "<system-reminder>The tax rounding run is complete.</system-reminder>\nyes",
                "Open src/billing_export/tax_rounding/adapter.py",
            )
        ):
            with self.subTest(text=text):
                self.assertNotIn("propose_aliases", self.prompt(f"s{number}", text))
        for number, text in enumerate(
            (
                "Fix the tax rounding.",
                "<bash-input>git status</bash-input>\nFix the tax rounding.",
                "Fix the tax rounding.\n<system-reminder>Be brief.</system-reminder>",
                "Explain <system-reminder> handling for the tax rounding.",
                "Explain <system-reminder> handling for the tax rounding.\n"
                "<system-reminder>Be brief.</system-reminder>",
            )
        ):
            with self.subTest(text=text):
                self.assertIn("propose_aliases", self.prompt(f"u{number}", text))

    def test_an_alias_request_excludes_code_names(self) -> None:
        text = self.prompt("s1", "Fix the tax rounding.")
        self.assertIn("names of functions, files or modules", text)
        self.assertIn("together with another tool call", text)

    def test_an_issue_key_gets_the_issue_request_only(self):
        text = self.prompt("s1", "Read APS-504.")
        self.assertIn("If APS-504 is an issue key", text)
        self.assertNotIn("propose_aliases", text)

    def test_proposal_review_and_effect(self):
        self.assertIn(
            "No catalog domain matched", self.prompt("s1", "Fix the tax rounding.")
        )
        self.assertIn("billing", self.prompt("s1", "Fix the tax rounding."))
        self.assertNotIn(
            "No catalog domain matched", self.prompt("s2", "Fix the billing rounding.")
        )

        names, results = self.mcp_tools(
            [
                {
                    "task": "s1",
                    "domain": "billing",
                    "aliases": ["tax  rounding", "Billing"],
                },
                {"task": "s1", "domain": "nope", "aliases": ["tax"]},
                {"task": "s1", "domain": "billing", "aliases": ["a", "b", "c", "d"]},
                {"task": "missing", "domain": "billing", "aliases": ["vat"]},
                {"task": "s1", "domain": "billing", "aliases": ["invoice tax"]},
            ]
        )
        self.assertIn("propose_aliases", names)
        self.assertEqual(
            json.loads(results[0][1]),
            {
                "domain": "billing",
                "pending": ["tax rounding"],
                "skipped": [
                    {"alias": "billing", "reason": "the domain already has it"}
                ],
            },
        )
        self.assertEqual([error for error, _ in results[1:4]], [True, True, True])

        pending = json.loads(self.cli(self.main, "aliases", "list").stdout)
        self.assertEqual([r["alias"] for r in pending], ["tax rounding", "invoice tax"])
        run = self.cli(self.main, "aliases", "accept", str(pending[0]["id"]))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.cli(self.main, "aliases", "reject", str(pending[1]["id"]))
        # Accepting keeps the catalog file untouched and applies the alias locally.
        self.assertNotIn("aliases", json.loads(self.catalog.read_text())["domains"][0])
        local = json.loads(self.cli(self.main, "aliases", "local").stdout)
        self.assertEqual([r["alias"] for r in local], ["tax rounding"])
        run = self.cli(self.main, "aliases", "accept", str(pending[1]["id"]))
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("pending alias proposal", run.stderr)
        self.assertEqual(json.loads(self.cli(self.main, "aliases", "list").stdout), [])

        self.assertNotIn(
            "No catalog domain matched", self.prompt("s3", "Fix the tax rounding.")
        )
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(doctor["pending_aliases"], 0)

        # Promoting writes selected local accepted aliases into the catalog file.
        promoted = self.cli(self.main, "aliases", "promote", str(pending[0]["id"]))
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        domains = json.loads(self.catalog.read_text())["domains"]
        self.assertEqual(domains[0]["aliases"], ["tax rounding"])
        self.assertEqual(json.loads(self.cli(self.main, "aliases", "local").stdout), [])

    def test_formatter_runs_on_install_draft_and_alias_acceptance(self) -> None:
        script = (
            "import json, sys; "
            "assert sys.argv[1].endswith('domains.json'); "
            "sys.stdout.buffer.write("
            "(json.dumps(json.load(sys.stdin), separators=(',', ':')) + '\\r\\n').encode())"
        )
        command = shlex.join([sys.executable, "-c", script])
        run = self.cli(
            self.main, "install", "--profile", "guarded", "--catalog-formatter", command
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            self.catalog.read_bytes().decode(),
            json.dumps(CATALOG, separators=(",", ":")) + "\r\n",
        )
        stored = json.loads((self.folder / SETTINGS_FILE).read_text())
        self.assertEqual(stored["settings"]["MEMORY_CATALOG_FORMATTER"], command)

        self.prompt("s1", "Fix the tax rounding.")
        _, replies = self.mcp_tools(
            [{"task": "s1", "domain": "billing", "aliases": ["vat"]}]
        )
        self.assertEqual([error for error, _ in replies], [False])
        pending = json.loads(self.cli(self.main, "aliases", "list").stdout)
        run = self.cli(self.main, "aliases", "accept", str(pending[0]["id"]))
        self.assertEqual(run.returncode, 0, run.stderr)
        promote = self.cli(self.main, "aliases", "promote", "--all")
        self.assertEqual(promote.returncode, 0, promote.stderr)
        updated = {
            "version": 1,
            "domains": [{"id": "billing", "name": "Billing", "aliases": ["vat"]}],
        }
        self.assertEqual(
            self.catalog.read_bytes().decode(),
            json.dumps(updated, separators=(",", ":")) + "\r\n",
        )

        (self.main / "billing").mkdir()
        (self.main / "billing/payment.py").write_text("def charge(): pass\n")
        git("-C", str(self.main), "add", "billing/payment.py")
        self.catalog.unlink()
        draft = self.cli(self.main, "catalog-draft", "--write")
        self.assertEqual(draft.returncode, 0, draft.stderr)
        generated = self.catalog.read_bytes().decode()
        self.assertEqual(
            generated, json.dumps(json.loads(generated), separators=(",", ":")) + "\r\n"
        )
        self.assertEqual(json.loads(generated)["domains"][0]["id"], "payment")

        run = self.cli(
            self.main, "install", "--profile", "guarded", "--no-catalog-formatter"
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        stored = json.loads((self.folder / SETTINGS_FILE).read_text())
        self.assertNotIn("MEMORY_CATALOG_FORMATTER", stored["settings"])

    def test_install_preserves_alias_accepted_during_formatting(self) -> None:
        self.prompt("s1", "Fix the tax rounding.")
        _, replies = self.mcp_tools(
            [{"task": "s1", "domain": "billing", "aliases": ["vat"]}]
        )
        self.assertEqual([error for error, _ in replies], [False])
        pending = json.loads(self.cli(self.main, "aliases", "list").stdout)
        proposal = str(pending[0]["id"])
        started = threading.Event()
        release = threading.Event()
        command = shlex.join([sys.executable, "-m", "json.tool"])

        def paused_format(root: Path, path: Path, text: str, command: str) -> str:
            started.set()
            if not release.wait(15):
                raise TimeoutError("Alias acceptance did not finish.")
            formatter = shlex.join(
                [sys.executable, "-c", "import sys; print(sys.stdin.read())"]
            )
            return format_catalog(root, path, text, formatter)

        with (
            patch.dict(os.environ, self.env),
            patch(
                "mem_construct.agents.infrastructure.install.format_catalog",
                side_effect=paused_format,
            ),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            future = executor.submit(
                install_repository,
                self.main,
                profile="guarded",
                catalog_formatter=command,
            )
            try:
                self.assertTrue(started.wait(10))
                accept = self.cli(self.main, "aliases", "accept", proposal)
                self.assertEqual(accept.returncode, 0, accept.stderr)
                promote = self.cli(self.main, "aliases", "promote", proposal)
                self.assertEqual(promote.returncode, 0, promote.stderr)
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "changed during formatting"):
                future.result(timeout=10)

        self.assertEqual(
            json.loads(self.catalog.read_text())["domains"][0]["aliases"], ["vat"]
        )
        self.assertEqual(json.loads(self.cli(self.main, "aliases", "list").stdout), [])
        saved = json.loads((self.folder / SETTINGS_FILE).read_text())
        self.assertNotIn("MEMORY_CATALOG_FORMATTER", saved["settings"])

    def test_formatter_failure_preserves_catalog_and_unpromoted_alias(self) -> None:
        old = self.catalog.read_bytes()
        settings_file = self.folder / SETTINGS_FILE
        old_settings = settings_file.read_bytes()
        fail = shlex.join([sys.executable, "-c", "raise SystemExit('format failed')"])
        run = self.cli(
            self.main, "install", "--profile", "guarded", "--catalog-formatter", fail
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("format failed", run.stderr)
        self.assertEqual(settings_file.read_bytes(), old_settings)
        self.assertEqual(self.catalog.read_bytes(), old)

        self.prompt("s1", "Fix the tax rounding.")
        _, replies = self.mcp_tools(
            [{"task": "s1", "domain": "billing", "aliases": ["vat"]}]
        )
        self.assertEqual([error for error, _ in replies], [False])
        pending = self.cli(self.main, "aliases", "list").stdout
        proposal = str(json.loads(pending)[0]["id"])
        accept = self.cli(self.main, "aliases", "accept", proposal)
        self.assertEqual(accept.returncode, 0, accept.stderr)
        local_before = self.cli(self.main, "aliases", "local").stdout
        for command in (fail, shlex.join([sys.executable, "-c", "print('{}')"])):
            with self.subTest(command=command):
                env = {**self.env, "MEMORY_CATALOG_FORMATTER": command}
                promote = self.cli(self.main, "aliases", "promote", proposal, env=env)
                draft = self.cli(self.main, "catalog-draft", "--write", env=env)
                for attempt in (promote, draft):
                    self.assertNotEqual(attempt.returncode, 0)
                    self.assertIn("Cannot format", attempt.stderr)
                self.assertEqual(self.catalog.read_bytes(), old)
                self.assertEqual(
                    self.cli(self.main, "aliases", "local").stdout, local_before
                )

    def test_failed_formatter_does_not_publish_alias_in_the_store(self) -> None:
        original = self.catalog.read_bytes()
        fail = shlex.join([sys.executable, "-c", "raise SystemExit('format failed')"])
        env = {
            **self.env,
            "MEMORY_CATALOG": str(self.catalog),
            "MEMORY_CATALOG_FORMATTER": fail,
        }
        with patch.dict(os.environ, env):
            store = Store(self.main, vectors=False)
            self.addCleanup(store.close)
            store.start("s1", "Fix tax rounding.")
            store.propose_aliases("s1", "billing", ["vat"])
            pending = store.alias_proposals()
            store.decide_alias(pending[0]["id"], True)

            with self.assertRaisesRegex(ValueError, "format failed"):
                store.promote_aliases([pending[0]["id"]])

            self.assertEqual(self.catalog.read_bytes(), original)
            self.assertEqual(len(store.local_aliases()), 1)

            with patch.dict(os.environ, {"MEMORY_CATALOG_FORMATTER": ""}):
                store.promote_aliases([pending[0]["id"]])
            self.assertEqual(store.nodes["billing"]["aliases"], ["vat"])
            self.assertEqual(store.local_aliases(), [])

    def test_request_follows_each_prompt(self):
        self.assertIn(
            "No catalog domain matched", self.prompt("a", "Fix the tax rounding.")
        )
        self.assertNotIn(
            "No catalog domain matched", self.prompt("a", "Fix the billing export.")
        )
        self.assertNotIn(
            "No catalog domain matched", self.prompt("b", "Fix the billing export.")
        )
        self.assertIn(
            "No catalog domain matched", self.prompt("b", "Fix the tax rounding.")
        )

    def test_aliases_never_label_two_domains(self):
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "domains": [
                        {"id": "billing", "name": "Billing"},
                        {"id": "returns", "name": "Returns"},
                    ],
                }
            )
        )
        self.prompt("s1", "Fix the refund export.")
        with patch.dict(
            os.environ,
            {
                "MEMORY_STATE": self.env["MEMORY_STATE"],
                "MEMORY_CATALOG": str(self.catalog),
            },
        ):
            store = Store(self.main)
            reply = store.propose_aliases(
                "s1", "returns", ["billing export", "fix", "Refunds"]
            )
            self.assertEqual(reply["pending"], ["refunds"])
            self.assertEqual(
                [r["reason"] for r in reply["skipped"]],
                ["it overlaps domain billing", "it holds only generic words"],
            )
            again = store.propose_aliases("s1", "returns", ["refunds"])
            self.assertEqual(again["skipped"][0]["reason"], "it is already pending")
            store.propose_aliases("s1", "billing", ["refunds"])
            first, second = store.alias_proposals()
            store.decide_alias(first["id"], True)
            with self.assertRaisesRegex(ValueError, "overlaps domain returns"):
                store.decide_alias(second["id"], True)
            again = store.propose_aliases("s1", "returns", ["refunds"])
            self.assertEqual(again["skipped"][0]["reason"], "it is already accepted")

    def test_concurrent_promotes_keep_every_alias(self):
        self.prompt("s1", "Fix the tax rounding.")
        env = {
            "MEMORY_STATE": self.env["MEMORY_STATE"],
            "MEMORY_CATALOG": str(self.catalog),
        }
        with patch.dict(os.environ, env):
            store = Store(self.main)
            store.propose_aliases("s1", "billing", ["vat", "tax line", "invoice"])
            ids = [r["id"] for r in store.alias_proposals()]
            for i in ids:
                store.decide_alias(i, True)

            def promote(proposal):
                Store(self.main).promote_aliases([proposal])

            threads = [threading.Thread(target=promote, args=(i,)) for i in ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        aliases = json.loads(self.catalog.read_text())["domains"][0]["aliases"]
        self.assertEqual(sorted(aliases), ["invoice", "tax line", "vat"])

    def test_invalid_setting_writes_nothing_and_keeps_the_server(self):
        env = {**self.env, "MEMORY_DOMAIN_PROPOSALS": "yes"}
        request = {
            "cwd": str(self.main),
            "session_id": "bad",
            "turn_id": "turn",
            "prompt": "Fix the tax rounding.",
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request), env=env)
        self.assertEqual((run.returncode, run.stdout), (0, ""))
        self.assertIn("MEMORY_DOMAIN_PROPOSALS must be off or on", run.stderr)
        with patch.dict(os.environ, {"MEMORY_STATE": self.env["MEMORY_STATE"]}):
            tasks = Store(self.main).one("SELECT count(*) AS n FROM tasks")["n"]
        self.assertEqual(tasks, 0)
        saved, self.env = self.env, env
        try:
            names, _ = self.mcp_tools([])
        finally:
            self.env = saved
        self.assertEqual(
            names,
            {
                "recall",
                "submit",
                "inspect",
                "update_task_summary",
                "get_task_summary",
                "skip_memory",
                "record_milestone",
                "memory_health",
                "analyze_domains",
                "simulate_domains",
                "propose_sources",
                "review_stale",
                "preview_import",
                "preview_export",
            },
        )

    def test_setting_off_adds_no_request_and_no_tool(self):
        atomic(
            self.folder / SETTINGS_FILE,
            settings_text(
                "default",
                {
                    "MEMORY_CATALOG": str(self.catalog),
                    "MEMORY_DOMAIN_PROPOSALS": "off",
                },
            ),
        )
        self.assertNotIn(
            "No catalog domain matched", self.prompt("s1", "Fix the tax rounding.")
        )
        names, _ = self.mcp_tools([])
        self.assertNotIn("propose_aliases", names)


class IssueFirstTests(RepositoryFixture):
    """A task that starts with an issue key takes the domains of a later lookup."""

    def setUp(self):
        super().setUp()
        atomic(
            self.folder / SETTINGS_FILE,
            settings_text("default", {"MEMORY_CATALOG": str(self.catalog)}),
        )

    def prompt(self, session, turn, text):
        request = {
            "cwd": str(self.main),
            "session_id": session,
            "turn_id": turn,
            "prompt": text,
        }
        run = self.cli(self.main, "hook", stdin=json.dumps(request))
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"]

    def labels(self, task):
        store = Store(self.main, self.base / "state", vectors=False)
        self.addCleanup(store.db.close)
        row = store.db.execute("SELECT labels FROM tasks WHERE id=?", (task,))
        return json.loads(row.fetchone()[0])

    def test_an_issue_key_without_a_domain_asks_for_a_lookup_with_the_issue(self):
        text = self.prompt("s1", "t1", "Read APS-504 and pick its domains.")
        self.assertIn("If APS-504 is an issue key", text)
        self.assertIn("recall tool once with task s1", text)
        self.assertEqual(self.labels("s1")["scopes"], ["unknown"])

        run = self.cli(self.main, "recall", "s1", "Unify the billing rounding label.")
        self.assertEqual(run.returncode, 0, run.stderr)
        labels = self.labels("s1")
        self.assertEqual(
            (labels["scopes"], labels["scope_source"]), (["billing"], "recall")
        )
        self.assertNotIn("issue key", self.prompt("s1", "t2", "Close APS-504."))

    def test_the_issue_request_lists_the_domain_ids_for_a_tag(self):
        text = self.prompt("s1", "t1", "Read APS-504.")
        self.assertIn("If APS-504 is an issue key", text)
        self.assertIn("Catalog domain IDs: billing.", text)
        self.assertIn("add @domain(ID) to the query", text)

        self.catalog.write_text(json.dumps({"version": 1, "domains": []}))
        text = self.prompt("s2", "t1", "Read APS-505.")
        self.assertIn("If APS-505 is an issue key", text)
        self.assertNotIn("Catalog domain IDs", text)

    def test_a_tagged_agent_recall_labels_the_task_with_recall_tag(self):
        self.prompt("s1", "t1", "Read APS-504.")
        self.prompt("s2", "t1", "Read APS-505.")
        replies = mcp_calls(
            self.main,
            self.env,
            [
                (
                    "recall",
                    {"task": "s1", "query": "Rename the tax label @domain(nope)"},
                ),
                (
                    "recall",
                    {"task": "s1", "query": "Rename the tax label @domain(billing)"},
                ),
                ("recall", {"task": "s2", "query": "Fix the billing export."}),
            ],
        )
        self.assertEqual([error for error, _ in replies], [True, False, False])
        self.assertIn("Unknown domain ID.", replies[0][1])
        labels = self.labels("s1")
        self.assertEqual(
            (labels["scopes"], labels["scope_source"]), (["billing"], "recall_tag")
        )
        self.assertEqual(self.labels("s2")["scope_source"], "recall")
        report = json.loads(self.cli(self.main, "report").stdout)["tasks"]
        self.assertEqual(report["domains_from_recall"], 2)
        self.assertEqual(report["by_scope_source"], {"recall": 1, "recall_tag": 1})

    def test_no_issue_request_when_the_prompt_names_a_domain(self):
        text = self.prompt("s1", "t1", "Fix APS-504 in the billing export.")
        self.assertNotIn("issue key", text)
        self.assertEqual(self.labels("s1")["scopes"], ["billing"])

    def test_a_standard_name_is_not_an_issue_key(self):
        for name in ("UTF-8", "SHA-256", "ISO-8601", "CVE-2024-1234"):
            text = self.prompt(name, "t1", f"Read the notes about {name}.")
            self.assertNotIn("issue key", text, name)
        text = self.prompt("s1", "t1", "Read the UTF-8 notes of APS-504.")
        self.assertIn("If APS-504 is an issue key", text)

    def test_a_later_prompt_does_not_relabel_the_task(self):
        self.prompt("s1", "t1", "Read APS-504.")
        text = self.prompt("s1", "t2", "Fix APS-504 in the billing export.")
        self.assertNotIn("issue key", text)
        # A long session can change the topic. Only an agent recall relabels a task.
        self.assertEqual(self.labels("s1")["scopes"], ["unknown"])
        self.assertIn("issue key", self.prompt("s1", "t3", "Close APS-504."))

    def test_a_lookup_without_a_domain_keeps_the_task_without_one(self):
        self.prompt("s1", "t1", "Read APS-504.")
        run = self.cli(self.main, "recall", "s1", "Unify the recall label.")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.labels("s1")["scopes"], ["unknown"])

    def test_a_labeled_task_keeps_its_first_domains(self):
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "domains": [
                        {"id": "billing", "name": "Billing"},
                        {"id": "shipping", "name": "Shipping"},
                    ],
                }
            )
        )
        self.prompt("s1", "t1", "Fix the billing export.")
        run = self.cli(self.main, "recall", "s1", "Check the shipping label.")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.labels("s1")["scopes"], ["billing"])


class CatalogScopeRuleTests(unittest.TestCase):
    """The rules behind broad_domains and background_scoped_records."""

    NODES = {
        "app": {"name": "App", "background": True},
        "refunds": {"name": "Refunds"},
        "returns": {"name": "Returns"},
    }

    def test_a_broad_domain_needs_half_of_at_least_five_labeled_texts(self):
        four = [["refunds"]] * 4
        self.assertEqual(broad_domains(self.NODES, four), [])
        # Unmatched texts do not count, and a background domain is never broad.
        five = [*four, ["returns", "app"], ["unknown"]]
        self.assertEqual(
            broad_domains(self.NODES, five),
            [{"domain": "refunds", "labeled": 4, "texts": 5}],
        )
        under_half = [["refunds"]] * 2 + [["returns"]] * 3
        self.assertEqual(
            [d["domain"] for d in broad_domains(self.NODES, under_half)], ["returns"]
        )

    def test_a_crowded_domain_holds_half_of_at_least_five_active_records(self):
        four = [["refunds"]] * 4
        self.assertEqual(crowded_domains(self.NODES, four), [])
        # A background domain is never crowded.
        six = [*four, ["returns", "app"], ["app"]]
        self.assertEqual(
            crowded_domains(self.NODES, six),
            [{"domain": "refunds", "records": 4, "active": 6}],
        )

    def test_a_record_with_a_removed_domain_gets_no_suggestion(self):
        records = [
            (1, ["app", "refunds"]),
            (2, ["app"]),
            (3, ["app", "removed"]),
            (4, ["unknown"]),
        ]
        self.assertEqual(
            background_scoped_records(self.NODES, records),
            [
                {
                    "memory": 1,
                    "scopes": ["app", "refunds"],
                    "suggested_scopes": ["refunds"],
                }
            ],
        )


class CatalogCheckTests(RepositoryFixture):
    """catalog-check, the warning about a hidden catalog, and the command path."""

    FAMILY = {
        "version": 1,
        "domains": [
            {"id": "billing", "name": "Billing"},
            {
                "id": "refunds",
                "parent": "billing",
                "name": "Refunds",
                "aliases": ["billing refund"],
            },
            {"id": "returns", "name": "Returns", "aliases": ["billing export"]},
        ],
    }

    def setUp(self):
        super().setUp()
        self.catalog.write_text(json.dumps(self.FAMILY))
        self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(self.catalog)
        )

    def test_overlaps_prompts_and_recent_tasks(self):
        for session, text in (
            ("a", "Fix the billing rounding."),
            ("b", "Fix the tax line."),
        ):
            request = {
                "cwd": str(self.main),
                "session_id": session,
                "turn_id": "t",
                "prompt": text,
            }
            self.cli(self.main, "hook", stdin=json.dumps(request))
        run = self.cli(
            self.main, "catalog-check", "--prompt", "Refund a billing charge."
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["domains"], 3)
        # A child alias with the parent word is expected. Another domain is not.
        self.assertEqual(
            report["overlaps"],
            [
                {"domain": "billing", "alias": "Billing", "also_labels": "returns"},
                {
                    "domain": "returns",
                    "alias": "billing export",
                    "also_labels": "billing",
                },
            ],
        )
        # The child alias matched, and the prompt names billing in no other words.
        self.assertEqual(report["prompts"][0]["scopes"], ["refunds"])
        self.assertEqual(
            report["recent"],
            {"tasks": 2, "unmatched": 1, "unmatched_prompts": ["Fix the tax line."]},
        )

    def test_a_broad_domain_and_records_that_keep_a_background_scope(self):
        catalog = {
            "version": 1,
            "domains": [
                {"id": "app", "name": "App", "aliases": ["app"]},
                {"id": "refunds", "name": "Refunds"},
                {"id": "returns", "name": "Returns"},
                {"id": "quotes", "name": "Quotes"},
            ],
        }
        self.catalog.write_text(json.dumps(catalog))
        prompts = (
            "Fix the app refunds rounding.",
            "Show app returns in a list.",
            "Add app quotes.",
            "Sort the app returns.",
        )
        for session, text in enumerate(prompts):
            request = {
                "cwd": str(self.main),
                "session_id": f"s{session}",
                "turn_id": "t",
                "prompt": text,
            }
            self.cli(self.main, "hook", stdin=json.dumps(request))
        env = {
            "MEMORY_STATE": self.env["MEMORY_STATE"],
            "MEMORY_CATALOG": str(self.catalog),
        }
        with patch.dict(os.environ, env):
            store = Store(self.main)
            store.start("r", "Round refunds.")
            memory = store.submit(
                "r", "The app rounds refunds to cents.", "Seen.", ["app", "refunds"]
            )["id"]
            store.close()

        # The four prompts and the record text each name app, beside a feature.
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(
            report["broad_domains"], [{"domain": "app", "labeled": 5, "texts": 5}]
        )
        self.assertEqual(report["background_scoped_records"], [])
        with patch.dict(os.environ, env):
            line = reminder(Store(self.main))
        self.assertIn("domains that label most tasks: app", line)

        catalog["domains"][0]["background"] = True
        self.catalog.write_text(json.dumps(catalog))
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(report["broad_domains"], [])
        # The stored scopes keep app, so a task about app alone recalls the record.
        self.assertEqual(
            report["background_scoped_records"],
            [
                {
                    "memory": memory,
                    "scopes": ["app", "refunds"],
                    "suggested_scopes": ["refunds"],
                }
            ],
        )
        with patch.dict(os.environ, env):
            line = reminder(Store(self.main))
        self.assertNotIn("domains that label most tasks", line)
        self.assertIn("1 records keep a background scope", line)

        self.cli(self.main, "scope", str(memory), "refunds")
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(report["background_scoped_records"], [])

    def test_child_alias_with_the_parent_word_is_accepted(self):
        request = {
            "cwd": str(self.main),
            "session_id": "a",
            "turn_id": "t",
            "prompt": "Fix x.",
        }
        self.cli(self.main, "hook", stdin=json.dumps(request))
        env = {
            "MEMORY_STATE": self.env["MEMORY_STATE"],
            "MEMORY_CATALOG": str(self.catalog),
        }
        with patch.dict(os.environ, env):
            reply = Store(self.main).propose_aliases(
                "a", "refunds", ["billing credit note"]
            )
        self.assertEqual(reply["pending"], ["billing credit note"])

    def test_family_overlap_only_in_the_safe_direction(self):
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "domains": [
                        {"id": "payments", "name": "Payment processing"},
                        {
                            "id": "refunds",
                            "parent": "payments",
                            "name": "Refunds",
                            "aliases": ["payment"],
                        },
                        {"id": "store", "name": "Persistence"},
                        {"id": "cache", "name": "Cache", "aliases": ["store"]},
                    ],
                }
            )
        )
        overlaps = catalog_overlaps(read_catalog(self.catalog))
        self.assertIn(
            {"domain": "refunds", "alias": "payment", "also_labels": "payments"},
            overlaps,
        )
        self.assertIn(
            {"domain": "cache", "alias": "store", "also_labels": "store"}, overlaps
        )

    def test_tags_and_mcp_searches_do_not_confuse_recent_prompts(self):
        request = {
            "cwd": str(self.main),
            "session_id": "a",
            "turn_id": "t",
            "prompt": "Fix the @domain(billing) tax line.",
        }
        self.cli(self.main, "hook", stdin=json.dumps(request))
        env = {
            "MEMORY_STATE": self.env["MEMORY_STATE"],
            "MEMORY_CATALOG": str(self.catalog),
        }
        with patch.dict(os.environ, env):
            store = Store(self.main)
            store.start("b", "Authentication tokens expire early")
            store.recall("b", "billing refund")
        self.catalog.write_text(
            json.dumps(CATALOG | {"domains": [{"id": "x", "name": "X"}]})
        )
        run = self.cli(self.main, "catalog-check", "--prompt", "see @domain(nope)")
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["prompts"][0]["scopes"], ["unknown"])
        self.assertEqual(report["recent"]["tasks"], 1)
        self.assertEqual(
            report["recent"]["unmatched_prompts"],
            ["Fix the @domain(billing) tax line."],
        )

    def test_no_warning_for_the_same_file_or_a_deleted_catalog(self):
        (self.main / ".memory").mkdir()
        tracked = self.main / ".memory/domains.json"
        tracked.write_text(json.dumps(CATALOG))
        git("-C", str(self.main), "add", ".memory/domains.json")
        git("-C", str(self.main), "commit", "-q", "-m", "Catalog")
        run = self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(tracked)
        )
        self.assertNotIn("warnings", json.loads(run.stdout))
        self.cli(
            self.main, "install", "--profile", "default", "--catalog", str(self.catalog)
        )
        tracked.unlink()
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual(doctor["warnings"], [])

    def test_coverage_of_modules_and_module_aliases(self):
        for name in (
            "pkg/billing.py",
            "pkg/ledger.py",
            "pkg/models.py",
            "tests/test_x.py",
        ):
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        git("-C", str(self.main), "add", ".")
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "shared_modules": ["models", "gone"],
                    "domains": [
                        {
                            "id": "billing",
                            "name": "Billing",
                            "aliases": ["old_invoices"],
                        },
                    ],
                }
            )
        )
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(report["uncovered_modules"], ["pkg/ledger.py"])
        self.assertEqual(
            report["stale_module_aliases"],
            [{"domain": "billing", "alias": "old_invoices"}],
        )
        self.assertEqual(report["stale_shared_modules"], ["gone"])

    def test_a_stale_alias_for_a_file_of_each_type(self):
        for name in (
            "pkg/ledger.py",
            "web/price_rules.ts",
            "infra/network_rules.tf",
            "infra/config_file.yaml",
        ):
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        git("-C", str(self.main), "add", ".")
        aliases = ["price_rules", "network_rules", "old_ledger", "old_rates", "old_net"]
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "shared_modules": ["ledger"],
                    "domains": [
                        {"id": "web", "name": "Web", "aliases": aliases},
                        {"id": "infra", "name": "Infra", "aliases": ["config_file"]},
                    ],
                }
            )
        )
        # A file of a removed module of each type leaves its alias stale.
        for name in ("pkg/old_ledger.py", "web/old_rates.ts", "infra/old_net.tf"):
            (self.main / name).write_text("x\n")
        git("-C", str(self.main), "add", ".")
        # A configuration file is not a source file, so its name does not count.
        config = {"domain": "infra", "alias": "config_file"}
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(report["stale_module_aliases"], [config])
        git("-C", str(self.main), "rm", "-qf", "pkg/old_ledger.py", "web/old_rates.ts")
        git("-C", str(self.main), "rm", "-qf", "infra/old_net.tf")
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(
            report["stale_module_aliases"],
            [
                {"domain": "web", "alias": "old_ledger"},
                {"domain": "web", "alias": "old_rates"},
                {"domain": "web", "alias": "old_net"},
                config,
            ],
        )

    def test_coverage_compares_names_like_the_classifier(self):
        for name in (
            "pkg/Foo_Bar.py",
            "pkg/Ledger.py",
            "scripts/run_eval.py",
            "pkg/shared_models/__init__.py",
            "pkg/shared_models/user.py",
        ):
            path = self.main / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        git("-C", str(self.main), "add", ".")
        self.catalog.write_text(
            json.dumps(
                {
                    "version": 1,
                    "shared_modules": ["ledger", "shared_models"],
                    "domains": [
                        {"id": "x", "name": "X", "aliases": ["foo_bar", "run_eval"]},
                    ],
                }
            )
        )
        report = json.loads(self.cli(self.main, "catalog-check").stdout)
        self.assertEqual(
            (
                report["uncovered_modules"],
                report["stale_module_aliases"],
                report["stale_shared_modules"],
            ),
            ([], [], []),
        )

    def test_shared_modules_must_be_names(self):
        self.catalog.write_text(
            json.dumps({"version": 1, "shared_modules": "x", "domains": []})
        )
        run = self.cli(self.main, "catalog-check")
        self.assertEqual(run.returncode, 1)
        self.assertIn("shared_modules must be a list", run.stderr)

    def test_unreadable_catalog_is_a_message(self):
        self.catalog.write_text(json.dumps({"version": 1, "domains": [{"id": "x"}]}))
        run = self.cli(self.main, "catalog-check")
        self.assertEqual(run.returncode, 1)
        self.assertIn("mem-construct catalog-check: cannot open the store", run.stderr)
        self.assertIn(f"{self.catalog} is not valid: Each domain needs", run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        run = self.cli(self.main, "doctor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Each domain needs", json.loads(run.stdout)["store_error"])

    def test_setting_that_hides_the_tracked_catalog_warns(self):
        (self.main / ".memory").mkdir()
        (self.main / ".memory/domains.json").write_text(json.dumps(CATALOG))
        git("-C", str(self.main), "add", ".memory/domains.json")
        git("-C", str(self.main), "commit", "-q", "-m", "Catalog")
        run = self.cli(self.main, "install", "--profile", "default")
        self.assertIn(
            "ignores the tracked catalog", json.loads(run.stdout)["warnings"][0]
        )
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertIn("--no-catalog", doctor["warnings"][0])
        run = self.cli(self.main, "install", "--profile", "default", "--no-catalog")
        self.assertNotIn("warnings", json.loads(run.stdout))
        doctor = json.loads(self.cli(self.main, "doctor").stdout)
        self.assertEqual((doctor["warnings"], doctor["domains"]), ([], ["billing"]))

    def test_doctor_checks_the_command_on_path(self):
        home = self.base / "home"
        folder = home / ".local/bin"
        link = folder / "mem-construct"
        env = {**self.env, "HOME": str(home), "PATH": f"/usr/bin{os.pathsep}/bin"}

        def doctor():
            return json.loads(self.cli(self.main, "doctor", env=env).stdout)

        # The suggested install keeps the agents of this worktree. setUp installed
        # Codex, so remove it to leave Claude Code alone.
        self.cli(self.main, "uninstall", "--agent", "codex", env=env)
        self.cli(self.main, "install", "--agent", "claude", env=env)
        state = doctor()
        self.assertFalse(state["command_on_path"])
        self.assertIn("install --agent claude --link-command", state["command_hint"])

        run = self.cli(
            self.main, "install", "--agent", "claude", "--link-command", env=env
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(list((self.main / ".codex").glob("*")), [])
        self.assertEqual(doctor()["command_hint"], f"Add {folder} to PATH.")

        env["PATH"] = f"~/.local/bin{os.pathsep}/usr/bin"
        self.assertIn("literal ~", doctor()["command_hint"])

        env["PATH"] = f"{folder}{os.pathsep}/usr/bin{os.pathsep}/bin"
        state = doctor()
        self.assertTrue(state["command_on_path"])
        self.assertNotIn("command_hint", state)
        self.assertEqual(
            json.loads(run.stdout)["links"],
            [str(link), str(folder / "memc")],
        )
        venv = Path(sys.executable).parent
        for name in ("mem-construct", "memc"):
            self.assertEqual((folder / name).resolve(), (venv / name).resolve())

        # Both names must run this install. The full name alone is not enough.
        (folder / "memc").unlink()
        state = doctor()
        self.assertFalse(state["command_on_path"])
        self.assertIn("--link-command", state["command_hint"])
        run = self.cli(
            self.main, "install", "--agent", "claude", "--link-command", env=env
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(doctor()["command_on_path"])

        link.unlink()
        link.symlink_to(self.base / "moved-venv/bin/mem-construct")
        self.assertIn("is a broken link. Remove it", doctor()["command_hint"])

        link.unlink()
        other = self.base / "other-venv/bin/mem-construct"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        link.symlink_to(other)
        env["PATH"] = f"/usr/bin{os.pathsep}/bin"
        self.assertIn("links to another install", doctor()["command_hint"])
        env["PATH"] = f"{folder}{os.pathsep}/usr/bin"
        self.assertIn("a different installation", doctor()["command_hint"])

    def test_install_and_doctor_name_the_command(self):
        run = self.cli(self.main, "install")
        command = json.loads(run.stdout)["command"]
        self.assertEqual(
            command, json.loads(self.cli(self.main, "doctor").stdout)["command"]
        )
        version = subprocess.run(
            [*shlex.split(command), "--project", str(self.main), "doctor"],
            capture_output=True,
            env=self.env,
        )
        self.assertEqual(version.returncode, 0, version.stderr)


class ApplySettingsTests(unittest.TestCase):
    def test_saved_profiles_keep_the_version_one_summary_key(self):
        for profile, values in PROFILES.items():
            saved = json.loads(settings_text(profile, values))["settings"]
            self.assertEqual(saved["MEMORY_AGENT_VERDICTS"], "on")
            self.assertNotIn("MEMORY_TASK_SUMMARIES", saved)
            self.assertIn("MEMORY_TASK_SUMMARIES", values)

    def test_summary_error_identifies_the_invalid_environment_key(self):
        old, new = "MEMORY_AGENT_VERDICTS", "MEMORY_TASK_SUMMARIES"
        with patch.dict(os.environ, {old: "yes"}):
            os.environ.pop(new, None)
            with self.assertRaisesRegex(ValueError, old):
                change_reviews_setting()
            os.environ[new] = "invalid"
            with self.assertRaisesRegex(ValueError, new):
                change_reviews_setting()

    def test_summary_setting_alias_precedence(self):
        old, new = "MEMORY_AGENT_VERDICTS", "MEMORY_TASK_SUMMARIES"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            git("init", "-q", str(root))
            state = root / "state"
            path = store_folder(root, state) / SETTINGS_FILE
            for file, env, expected in (
                ({old: "off"}, {}, False),
                ({old: "on", new: "off"}, {}, False),
                ({new: "on"}, {old: "off"}, False),
                ({old: "on"}, {old: "on", new: "off"}, False),
                ({old: "off"}, {new: "on"}, True),
            ):
                with patch.dict(os.environ):
                    os.environ.pop(old, None)
                    os.environ.pop(new, None)
                    os.environ.update(env)
                    atomic(
                        path,
                        json.dumps(
                            {"version": 1, "profile": "default", "settings": file}
                        ),
                    )
                    apply_settings(root, state)
                    self.assertEqual(change_reviews_setting(), expected)

    def test_environment_wins_and_only_file_values_are_returned(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        git("init", "-q", str(base / "repo"))
        state = base / "state"
        folder = store_folder(base / "repo", state)
        atomic(
            folder / SETTINGS_FILE,
            settings_text(
                "guarded",
                {"MEMORY_RECALL_TOKEN_BUDGET": "1024", "MEMORY_DOMAIN_PROPOSALS": "on"},
            ),
        )
        with patch.dict(os.environ, {"MEMORY_RECALL_TOKEN_BUDGET": "512"}):
            os.environ.pop("MEMORY_DOMAIN_PROPOSALS", None)
            self.assertEqual(
                apply_settings(base / "repo", state), {"MEMORY_DOMAIN_PROPOSALS": "on"}
            )
            self.assertEqual(os.environ["MEMORY_RECALL_TOKEN_BUDGET"], "512")
            self.assertEqual(os.environ["MEMORY_DOMAIN_PROPOSALS"], "on")
            # A second read sets nothing new.
            self.assertEqual(apply_settings(base / "repo", state), {})


if __name__ == "__main__":
    unittest.main()
