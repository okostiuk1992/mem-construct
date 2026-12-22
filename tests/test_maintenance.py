"""Run stale checks and place modules in the catalog through the raw requests of memc ui."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_ui import ServerFixture

from mem_construct.memory.infrastructure.check_process import (
    CheckStoppedError,
    UnattendedRun,
    run_saved_check,
)
from mem_construct.memory.interface.review import plan_stale_checks, stale_checks
from mem_construct.ui.interface import check_runs
from mem_construct.ui.interface.requests import HTTPProblem
from mem_construct.ui.interface.server import UIServer


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.check_output(
        ["git", "-C", str(root), *identity, *args], text=True
    ).strip()


class MaintenanceTests(ServerFixture):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "ledger.py").write_text("RATE = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "init")

    def stale(self, text: str, command: list[str]) -> int:
        """Save an active memory whose check ran on an unknown commit."""
        memory = self.candidate(text)
        self.s.edit(memory, "verify", "Checked.")
        self.s.save_check(memory, command)
        with self.s.db:
            self.s.db.execute(
                "UPDATE checks SET revision='0123' WHERE memory=?", (memory,)
            )
        return memory

    def maintenance(self) -> dict:
        return self.api("GET", "health").json()["maintenance"]

    def finished_run(self) -> dict:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            run = self.api("GET", "checks/run").json()["run"]
            if run and not run["running"]:
                return run
            time.sleep(0.05)
        self.fail("The run did not end.")

    def wait_for(self, path: Path) -> None:
        deadline = time.monotonic() + 10
        while not path.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def poll(self) -> None:
        """Ask for the projects as the menu bar app does, without the cached counts."""
        self.server.project_work_counts.clear()
        projects = self.request("GET", "api/projects").json()
        self.assertEqual([p["open_reviews_error"] for p in projects], [None])

    def test_a_confirmed_run_executes_each_command_once(self) -> None:
        first = self.stale("Refunds round down.", self.marking())
        second = self.stale("Fees round up.", self.marking())
        failing = self.stale("Taxes round up.", self.marking(3))
        checks = self.maintenance()["checks"]
        self.assertEqual(
            [item["memories"] for item in checks["commands"]],
            [[first, second], [failing]],
        )
        started = self.api("POST", "checks/run", {"version": checks["version"]})
        self.assertEqual(started.status, 202)
        run = self.finished_run()
        self.assertEqual((run["passed"], run["failed"], run["problems"]), (1, 1, []))
        self.assertEqual(self.marker.read_text(), "xx")
        self.assertEqual(self.s.latest_check_failure(failing)["exit_code"], 3)
        left = self.maintenance()["checks"]["commands"]
        self.assertEqual([item["memories"] for item in left], [[failing]])

    def test_a_changed_list_needs_a_new_confirmation(self) -> None:
        self.stale("Refunds round down.", self.marking())
        version = self.maintenance()["checks"]["version"]
        self.stale("Fees round up.", self.marking(3))
        self.assertEqual(
            self.api("POST", "checks/run", {"version": version}).status, 409
        )
        self.assertEqual(self.api("POST", "checks/run", {}).status, 400)
        self.assertFalse(self.marker.exists())

    def test_a_check_without_a_result_keeps_the_earlier_one(self) -> None:
        memory = self.stale("Refunds round down.", ["no-such-program"])
        slow = self.stale(
            "Fees round up.", [sys.executable, "-c", "import time; time.sleep(60)"]
        )
        version = self.maintenance()["checks"]["version"]
        with patch.object(check_runs, "CHECK_TIMEOUT_SECONDS", 0.5):
            self.api("POST", "checks/run", {"version": version})
            run = self.finished_run()
        self.assertEqual((run["passed"], run["failed"]), (0, 0))
        self.assertEqual(len(run["problems"]), 2)
        self.assertIsNone(self.s.latest_check_failure(memory))
        self.assertIsNone(self.s.latest_check_failure(slow))

    def test_a_new_commit_during_the_run_discards_the_result(self) -> None:
        commit = [
            *("git", "-c", "user.name=t", "-c", "user.email=t@example.com"),
            *("commit", "-q", "--allow-empty", "-m", "next"),
        ]
        self.stale("Refunds round down.", commit)
        version = self.maintenance()["checks"]["version"]
        self.api("POST", "checks/run", {"version": version})
        run = self.finished_run()
        self.assertEqual(run["passed"], 0)
        self.assertIn("The commit changed", run["problems"][0])
        self.assertTrue(self.maintenance()["checks"]["commands"])

    def test_an_automatic_run_needs_the_preference_and_a_clean_worktree(self) -> None:
        self.stale("Refunds round down.", self.marking(1))
        self.poll()
        self.assertIsNone(self.maintenance()["run"])
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        (self.root / "ledger.py").write_text("RATE = 2\n")
        self.poll()
        self.assertIsNone(self.maintenance()["run"])
        git(self.root, "checkout", "-q", "ledger.py")
        self.poll()
        self.assertTrue(self.finished_run()["automatic"])
        self.assertEqual(self.marker.read_text(), "x")
        # The failed check waits for the user, also after another commit.
        self.poll()
        git(self.root, "commit", "-q", "--allow-empty", "-m", "next")
        self.poll()
        self.finished_run()
        self.assertEqual(self.marker.read_text(), "x")

    def test_a_server_that_exits_stops_the_check(self) -> None:
        pid_file = self.base / "pid"
        script = (
            f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid()));"
            "time.sleep(60)"
        )
        self.stale("Refunds round down.", [sys.executable, "-c", script])
        version = self.maintenance()["checks"]["version"]
        for number, status in ((signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, 0)):
            pid_file.unlink(missing_ok=True)
            with subprocess.Popen(
                [sys.executable, "-m", "mem_construct.cli", "ui", "--no-browser"],
                cwd=self.root,
                stdout=subprocess.PIPE,
                text=True,
            ) as process:
                self.addCleanup(process.kill)
                assert process.stdout is not None
                url = process.stdout.readline().split(": ", 1)[1].split("#")[0].strip()
                request = urllib.request.Request(
                    f"{url}api/projects/{self.digest}/checks/run",
                    json.dumps({"version": version}).encode(),
                    {"Content-Type": "application/json"},
                )
                urllib.request.urlopen(request, timeout=10).close()
                deadline = time.monotonic() + 10
                while not (pid_file.exists() and pid_file.read_text()):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                process.send_signal(number)
                self.assertEqual(process.wait(timeout=10), status)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)

    def test_a_stopped_server_starts_no_check(self) -> None:
        self.stale("Refunds round down.", self.marking())
        version = self.maintenance()["checks"]["version"]
        stopping = threading.Event()
        stopping.set()
        with self.assertRaises(CheckStoppedError):
            run_saved_check(
                self.marking(),
                self.root,
                lambda _: None,
                unattended=UnattendedRun(os.environ, 5, stopping),
            )
        self.server.check_runs.stop()
        reply = self.api("POST", "checks/run", {"version": version})
        self.assertEqual(reply.status, 409)
        self.assertFalse(self.marker.exists())

    def test_the_background_status_leaves_the_git_index_alone(self) -> None:
        index = self.root / ".git/index"
        os.utime(self.root / "ledger.py", (1, 1))
        before = index.read_bytes()
        self.assertFalse(check_runs.has_changes(self.root))
        self.assertEqual(index.read_bytes(), before)

    def test_a_changed_source_stops_the_next_command(self) -> None:
        change = "import time; open('ledger.py', 'a').write('x'); time.sleep(60)"
        self.stale("Refunds round down.", [sys.executable, "-c", change])
        self.stale("Fees round up.", self.marking())
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        with patch.object(check_runs, "CHECK_TIMEOUT_SECONDS", 0.7):
            self.poll()
            run = self.finished_run()
        self.assertEqual((run["finished"], run["passed"]), (1, 0))
        self.assertIn("Tracked files changed", run["problems"][-1])
        self.assertFalse(self.marker.exists())

    def test_a_commit_gets_one_automatic_run_after_a_branch_change(self) -> None:
        self.stale("Refunds round down.", self.marking())
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        first = git(self.root, "rev-parse", "HEAD")
        self.poll()
        self.finished_run()
        git(self.root, "commit", "-q", "--allow-empty", "-m", "next")
        for head, runs in (("HEAD", "xx"), (first, "xx")):
            git(self.root, "checkout", "-q", head)
            with self.s.db:
                self.s.db.execute("UPDATE checks SET revision='0123'")
            self.poll()
            self.finished_run()
            self.assertEqual(self.marker.read_text(), runs)

    def test_a_stop_ends_the_processes_that_outlive_the_command(self) -> None:
        late = self.base / "late"
        child = f"import time; time.sleep(2); open({str(late)!r}, 'w')"
        script = (
            f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]);"
            "print('ready', flush=True)"
        )
        stopping = threading.Event()

        def stop_after_exit(_: bytes) -> None:
            threading.Timer(0.4, stopping.set).start()

        with self.assertRaises(CheckStoppedError):
            run_saved_check(
                [sys.executable, "-c", script],
                self.root,
                stop_after_exit,
                unattended=UnattendedRun(os.environ, 30, stopping),
            )
        time.sleep(2)
        self.assertFalse(late.exists())

    def test_a_failed_history_query_marks_no_check_as_stale(self) -> None:
        self.stale("Refunds round down.", self.marking())
        real = subprocess.run

        def refuse(command: list[str], *args: Any, **kwargs: Any) -> Any:
            if "rev-list" in command:
                command = ["git", "no-such-command"]
            return real(command, *args, **kwargs)

        with patch.object(subprocess, "run", refuse):
            with self.assertRaises(subprocess.CalledProcessError):
                stale_checks(self.s)
            # The Health center still opens and names the problem.
            checks = self.maintenance()["checks"]
        self.assertEqual(checks["commands"], [])
        self.assertIn("no-such-command", checks["error"])

    def test_a_module_that_another_process_placed_is_refused(self) -> None:
        self.s.assign_module("ledger.py", "r")
        with self.assertRaises(ValueError):
            self.s.assign_module("ledger.py", None)
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        self.assertNotIn("shared_modules", catalog)

    def test_a_plan_uses_one_commit(self) -> None:
        self.stale("Refunds round down.", self.marking())
        first = git(self.root, "rev-parse", "HEAD")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "next")
        second = git(self.root, "rev-parse", "HEAD")
        with self.s.db:
            self.s.db.execute("UPDATE checks SET revision=?", (second,))
        # The branch changes from the first commit to the second one after the plan starts.
        with patch.object(self.s, "head", side_effect=[first, second, second]):
            plan = plan_stale_checks(self.s)
        self.assertEqual(plan["head"], first)
        self.assertEqual(len(plan["commands"]), 1)

    def test_a_check_that_changes_before_its_turn_does_not_run(self) -> None:
        started = self.base / "started"
        wait = f"import time; open({str(started)!r}, 'w'); time.sleep(2)"
        self.stale("Refunds round down.", [sys.executable, "-c", wait])
        edited = self.stale("Fees round up.", self.marking())
        failed = self.stale("Taxes round up.", self.marking(3))
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        self.poll()
        self.wait_for(started)
        self.s.save_check(edited, [sys.executable, "-c", "pass"])
        self.s.record_recheck(
            failed,
            self.marking(3),
            self.s.inspect(failed)["record_version"],
            exit_code=3,
        )
        run = self.finished_run()
        self.assertEqual((run["finished"], run["passed"], run["failed"]), (3, 1, 0))
        self.assertIn(f"did not run for #{edited}", run["problems"][0])
        self.assertIn(f"did not run for #{failed}", run["problems"][1])
        self.assertFalse(self.marker.exists())

    def test_an_empty_plan_keeps_the_automatic_run_of_the_commit(self) -> None:
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        self.poll()
        self.assertIsNone(self.maintenance()["run"])
        self.stale("Refunds round down.", self.marking())
        self.poll()
        self.assertEqual(self.finished_run()["passed"], 1)

    def test_a_run_that_stops_before_its_first_command_keeps_the_commit(self) -> None:
        self.stale("Refunds round down.", self.marking())
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        # The file changes after the plan and before the first command.
        with patch.object(check_runs, "has_changes", side_effect=[False, True]):
            self.poll()
            self.assertIn("Tracked files changed", self.finished_run()["problems"][0])
        self.assertFalse(self.marker.exists())
        self.poll()
        self.assertEqual(self.finished_run()["passed"], 1)

    def test_a_thread_that_does_not_start_blocks_no_later_run(self) -> None:
        self.stale("Refunds round down.", self.marking())
        version = self.maintenance()["checks"]["version"]
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("full")):
            with self.assertRaises(RuntimeError):
                self.server.check_runs.start(self.digest, version)
        self.server.check_runs.start(self.digest, version)
        self.assertEqual(self.finished_run()["passed"], 1)

    def test_a_selector_failure_leaves_no_process(self) -> None:
        with patch("selectors.DefaultSelector", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                run_saved_check(
                    self.marking(),
                    self.root,
                    lambda _: None,
                    unattended=UnattendedRun(os.environ, 30, threading.Event()),
                )
        time.sleep(0.5)
        self.assertFalse(self.marker.exists())

    def test_a_finished_check_leaves_no_process(self) -> None:
        late = self.base / "late"
        child = f"import time; time.sleep(2); open({str(late)!r}, 'w')"
        script = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}])"
        code, _ = run_saved_check(
            [sys.executable, "-c", script],
            self.root,
            lambda _: None,
            unattended=UnattendedRun(os.environ, 30, threading.Event()),
        )
        self.assertEqual(code, 0)
        time.sleep(2)
        self.assertFalse(late.exists())

    def test_two_servers_share_one_automatic_run(self) -> None:
        self.stale("Refunds round down.", [sys.executable, "-c", self.slow_mark()])
        self.api("POST", "preferences", {"autoStaleChecks": "on"})
        other = UIServer(self.base / "state")
        self.addCleanup(other.server_close)
        self.poll()
        version = self.maintenance()["checks"]["version"]
        with self.assertRaises(HTTPProblem):
            other.check_runs.start(self.digest, version)
        with other.open_store(self.digest, vectors=False) as store:
            other.check_runs.start_automatic(self.digest, store)
        self.assertEqual(self.finished_run()["problems"], [])
        # The commit had its run, so a new server does not repeat it.
        with self.s.db:
            self.s.db.execute("UPDATE checks SET revision='0123'")
        with other.open_store(self.digest, vectors=False) as store:
            other.check_runs.start_automatic(self.digest, store)
        self.assertIsNone(other.check_runs.progress(self.digest))
        self.assertEqual(self.marker.read_text(), "x")

    def slow_mark(self) -> str:
        return f"import time; open({str(self.marker)!r}, 'a').write('x'); time.sleep(2)"

    def test_a_memory_that_changes_during_the_run_keeps_no_result(self) -> None:
        memory = self.stale(
            "Refunds round down.", [sys.executable, "-c", self.slow_mark()]
        )
        version = self.maintenance()["checks"]["version"]
        self.api("POST", "checks/run", {"version": version})
        self.wait_for(self.marker)
        self.s.edit(memory, "verify", "Checked again.")
        run = self.finished_run()
        self.assertEqual((run["passed"], run["failed"]), (0, 0))
        self.assertIn(f"not saved for #{memory}", run["problems"][0])

    def test_bad_preferences_do_not_hide_the_work_counts(self) -> None:
        (self.s.folder / "ui-preferences.json").write_text('{"unknown": 1}')
        self.poll()
        self.assertIn("did not start", self.maintenance()["run"]["problems"][0])

    def test_a_time_limit_stops_the_processes_of_the_check(self) -> None:
        late = self.base / "late"
        child = f"import time; time.sleep(1.5); open({str(late)!r}, 'w')"
        script = (
            "import subprocess, sys, time;"
            f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)"
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            run_saved_check(
                [sys.executable, "-c", script],
                self.root,
                lambda _: None,
                unattended=UnattendedRun(os.environ, 0.7, threading.Event()),
            )
        time.sleep(1.5)
        self.assertFalse(late.exists())

    def test_a_module_takes_a_domain_or_becomes_shared(self) -> None:
        catalog = self.root / ".memory/domains.json"
        self.assertEqual(self.maintenance()["uncovered_modules"], ["ledger.py"])
        body = {"module": "ledger.py", "domain": "r"}
        for refused in (
            {"module": "ledger.py"},
            {**body, "domain": ""},
            {**body, "domain": "gone"},
            {**body, "module": "other.py"},
        ):
            self.assertEqual(
                self.api("POST", "catalog/modules/assign", refused).status, 400
            )
        self.assertEqual(self.api("POST", "catalog/modules/assign", body).status, 200)
        domains = json.loads(catalog.read_text())["domains"]
        self.assertIn("ledger", next(d for d in domains if d["id"] == "r")["aliases"])
        self.assertEqual(self.maintenance()["uncovered_modules"], [])

        (self.root / "common_rows.py").write_text("ROWS = 1\n")
        git(self.root, "add", "common_rows.py")
        shared = {"module": "common_rows.py", "domain": None}
        self.assertEqual(self.api("POST", "catalog/modules/assign", shared).status, 200)
        self.assertEqual(
            json.loads(catalog.read_text())["shared_modules"], ["common_rows"]
        )
        self.assertEqual(self.maintenance()["uncovered_modules"], [])

    def test_the_judge_reads_the_committed_module_and_changes_nothing(self) -> None:
        log = self.base / "codex.json"
        codex = self.base / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, log=str(log)))
        codex.chmod(0o755)
        catalog = (self.root / ".memory/domains.json").read_text()
        answer = {"suggestions": [{"id": "r", "reason": "It holds the rate."}]}
        with patch.dict(
            os.environ,
            {
                "MEMORY_JUDGE_PROVIDER": "codex",
                "MEMORY_JUDGE_CODEX": str(codex),
                "FAKE_CODEX_DOMAINS": json.dumps(answer),
            },
        ):
            reply = self.api("POST", "catalog/modules/suggest", {"module": "ledger.py"})
        self.assertEqual(reply.json(), answer)
        self.assertIn("RATE = 1", json.loads(log.read_text())["prompt"])
        self.assertEqual((self.root / ".memory/domains.json").read_text(), catalog)
