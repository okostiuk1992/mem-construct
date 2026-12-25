"""Place modules in the catalog through the raw requests of memc ui."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_ui import IDLE_CATALOG_RUN, ServerFixture

from mem_construct.agents.application.tidy_catalog import apply_safe_items
from mem_construct.classification.domain.catalog import classify
from mem_construct.classification.domain.changes import DomainMerge
from mem_construct.classification.domain.modules import ModuleSuggestion, NewDomain
from mem_construct.classification.infrastructure.catalog_files import tracked_code_files
from mem_construct.memory.application.store_modules import (
    UNPLACED_MODULES_MAX,
    ModuleStore,
)
from mem_construct.ui.infrastructure.projects import view_preferences
from mem_construct.ui.interface.background_checks import CHECK_RUNS, CHECK_STOPPED


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.check_output(
        ["git", "-C", str(root), *identity, *args], text=True
    ).strip()


RATE_ANSWER = ModuleSuggestion(domain="r", new_domain=None, reason="It holds the rate.")
JUDGE = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"


class MaintenanceTests(ServerFixture):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "ledger.py").write_text("RATE = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "init")

    def maintenance(self) -> dict:
        return self.api("GET", "catalog/modules").json()

    def test_a_module_that_another_process_placed_is_refused(self) -> None:
        self.s.assign_module("ledger.py", "r")
        with self.assertRaises(ValueError):
            self.s.assign_module("ledger.py", None)
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        self.assertNotIn("shared_modules", catalog)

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
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        with patch.dict(
            os.environ,
            {
                "MEMORY_JUDGE_PROVIDER": "codex",
                "MEMORY_JUDGE_CODEX": str(codex),
                "FAKE_CODEX_DOMAINS": json.dumps(answer),
            },
        ):
            reply = self.api("POST", "catalog/modules/suggest", {"module": "ledger.py"})
        self.assertEqual(reply.json(), {"suggestion": answer})
        self.assertIn("RATE = 1", json.loads(log.read_text())["prompt"])
        self.assertEqual((self.root / ".memory/domains.json").read_text(), catalog)

    def finish_module_check(self) -> dict:
        reply = self.api("POST", "catalog/modules/auto-check", {}).json()
        check = self.server.module_checks.checks.get(self.digest)
        run = check.running if check else None
        if run is not None:
            run.join(30)
        return reply

    def quiet_catalog(self) -> None:
        catalog = self.root / ".memory/domains.json"
        os.utime(catalog, (time.time() - 600, time.time() - 600))

    def allow_module_check(self, choice: str = "on") -> None:
        reply = self.api("POST", "preferences", {"autoModuleCheck": choice})
        self.assertEqual(reply.status, 200)

    def add_modules(self, *names: str) -> None:
        for name in names:
            (self.root / name).write_text("RATE = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")

    def test_the_background_check_keeps_suggestions_and_no_catalog_change(self) -> None:
        catalog = (self.root / ".memory/domains.json").read_text()
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        self.quiet_catalog()
        with patch(JUDGE, return_value=json.dumps(answer)) as judge:
            # With the setting off, no poll sends a file.
            self.allow_module_check("off")
            self.assertEqual(self.finish_module_check(), IDLE_CATALOG_RUN)
            self.request("GET", "api/projects")
            judge.assert_not_called()
            # A staged file waits for its commit.
            (self.root / "draft.py").write_text("")
            git(self.root, "add", "draft.py")
            self.allow_module_check()
            self.assertTrue(self.finish_module_check()["running"])
            judge.assert_called_once()
            # The module has its suggestion, so nothing is left to ask.
            self.server.module_checks.checks.clear()
            self.assertEqual(self.finish_module_check(), IDLE_CATALOG_RUN)
            judge.assert_called_once()
        found = self.maintenance()
        self.assertEqual(found["suggestions"], {"ledger.py": answer})
        self.assertEqual(found["uncovered_modules"], ["draft.py", "ledger.py"])
        self.assertEqual((self.root / ".memory/domains.json").read_text(), catalog)
        # The stop hook still asks the agent that adds a module.
        rows = self.s.db.execute("SELECT count(*) FROM module_suggestions")
        self.assertEqual(rows.fetchone()[0], 0)

    def test_a_poll_of_the_project_list_starts_the_module_check(self) -> None:
        self.allow_module_check()
        self.quiet_catalog()
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        with patch(JUDGE, return_value=json.dumps(answer)):
            self.request("GET", "api/projects")
            run = self.server.module_checks.checks[self.digest].running
            if run is not None:
                run.join(30)
        self.assertIn("ledger.py", self.maintenance()["suggestions"])

    def poll_tidy_plan(self) -> dict | None:
        """Poll the project list as the menu bar app does, and wait for a background plan."""
        self.server.project_work_counts.clear()
        self.request("GET", "api/projects")
        check = self.server.tidy_checks.checks.get(self.digest)
        run = check.running if check else None
        # A request of the user can hold the check from this thread.
        if run is not None and run is not threading.current_thread():
            run.join(30)
        return self.api("GET", "catalog/tidy").json()["plan"]

    def test_the_background_prepares_the_tidy_plan_when_it_is_due(self) -> None:
        health = {"suggestions": []}
        # The other background checks ask the judge too, so they are off here.
        other = {"autoModuleCheck": "off", "autoDomainCheck": "off"}
        self.assertEqual(self.api("POST", "preferences", other).status, 200)
        with patch(JUDGE, return_value=json.dumps(health)) as judge:
            # Without the setting, no poll asks the judge.
            self.quiet_catalog()
            self.assertIsNone(self.poll_tidy_plan())
            judge.assert_not_called()
            reply = self.api("POST", "preferences", {"autoTidyPlan": "on"})
            self.assertEqual(reply.json()["autoTidyPlan"], "on")
            # The plan waits for a quiet catalog.
            os.utime(self.root / ".memory/domains.json")
            self.assertIsNone(self.poll_tidy_plan())
            judge.assert_not_called()
            self.quiet_catalog()
            plan = self.poll_tidy_plan()
            self.assertEqual((plan["judge"], plan["recent"]), ("Codex", 200))
            calls = judge.call_count
            # A current plan needs no new one.
            self.server.tidy_checks.end_pause(self.digest)
            self.assertEqual(self.poll_tidy_plan()["token"], plan["token"])
            self.assertEqual(judge.call_count, calls)

            def add_tasks(first: int, last: int) -> dict:
                for number in range(first, last + 1):
                    task = f"task-{number}"
                    self.s.start(task, "Refund")
                    self.s.record_host_turn(task, task, task, None)
                    self.s.recall(task, "Refund", task)
                self.server.tidy_checks.end_pause(self.digest)
                return self.poll_tidy_plan()

            # Nineteen new tasks do not make the plan old. The twentieth does.
            self.assertEqual(add_tasks(1, 19)["token"], plan["token"])
            newer = add_tasks(20, 20)
            self.assertNotEqual(newer["token"], plan["token"])
            self.assertEqual(newer["latest_task"], "task-20")
            # The count starts again at the newest task of the new plan.
            self.assertEqual(add_tasks(21, 39)["token"], newer["token"])
            newer = add_tasks(40, 40)
            self.assertEqual(newer["latest_task"], "task-40")
            # A plan in the format of an earlier version counts as no plan.
            for field in ("unanswered", "unread_pairs", "latest_task"):
                earlier = {k: v for k, v in newer.items() if k != field}
                self.s.save_tidy_plan(earlier)
                self.assertIsNone(self.api("GET", "catalog/tidy").json()["plan"])
            # The user cannot apply it, and the project list counts no change for it.
            body = {"token": newer["token"], "items": ["t1"]}
            reply = self.api("POST", "catalog/tidy/apply", body)
            self.assertEqual(
                (reply.status, reply.json()["error"]),
                (400, "The plan changed. Reload the page."),
            )
            self.server.project_work_counts.clear()
            row = self.request("GET", "api/projects").json()[0]
            self.assertEqual(row["tidy_changes"], 0)
            self.server.tidy_checks.end_pause(self.digest)
            newer = self.poll_tidy_plan()
            self.assertEqual(newer["latest_task"], "task-40")
            # A change of the catalog makes the plan old too.
            path = self.root / ".memory/domains.json"
            data = json.loads(path.read_text())
            data["domains"].append({"id": "y", "name": "Yards"})
            path.write_text(json.dumps(data))
            self.quiet_catalog()
            self.server.tidy_checks.end_pause(self.digest)
            self.assertNotEqual(self.poll_tidy_plan()["token"], newer["token"])

    def test_the_background_applies_only_the_safe_changes_of_its_plan(self) -> None:
        other = {"autoModuleCheck": "off", "autoDomainCheck": "off"}
        self.assertEqual(self.api("POST", "preferences", other).status, 200)
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"].append({"id": "x", "name": "Exports", "aliases": ["export"]})
        data["domains"].append({"id": "y", "name": "Yards", "aliases": ["yard gate"]})
        path.write_text(json.dumps(data))
        blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
        health = {
            "suggestions": [
                {
                    **blank,
                    "id": "s",
                    "action": "aliases",
                    "add_aliases": ["parcel post"],
                    "reason": "Tasks say it.",
                },
                {
                    **blank,
                    "id": "x",
                    "action": "merge",
                    "merge_into": "b",
                    "reason": "Exports are bills.",
                },
                {
                    **blank,
                    "id": "y",
                    "action": "aliases",
                    "drop_aliases": ["yard gate"],
                    "reason": "No task says it.",
                },
            ]
        }

        def kinds(items: list[dict]) -> list[str]:
            return sorted(item["kind"] for item in items)

        def aliases(domain: str) -> list[str]:
            catalog = json.loads(path.read_text())["domains"]
            return next(d for d in catalog if d["id"] == domain).get("aliases", [])

        with patch(JUDGE, return_value=json.dumps(health)):
            # A plan in the background changes nothing without the second setting.
            self.api("POST", "preferences", {"autoTidyPlan": "on"})
            self.quiet_catalog()
            plan = self.poll_tidy_plan()
            self.assertEqual(kinds(plan["items"]), ["aliases", "aliases", "merge"])
            # Only the change that takes nothing away is safe.
            risks = {item["domain"]: item["risk"] for item in plan["items"]}
            self.assertEqual(risks, {"s": "safe", "x": "review", "y": "review"})
            self.assertNotIn("applied", plan)
            # The project list counts the changes that wait in the plan.
            self.server.project_work_counts.clear()
            row = self.request("GET", "api/projects").json()[0]
            self.assertEqual((row["tidy_changes"], row["tidy_plan_error"]), (3, None))
            # The changes of a plan that is not the plan of the server stay unsaved.
            self.api("POST", "preferences", {"autoTidyApply": "on"})
            apply_safe_items(self.s, "another plan")
            self.assertEqual(aliases("s"), [])
            self.assertEqual(aliases("s"), [])
            # With it, the next plan saves the new term. The merge waits for the user,
            # and so does the change that takes a term away.
            self.s.save_tidy_plan({**plan, "catalog_version": "old"})
            self.server.tidy_checks.end_pause(self.digest)
            plan = self.poll_tidy_plan()
        self.assertEqual(aliases("s"), ["parcel post"])
        self.assertEqual(kinds(plan["items"]), ["aliases", "merge"])
        self.assertEqual([item["domain"] for item in plan["applied"]], ["s"])
        self.assertEqual(aliases("y"), ["yard gate"])
        self.assertIn("x", {d["id"] for d in json.loads(path.read_text())["domains"]})
        # The plan is for the catalog that the change made, so the user can apply the merge.
        merge = next(item["id"] for item in plan["items"] if item["kind"] == "merge")
        body = {"token": plan["token"], "items": [merge]}
        self.assertEqual(
            self.api("POST", "catalog/tidy/apply", body).json()["applied"], 1
        )

    def tidy_plan_in_background(self) -> None:
        """Let only the tidy-up plan ask the judge in the background."""
        choice = {
            "autoModuleCheck": "off",
            "autoDomainCheck": "off",
            "autoTidyPlan": "on",
            "autoTidyApply": "on",
        }
        self.assertEqual(self.api("POST", "preferences", choice).status, 200)
        self.quiet_catalog()

    def test_one_tidy_plan_runs_at_a_time(self) -> None:
        self.tidy_plan_in_background()
        checks = self.server.tidy_checks
        with patch(JUDGE, return_value=json.dumps({"suggestions": []})) as judge:
            # While a request of the user prepares the plan, the background starts no run,
            # and a second request is refused.
            with checks.run_now(self.digest):
                self.assertIsNone(self.poll_tidy_plan())
                reply = self.api("POST", "catalog/tidy/prepare", {})
                self.assertEqual(
                    (reply.status, reply.json()["error"]), (400, CHECK_RUNS)
                )
                running = self.api("GET", "catalog/tidy").json()["run"]["running"]
                self.assertTrue(running)
            judge.assert_not_called()
            # Then the request runs, and its plan is current for the background.
            reply = self.api("POST", "catalog/tidy/prepare", {}).json()
            self.assertFalse(reply["run"]["running"])
            calls = judge.call_count
            self.assertEqual(self.poll_tidy_plan()["token"], reply["plan"]["token"])
            self.assertEqual(judge.call_count, calls)
        # A request that fails gives the check back.
        with self.assertRaises(KeyError), checks.run_now(self.digest):
            raise KeyError
        self.assertFalse(checks.describe(self.digest)["running"])
        # While the background prepares the plan, a request of the user is refused.
        self.s.save_tidy_plan({**reply["plan"], "catalog_version": "old"})
        checks.end_pause(self.digest)
        refused = []

        def answer(*args: object) -> str:
            second = self.api("POST", "catalog/tidy/prepare", {})
            refused.append((second.status, second.json()["error"]))
            return json.dumps({"suggestions": []})

        with patch(JUDGE, side_effect=answer):
            self.assertNotEqual(self.poll_tidy_plan()["token"], reply["plan"]["token"])
        self.assertEqual(refused, [(400, CHECK_RUNS)])

    def test_a_setting_that_goes_off_during_the_plan_stops_the_automatic_save(
        self,
    ) -> None:
        self.tidy_plan_in_background()
        path = self.root / ".memory/domains.json"
        before = path.read_text()
        blank = {"drop_aliases": [], "merge_into": None, "reason": "Tasks say it."}
        term = {**blank, "id": "s", "action": "aliases", "add_aliases": ["parcel"]}

        def answer(*args: object) -> str:
            # The user turns the plan off while the judge reads.
            view_preferences(self.s.folder, {"autoTidyPlan": "off"})
            return json.dumps({"suggestions": [term]})

        with patch(JUDGE, side_effect=answer):
            plan = self.poll_tidy_plan()
        self.assertEqual([item["risk"] for item in plan["items"]], ["safe"])
        self.assertNotIn("applied", plan)
        self.assertEqual(path.read_text(), before)

    def test_a_catalog_change_during_the_plan_is_no_failure(self) -> None:
        self.tidy_plan_in_background()
        path = self.root / ".memory/domains.json"

        def answer(*args: object) -> str:
            data = json.loads(path.read_text())
            data["domains"].append({"id": "y", "name": "Yards"})
            path.write_text(json.dumps(data))
            return json.dumps({"suggestions": []})

        with patch(JUDGE, side_effect=answer):
            self.assertIsNone(self.poll_tidy_plan())
        # The run left no error, so the plan for the new catalog waits only for the quiet time.
        self.assertIsNone(self.server.tidy_checks.latest_error(self.digest))

    def test_a_plan_without_an_answer_is_tried_again_after_the_pause(self) -> None:
        self.tidy_plan_in_background()
        checks = self.server.tidy_checks
        with patch(JUDGE, return_value="no JSON") as judge:
            plan = self.poll_tidy_plan()
            self.assertEqual((plan["items"], len(plan["unanswered"])), ([], 1))
            # The run ended as a failure. The project list and the tab name the reason.
            error = checks.latest_error(self.digest)
            self.assertEqual(error, plan["unanswered"][0])
            self.server.project_work_counts.clear()
            row = self.request("GET", "api/projects").json()[0]
            self.assertEqual(row["tidy_plan_error"], error)
            self.assertEqual(
                self.api("GET", "catalog/tidy").json()["run"]["error"], error
            )
            # The next poll waits, as after each failure of the judge.
            calls = judge.call_count
            checks.checks[self.digest].ended = time.monotonic() - 120
            self.assertEqual(self.poll_tidy_plan()["token"], plan["token"])
            self.assertEqual(judge.call_count, calls)
        # After the pause, the plan is due again, because a part has no answer.
        checks.checks[self.digest].ended = time.monotonic() - 2 * 3600
        with patch(JUDGE, return_value=json.dumps({"suggestions": []})):
            newer = self.poll_tidy_plan()
        self.assertNotEqual(newer["token"], plan["token"])
        self.assertEqual(newer["unanswered"], [])
        self.assertIsNone(checks.latest_error(self.digest))
        # A plan of the user without an answer is a failure too, so the background waits.
        with patch(JUDGE, return_value="no JSON") as judge:
            reply = self.api("POST", "catalog/tidy/prepare", {}).json()
            self.assertEqual(reply["run"]["error"], reply["plan"]["unanswered"][0])
            calls = judge.call_count
            self.assertEqual(self.poll_tidy_plan()["token"], reply["plan"]["token"])
            self.assertEqual(judge.call_count, calls)
        # A complete plan of the user ends the failure.
        with patch(JUDGE, return_value=json.dumps({"suggestions": []})):
            reply = self.api("POST", "catalog/tidy/prepare", {}).json()
        self.assertIsNone(reply["run"]["error"])
        self.server.project_work_counts.clear()
        row = self.request("GET", "api/projects").json()[0]
        self.assertIsNone(row["tidy_plan_error"])

    def test_the_module_check_waits_for_a_quiet_catalog(self) -> None:
        self.allow_module_check()
        os.utime(self.root / ".memory/domains.json")
        with patch(JUDGE) as judge:
            wait = self.finish_module_check()["wait"]
        self.assertTrue(290 < wait <= 300, wait)
        judge.assert_not_called()

    def test_an_error_of_one_module_waits_for_a_catalog_change(self) -> None:
        self.add_modules("rates.py")
        self.allow_module_check()
        self.quiet_catalog()
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        with patch(
            JUDGE, side_effect=[RuntimeError("Codex timed out."), json.dumps(answer)]
        ):
            self.finish_module_check()
        found = self.maintenance()
        self.assertEqual(found["errors"], {"ledger.py": "Codex timed out."})
        self.assertEqual(found["suggestions"], {"rates.py": answer})
        self.server.module_checks.checks.clear()
        self.assertEqual(self.finish_module_check(), IDLE_CATALOG_RUN)
        # An alias changes nothing that the judge reads. A new domain does.
        self.s.assign_module("rates.py", "r")
        self.quiet_catalog()
        self.assertEqual(self.finish_module_check(), IDLE_CATALOG_RUN)
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        self.quiet_catalog()
        with patch(JUDGE, return_value=json.dumps({**answer, "domain": "returns"})):
            self.assertTrue(self.finish_module_check()["running"])
        found = self.maintenance()
        self.assertEqual(found["errors"], {})
        self.assertEqual(found["suggestions"]["ledger.py"]["domain"], "returns")

    def test_a_suggestion_that_the_catalog_lost_is_asked_again(self) -> None:
        catalog = self.root / ".memory/domains.json"
        before = catalog.read_text()
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        self.allow_module_check()
        self.quiet_catalog()
        answer = {"domain": "returns", "new_domain": None, "reason": "It returns."}
        with patch(JUDGE, return_value=json.dumps(answer)):
            self.finish_module_check()
        self.assertIn("ledger.py", self.maintenance()["suggestions"])
        catalog.write_text(before)
        self.quiet_catalog()
        self.assertEqual(self.maintenance()["suggestions"], {})
        self.server.module_checks.checks.clear()
        # The judge names the removed domain again. The error ends the questions.
        with patch(JUDGE, return_value=json.dumps(answer)) as judge:
            self.finish_module_check()
            self.server.module_checks.checks.clear()
            self.finish_module_check()
        judge.assert_called_once()
        self.assertIn("ledger.py", self.maintenance()["errors"])

    def test_a_broken_judge_stops_the_module_check(self) -> None:
        self.add_modules("rates.py", "taxes.py", "tips.py")
        self.allow_module_check()
        self.quiet_catalog()
        with patch(JUDGE, side_effect=RuntimeError("Codex timed out.")) as judge:
            self.finish_module_check()
            self.assertEqual(judge.call_count, 3)
            self.server.module_checks.checks[self.digest].ended -= 120
            stopped = {**IDLE_CATALOG_RUN, "error": "Codex timed out."}
            self.assertEqual(self.finish_module_check(), stopped)
            self.assertEqual(judge.call_count, 3)
        project = self.request("GET", "api/projects").json()[0]
        self.assertEqual(project["module_check_error"], "Codex timed out.")
        # A new choice of the setting drops the pause and its reason.
        self.allow_module_check()
        answer = {"domain": None, "new_domain": None, "reason": "Many use it."}
        with patch(JUDGE, return_value=json.dumps(answer)) as judge:
            self.assertTrue(self.finish_module_check()["running"])
        self.assertEqual(judge.call_count, 4)

    def test_stop_and_the_setting_end_a_module_check(self) -> None:
        self.add_modules("rates.py", "taxes.py")
        self.quiet_catalog()
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        end = {
            "stop": lambda: self.api("POST", "catalog/modules/auto-check/stop", {}),
            "off": lambda: self.allow_module_check("off"),
        }
        for number, (name, action) in enumerate(end.items(), 1):
            with self.subTest(name):
                self.allow_module_check()

                def judge(*args: object, **kwargs: object) -> str:
                    action()
                    return json.dumps(answer)

                with patch(JUDGE, side_effect=judge) as calls:
                    self.finish_module_check()
                calls.assert_called_once()
                self.assertEqual(len(self.maintenance()["suggestions"]), number)

    def test_the_module_check_waits_for_the_answer_of_the_user(self) -> None:
        self.quiet_catalog()
        with patch(JUDGE) as judge:
            self.finish_module_check()
            judge.assert_not_called()
            self.allow_module_check()
            judge.return_value = json.dumps(RATE_ANSWER)
            self.finish_module_check()
        judge.assert_called_once()

    def test_another_server_can_turn_the_module_check_off(self) -> None:
        self.add_modules("rates.py")
        self.allow_module_check()
        self.quiet_catalog()

        def judge(*args: object, **kwargs: object) -> str:
            # A second UI server writes the file without a request to this one.
            view_preferences(self.s.folder, {"autoModuleCheck": "off"})
            return json.dumps(RATE_ANSWER)

        with patch(JUDGE, side_effect=judge) as calls:
            self.finish_module_check()
        calls.assert_called_once()

    def test_the_setting_off_and_on_starts_no_second_run(self) -> None:
        self.add_modules("rates.py")
        self.allow_module_check()
        self.quiet_catalog()

        def judge(*args: object, **kwargs: object) -> str:
            self.allow_module_check("off")
            self.allow_module_check()
            reply = self.api("POST", "catalog/modules/auto-check", {}).json()
            self.assertTrue(reply["running"])
            # The button does not send a file that the judge reads now.
            body = {"module": "ledger.py"}
            refused = self.api("POST", "catalog/modules/suggest", body)
            self.assertEqual(refused.status, 400)
            self.assertIn("reads this file already", refused.json()["error"])
            return json.dumps(RATE_ANSWER)

        with patch(JUDGE) as calls:
            calls.side_effect = lambda *args: (
                judge() if calls.call_count == 1 else json.dumps(RATE_ANSWER)
            )
            self.finish_module_check()
        self.assertEqual(calls.call_count, 2)
        claims = self.s.db.execute("SELECT count(*) FROM module_claims")
        self.assertEqual(claims.fetchone()[0], 0)

    def test_a_save_before_stop_keeps_the_pause(self) -> None:
        self.add_modules("rates.py", "taxes.py")
        self.allow_module_check()
        self.quiet_catalog()

        def judge(*args: object, **kwargs: object) -> str:
            # The reply arrives after the user placed this file.
            body = {"module": "ledger.py", "domain": "r"}
            saved = self.api("POST", "catalog/modules/assign", body)
            self.assertEqual(saved.status, 200)
            self.api("POST", "catalog/modules/auto-check/stop", {})
            return json.dumps(RATE_ANSWER)

        with patch(JUDGE, side_effect=judge) as calls:
            self.finish_module_check()
            stopped = {**IDLE_CATALOG_RUN, "error": CHECK_STOPPED}
            self.assertEqual(self.finish_module_check(), stopped)
        calls.assert_called_once()
        rows = self.s.db.execute("SELECT count(*) FROM module_reviews")
        self.assertEqual(rows.fetchone()[0], 0)
        # A later edit ends the pause.
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        waiting = self.finish_module_check()
        self.assertGreater(waiting["wait"], 0)
        self.assertIsNone(waiting["error"])

    def test_an_error_is_saved_before_the_claim_ends(self) -> None:
        self.allow_module_check()
        self.quiet_catalog()
        release = ModuleStore.release_module
        kept = []

        def released(store: ModuleStore, path: str) -> None:
            kept.append(store.module_errors([path]))
            release(store, path)

        with (
            patch(JUDGE, side_effect=RuntimeError("Codex timed out.")),
            patch.object(ModuleStore, "release_module", released),
        ):
            self.finish_module_check()
        self.assertEqual(kept, [{"ledger.py": "Codex timed out."}])

    def test_an_abandoned_claim_ends(self) -> None:
        self.assertTrue(self.s.claim_module("ledger.py"))
        self.assertFalse(self.s.claim_module("ledger.py"))
        with self.s.db:
            self.s.db.execute("UPDATE module_claims SET claimed=claimed-1000")
        self.assertTrue(self.s.claim_module("ledger.py"))

    def test_failed_modules_do_not_block_the_others(self) -> None:
        self.add_modules("rates.py", "taxes.py", "tips.py")
        self.allow_module_check()
        self.quiet_catalog()

        def judge(agent: object, prompt: str, *args: object) -> str:
            if "tips.py" in prompt:
                return json.dumps(RATE_ANSWER)
            raise RuntimeError("Codex timed out.")

        with patch(JUDGE, side_effect=judge) as calls:
            self.finish_module_check()
            self.assertEqual(calls.call_count, 3)
            self.server.module_checks.checks.clear()
            self.finish_module_check()
        self.assertEqual(list(self.maintenance()["suggestions"]), ["tips.py"])

    def test_an_unreadable_file_does_not_hide_a_broken_judge(self) -> None:
        self.add_modules("credentials.py", "rates.py", "taxes.py", "tips.py")
        self.allow_module_check()
        self.quiet_catalog()
        with patch(JUDGE, side_effect=RuntimeError("Codex timed out.")) as judge:
            self.finish_module_check()
        self.assertEqual(judge.call_count, 3)
        self.assertIn("readable file", self.maintenance()["errors"]["credentials.py"])

    def test_an_error_keeps_the_catalog_that_the_judge_read(self) -> None:
        self.allow_module_check()
        self.quiet_catalog()

        def judge(*args: object, **kwargs: object) -> str:
            self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
            raise RuntimeError("Codex timed out.")

        with patch(JUDGE, side_effect=judge):
            self.finish_module_check()
        with self.server.open_store(self.digest, vectors=False) as store:
            self.assertEqual(store.modules_to_judge(), ["ledger.py"])

    def test_a_saved_or_merged_domain_updates_the_kept_suggestion(self) -> None:
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        with self.server.open_store(self.digest, vectors=False) as store:
            store.keep_module_suggestion(
                "ledger.py", {**RATE_ANSWER, "domain": "returns"}
            )
            with store.db:
                store._move_aliases(DomainMerge(id="returns", into="r"))
            kept = store.module_suggestions(["ledger.py"])
            self.assertEqual(kept["ledger.py"]["domain"], "r")
            store.assign_module("ledger.py", "r")
            rows = store.db.execute("SELECT count(*) FROM module_reviews")
            self.assertEqual(rows.fetchone()[0], 0)

    def test_a_module_placed_during_the_run_is_not_sent(self) -> None:
        self.add_modules("rates.py")
        self.allow_module_check()
        self.quiet_catalog()
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}

        def judge(*args: object, **kwargs: object) -> str:
            body = {"module": "rates.py", "domain": "r"}
            saved = self.api("POST", "catalog/modules/assign", body)
            self.assertEqual(saved.status, 200)
            return json.dumps(answer)

        with patch(JUDGE, side_effect=judge) as calls:
            self.finish_module_check()
        calls.assert_called_once()
        self.assertIsNone(self.server.module_checks.latest_error(self.digest))
        self.assertEqual(list(self.maintenance()["suggestions"]), ["ledger.py"])

    def test_the_project_list_counts_the_module_names_to_update(self) -> None:
        def count() -> int:
            projects = self.request("GET", "api/projects").json()
            return next(
                p["maintenance"] for p in projects if p["digest"] == self.digest
            )

        # A project without an active memory has nothing to select by domain.
        self.assertEqual(count(), 0)
        self.s.edit(self.candidate("Refunds round down."), "verify", "Checked.")
        self.server.project_work_counts.clear()
        self.assertEqual(count(), 1)
        # The save writes no store, but the next poll shows the new count.
        body = {"module": "ledger.py", "domain": None}
        self.assertEqual(self.api("POST", "catalog/modules/assign", body).status, 200)
        self.assertEqual(count(), 0)
        # The catalog now names a shared module that no longer exists.
        git(self.root, "rm", "-q", "ledger.py")
        self.server.project_work_counts.clear()
        self.assertEqual(count(), 1)

    def test_a_catalog_without_enough_domains_is_one_update(self) -> None:
        for number in range(UNPLACED_MODULES_MAX):
            (self.root / f"module{number}.py").write_text("")
        git(self.root, "add", ".")
        found = self.maintenance()
        self.assertEqual(len(found["uncovered_modules"]), UNPLACED_MODULES_MAX + 1)
        self.assertEqual((found["count"], found["needs_more_domains"]), (1, True))
        git(self.root, "rm", "-q", "-f", "module0.py")
        found = self.maintenance()
        self.assertEqual(
            (found["count"], found["needs_more_domains"]), (UNPLACED_MODULES_MAX, False)
        )

    def test_one_module_name_places_each_file_with_that_name(self) -> None:
        for path in ("billing/models.py", "shipping/models.py"):
            (self.root / path).parent.mkdir()
            (self.root / path).write_text("")
        git(self.root, "add", ".")
        body = {"module": "billing/models.py", "domain": "r"}
        saved = self.api("POST", "catalog/modules/assign", body).json()
        self.assertEqual(saved["uncovered_modules"], ["ledger.py"])

    def test_a_new_domain_updates_the_project_count(self) -> None:
        self.s.edit(self.candidate("Refunds round down."), "verify", "Checked.")
        self.request("GET", "api/projects")
        self.assertIn(self.digest, self.server.project_work_counts)
        body = {"id": "ledger", "name": "Ledger"}
        self.assertEqual(self.api("POST", "catalog/domains", body).status, 201)
        self.assertNotIn(self.digest, self.server.project_work_counts)

    def test_a_file_name_that_is_not_utf8_keeps_the_other_files(self) -> None:
        blob = git(self.root, "rev-parse", "HEAD:ledger.py")
        subprocess.run(
            ["git", "-C", str(self.root), "update-index", "-z", "--index-info"],
            input=f"100644 {blob}\t".encode() + b"caf\xe9.py\0",
            check=True,
        )
        self.assertIn("ledger.py", self.maintenance()["uncovered_modules"])

    def test_a_save_reads_the_tracked_files_once_before_it_writes(self) -> None:
        catalog = self.root / ".memory/domains.json"
        before = catalog.read_text()
        listing = "mem_construct.memory.application.store_modules.tracked_code_files"
        with patch(listing, side_effect=subprocess.CalledProcessError(128, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.s.assign_module("ledger.py", "r")
        self.assertEqual(catalog.read_text(), before)
        with patch(listing, wraps=tracked_code_files) as calls:
            self.assertEqual(self.s.assign_module("ledger.py", "r"), [])
        calls.assert_called_once()

    def test_the_judge_drafts_a_new_domain_that_fits_better(self) -> None:
        catalog = (self.root / ".memory/domains.json").read_text()
        new = {"id": "books", "name": "Books", "description": "Rates."}
        draft = {"domain": None, "new_domain": new, "reason": "It holds RATE."}
        path, body = "catalog/modules/suggest", {"module": "ledger.py"}
        with patch(JUDGE, return_value=json.dumps(draft)) as judge:
            reply = self.api("POST", path, body)
            self.assertEqual((reply.status, reply.json()), (200, {"suggestion": draft}))
            self.assertNotIn("Set new_domain to null.", judge.call_args.args[1])
            for refused in ({}, {"module": None}, {"module": "../outside.py"}):
                self.assertEqual(self.api("POST", path, refused).status, 400)
            judge.assert_called_once()
            for invalid in (
                {**draft, "domain": "r"},
                {**draft, "domain": "gone", "new_domain": None},
                {**draft, "new_domain": {**new, "id": "r"}},
                {**draft, "new_domain": {"id": "books"}},
                {**draft, "reason": " "},
                [],
            ):
                with self.subTest(reply=invalid):
                    judge.return_value = json.dumps(invalid)
                    self.assertGreaterEqual(self.api("POST", path, body).status, 400)
        self.assertEqual((self.root / ".memory/domains.json").read_text(), catalog)

    def test_an_existing_domain_can_have_a_long_id(self) -> None:
        long = "r" * 120
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        catalog["domains"].append({"id": long, "name": "Rates"})
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        answer = {"domain": long, "new_domain": None, "reason": "It holds RATE."}
        with patch(JUDGE, return_value=json.dumps(answer)):
            reply = self.api("POST", "catalog/modules/suggest", {"module": "ledger.py"})
        self.assertEqual(reply.json(), {"suggestion": answer})

    def test_a_name_that_no_new_domain_can_take_gets_no_draft(self) -> None:
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        catalog["domains"].append(
            {"id": "books", "name": "Books", "aliases": ["store books"]}
        )
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        for name in ("service.py", "store_books.py"):
            (self.root / name).write_text("")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        new = {"id": "sales", "name": "Sales", "description": "Sales."}
        draft = {"domain": None, "new_domain": new, "reason": "It sells."}
        with patch(JUDGE, return_value=json.dumps(draft)) as judge:
            for name, reason in (
                ("service.py", "generic words"),
                ("store_books.py", "overlaps domain books"),
            ):
                reply = self.api("POST", "catalog/modules/suggest", {"module": name})
                self.assertEqual(reply.status, 400)
                self.assertIn(reason, reply.json()["error"])
                self.assertIn(reason, judge.call_args.args[1])

    def test_a_module_name_can_hold_a_shorter_alias_of_another_domain(self) -> None:
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        catalog["domains"].append(
            {"id": "calls", "name": "Calls", "aliases": ["nextiva", "caller scan"]}
        )
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        for name in ("sync_nextiva.py", "caller.py", "nextiva_service.py"):
            (self.root / name).write_text("")
        git(self.root, "add", ".")
        path = "catalog/modules/assign"
        body = {"module": "sync_nextiva.py", "domain": "r"}
        self.assertEqual(self.api("POST", path, body).status, 200)
        nodes = json.loads((self.root / ".memory/domains.json").read_text())["domains"]
        nodes = {node["id"]: node for node in nodes}
        for prompt, domains in (
            ("The sync nextiva job fails", ["r", "calls"]),
            ("The nextiva popup is empty", ["calls"]),
        ):
            self.assertEqual(classify(prompt, nodes)["scopes"], domains)
        # This store read the catalog before the test changed it.
        self.s.nodes = nodes
        # Prompts about the other alias would hold each word of these names.
        for name in ("caller.py", "nextiva_service.py"):
            refused = self.api("POST", path, {"module": name, "domain": "r"})
            self.assertEqual(refused.status, 400)
            self.assertIn("overlaps domain calls", refused.json()["error"])
            self.assertIn("overlaps", self.s.new_domain_problem(name) or "")
        self.assertIsNone(self.s.new_domain_problem("import_nextiva_books.py"))

    def test_a_local_alias_is_promoted_before_a_module_name_that_holds_it(self) -> None:
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        # The promotion accepts a local alias of a background domain or of the parent.
        catalog["domains"] += [
            {"id": "calls", "name": "Calls"},
            {"id": "api", "name": "Api", "background": True},
            {"id": "desk", "name": "Desk"},
            {"id": "phones", "name": "Phones", "parent": "desk"},
        ]
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        for name in ("sync_nextiva.py", "sync_gateway.py", "sync_counter.py"):
            (self.root / name).write_text("")
        git(self.root, "add", ".")
        for local_domain, alias, domain in (
            ("api", "gateway", "r"),
            ("desk", "counter", "phones"),
        ):
            with self.subTest(domain=local_domain):
                with self.s.db:
                    row = self.s.db.execute(
                        "INSERT INTO alias_proposals(task,domain,alias,status) "
                        "VALUES('old',?,?,'accepted')",
                        (local_domain, alias),
                    ).lastrowid
                body = {"module": f"sync_{alias}.py", "domain": domain}
                saved = self.api("POST", "catalog/modules/assign", body)
                self.assertEqual(saved.status, 200, saved.json())
                self.s.promote_aliases([row])
        with self.s.db:
            local = self.s.db.execute(
                "INSERT INTO alias_proposals(task,domain,alias,status) "
                "VALUES('old','calls','nextiva','accepted')"
            ).lastrowid
        path = "catalog/modules/assign"
        body = {"module": "sync_nextiva.py", "domain": "r"}
        refused = self.api("POST", path, body)
        self.assertIn("Promote that alias first", refused.json()["error"])
        self.s.promote_aliases([local])
        self.assertEqual(self.api("POST", path, body).status, 200)

    def test_an_agent_suggestion_waits_until_the_catalog_can_take_it(self) -> None:
        self.s.db.execute(
            "INSERT INTO module_suggestions(path,task) VALUES('ledger.py','old')"
        )
        self.s.db.commit()
        self.assertEqual(self.maintenance()["suggestions"], {})
        new = NewDomain(id="books", name="Books", description="Rates.")
        draft = ModuleSuggestion(domain=None, new_domain=new, reason="It holds RATE.")
        self.s.suggest_module("old", "ledger.py", draft, place=False)
        self.assertEqual(self.maintenance()["suggestions"], {"ledger.py": draft})
        # The user can create the domain for another module.
        self.assertEqual(self.api("POST", "catalog/domains", dict(new)).status, 201)
        self.assertEqual(
            self.maintenance()["suggestions"],
            {"ledger.py": {**draft, "domain": "books", "new_domain": None}},
        )
        body = {"module": "ledger.py", "domain": "books"}
        self.assertEqual(self.api("POST", "catalog/modules/assign", body).status, 200)
        self.assertEqual(self.maintenance()["suggestions"], {})
