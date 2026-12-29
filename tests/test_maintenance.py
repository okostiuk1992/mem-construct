"""Place modules in the catalog through the raw requests of memc ui."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_ui import IDLE_CATALOG_RUN, ServerFixture

from mem_construct.memory.application.store import Store
from mem_construct.agents.application.suggest_task_domains import judge_module_domain
from mem_construct.agents.application.apply_tidy_plan import (
    apply_safe_items,
)
from mem_construct.agents.application.keep_tidy_plan import (
    count_tidy_changes,
)
from mem_construct.classification.domain.catalog import classify
from mem_construct.classification.domain.changes import DomainMerge
from mem_construct.classification.domain.modules import ModuleSuggestion, NewDomain
from mem_construct.classification.infrastructure.catalog_files import (
    indexed_code_files,
    tracked_code_files,
)
from mem_construct.memory.application.store_modules import (
    UNPLACED_MODULES_MAX,
    ModuleStore,
)
from mem_construct.ui.infrastructure.projects import view_preferences
from mem_construct.ui.interface.background_checks import CHECK_RUNS, CHECK_STOPPED
from mem_construct.workspace.infrastructure.settings import JudgeAgent


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.check_output(
        ["git", "-C", str(root), *identity, *args], text=True
    ).strip()


RATE_ANSWER = ModuleSuggestion(domain="r", new_domain=None, reason="It holds the rate.")
JUDGE = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"


def alias_suggestion(domain: str, *terms: str) -> dict[str, object]:
    """Return the answer of the judge that adds terms to a domain."""
    return {
        "id": domain,
        "action": "aliases",
        "add_aliases": list(terms),
        "drop_aliases": [],
        "merge_into": None,
        "reason": "Tasks say it.",
    }


class TrackedFileListTests(unittest.TestCase):
    def test_the_list_follows_each_change_of_the_index_and_runs_git_once(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            git(root, "init", "-q")
            # A new repository has no index file.
            self.assertEqual(tracked_code_files(root), [])
            (root / "a.py").write_text("A = 1\n")
            (root / "b.py").write_text("B = 1\n")
            git(root, "add", "a.py")
            self.assertEqual(tracked_code_files(root), ["a.py"])

            module = "mem_construct.classification.infrastructure.catalog_files"
            with patch(f"{module}.list_code_files") as listing:
                self.assertEqual(tracked_code_files(root), ["a.py"])
            listing.assert_not_called()

            git(root, "add", "b.py")
            self.assertEqual(tracked_code_files(root), ["a.py", "b.py"])
            git(root, "rm", "-q", "--cached", "a.py")
            self.assertEqual(tracked_code_files(root), ["b.py"])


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

    def test_a_removed_shared_module_leaves_the_catalog(self) -> None:
        catalog = self.root / ".memory/domains.json"
        data = json.loads(catalog.read_text())
        data["shared_modules"] = ["gone", "ledger", "old_rows"]
        catalog.write_text(json.dumps(data))
        self.assertEqual(
            self.maintenance()["stale_shared_modules"], ["gone", "old_rows"]
        )
        # The page can still list a name that a new module took.
        (self.root / "old_rows.py").write_text("ROWS = 1\n")
        for refused in ("ledger", "old_rows", "other", "", None):
            body = {"module": refused}
            self.assertEqual(
                self.api("POST", "catalog/modules/unshare", body).status, 400, refused
            )
        self.assertEqual(json.loads(catalog.read_text()), data)

        body = {"module": "gone"}
        self.assertEqual(self.api("POST", "catalog/modules/unshare", body).status, 200)
        self.assertEqual(
            json.loads(catalog.read_text()),
            {**data, "shared_modules": ["ledger", "old_rows"]},
        )
        self.assertEqual(self.maintenance()["stale_shared_modules"], [])
        self.assertEqual(self.api("POST", "catalog/modules/unshare", body).status, 400)

    def test_a_shared_module_stays_when_the_catalog_changes_during_the_save(
        self,
    ) -> None:
        catalog = self.root / ".memory/domains.json"
        data = json.loads(catalog.read_text())
        catalog.write_text(json.dumps({**data, "shared_modules": ["gone"]}))
        changed = json.dumps({**data, "shared_modules": ["gone", "new"]})

        def edit(_root: Path, _path: Path, text: str, _command: str) -> str:
            catalog.write_text(changed)
            return text

        formatter = "mem_construct.memory.application.store_catalog.format_catalog"
        with patch(formatter, edit), self.assertRaisesRegex(ValueError, "changed"):
            self.s.remove_shared_module("gone")
        self.assertEqual(catalog.read_text(), changed)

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
        limit = "mem_construct.ui.interface.background_checks.TIDY_NEW_TASKS"
        with (
            patch(JUDGE, return_value=json.dumps(health)) as judge,
            patch(limit, 3),
        ):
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

            # Two new tasks do not make the plan old. The third does.
            self.assertEqual(add_tasks(1, 2)["token"], plan["token"])
            newer = add_tasks(3, 3)
            self.assertNotEqual(newer["token"], plan["token"])
            self.assertEqual(newer["latest_task"], "task-3")
            # The count starts again at the newest task of the new plan.
            self.assertEqual(add_tasks(4, 5)["token"], newer["token"])
            newer = add_tasks(6, 6)
            self.assertEqual(newer["latest_task"], "task-6")
            # A plan from before the list of refused changes stays usable.
            earlier = {k: v for k, v in newer.items() if k != "refused"}
            self.s.save_tidy_plan(earlier)
            self.assertEqual(self.api("GET", "catalog/tidy").json()["plan"], newer)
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
            self.assertEqual(newer["latest_task"], "task-6")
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

    def module_judge(
        self, answers: dict[str, object], health: list[dict] | None = None
    ) -> Callable[..., str]:
        """Answer the module prompts by their source text, and the others with health."""

        def answer(judge: object, prompt: str, *args: object) -> str:
            if "Source file:" not in prompt:
                return json.dumps({"suggestions": health or []})
            found = next(value for text, value in answers.items() if text in prompt)
            if isinstance(found, Exception):
                raise found
            return json.dumps(found)

        return answer

    def test_the_tidy_plan_asks_the_judge_about_new_modules(self) -> None:
        for name in ("shared", "broken"):
            (self.root / f"{name}.py").write_text(f"KIND = '{name}'\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        shared = {"domain": None, "new_domain": None, "reason": "Many use it."}
        answers = {
            "RATE = 1": RATE_ANSWER,
            "'shared'": shared,
            "'broken'": RuntimeError("Codex timed out."),
        }
        with patch(JUDGE, side_effect=self.module_judge(answers)) as judge:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
            calls = judge.call_count
            again = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
            # Each module has an answer or an error, so the second plan reads none again.
            self.assertEqual(judge.call_count, calls + 1)
        for found in (plan, again):
            item, other = found["items"]
            self.assertEqual(
                (other["kind"], other["module"], other["risk"]),
                ("share_module", "shared.py", "review"),
            )
            self.assertEqual(
                (item["kind"], item["module"], item["domain"], item["risk"]),
                ("place_module", "ledger.py", "r", "review"),
            )
            self.assertEqual(
                found["problems"],
                [
                    "broken.py: Codex timed out. "
                    "Suggest domains in Modules reads it again."
                ],
            )
            self.assertEqual((found["unread_modules"], found["unanswered"]), (0, []))
        reply = self.apply_plan(again)
        self.assertEqual((reply["applied"], reply["failed"]), (2, []))
        self.assertEqual(self.maintenance()["uncovered_modules"], ["broken.py"])
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        self.assertEqual(catalog["shared_modules"], ["shared"])

    def apply_plan(self, plan: dict) -> dict:
        """Apply each change of a plan, as Select all does."""
        items = [item for item in plan["items"] if item["risk"] != "advice"]
        body = {
            "token": plan["token"],
            "items": [item["id"] for item in items],
            "modules": {item["id"]: item.get("placed_modules", []) for item in items},
        }
        return self.api("POST", "catalog/tidy/apply", body).json()

    def change_catalog(self, change: Callable[[dict], None]) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def catalog_domains(self) -> dict[str, dict]:
        data = json.loads((self.root / ".memory/domains.json").read_text())
        return {node["id"]: node for node in data["domains"]}

    def test_a_tidy_plan_creates_a_domain_for_its_modules(self) -> None:
        self.add_modules("payroll.py", "wages.py", "taxes.py")
        for name in ("payroll", "wages", "taxes"):
            (self.root / f"{name}.py").write_text(f"KIND = '{name}'\n")
        git(self.root, "commit", "-aqm", "kinds")
        new = NewDomain(id="staff", name="Staff pay", description="Pay of the staff.")
        draft = ModuleSuggestion(domain=None, new_domain=new, reason="It pays staff.")
        answers = {
            "RATE = 1": RATE_ANSWER,
            "'payroll'": draft,
            "'wages'": {**draft, "new_domain": {**new, "name": "Wages"}},
            "'taxes'": ModuleSuggestion(domain="s", new_domain=None, reason="Taxes."),
        }
        # The merge comes first, so the module of the merged domain follows it.
        merge = {**alias_suggestion("s"), "action": "merge", "merge_into": "b"}
        with patch(JUDGE, side_effect=self.module_judge(answers, [merge])):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        created = next(item for item in plan["items"] if item["kind"] == "new_domain")
        # Two modules with one new domain are one change.
        self.assertEqual(created["new_domain"], new)
        self.assertEqual(created["modules"], ["payroll.py", "wages.py"])
        reply = self.apply_plan(plan)
        self.assertEqual((reply["failed"], reply["plan"]["items"]), ([], []))
        domains = self.catalog_domains()
        self.assertEqual(domains["staff"]["name"], "Staff pay")
        self.assertEqual(domains["staff"]["aliases"], ["payroll", "wages"])
        self.assertIn("taxes", domains["b"]["aliases"])
        self.assertEqual(self.maintenance()["count"], 0)

    def test_one_name_covers_two_modules_of_a_plan(self) -> None:
        (self.root / "desk").mkdir()
        (self.root / "desk/ledger.py").write_text("RATE = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        answer = self.module_judge({"RATE = 1": RATE_ANSWER})
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(len(plan["items"]), 2)
        reply = self.apply_plan(plan)
        self.assertEqual((reply["applied"], reply["failed"]), (2, []))
        self.assertEqual(self.maintenance()["count"], 0)

    def test_a_tidy_plan_removes_the_names_of_removed_modules(self) -> None:
        self.s.assign_module("ledger.py", "r")

        def add_names(data: dict) -> None:
            data["shared_modules"] = ["old_tools"]
            data["domains"][0].setdefault("aliases", []).append("old_module")

        self.change_catalog(add_names)
        self.assertEqual(self.maintenance()["count"], 2)
        with patch(JUDGE, side_effect=self.module_judge({})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(
            [(item["kind"], item["risk"]) for item in plan["items"]],
            [("aliases", "review"), ("unshare_module", "review")],
        )
        self.assertEqual(plan["items"][0]["drop_aliases"], ["old_module"])
        reply = self.apply_plan(plan)
        self.assertEqual((reply["applied"], reply["failed"]), (2, []))
        self.assertEqual(self.maintenance()["count"], 0)
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["modules"], 0)

    def test_a_removed_term_moves_its_module_or_stays(self) -> None:
        self.s.assign_module("ledger.py", "r")
        self.add_modules("rates.py")
        self.s.assign_module("rates.py", "r")
        catalog = (self.root / ".memory/domains.json").read_text()
        drop = {**alias_suggestion("r"), "drop_aliases": ["ledger", "rates"]}
        shared = ModuleSuggestion(domain=None, new_domain=None, reason="Many use it.")
        moved = ModuleSuggestion(domain="b", new_domain=None, reason="It bills.")
        cases = (
            (moved, {"ledger.py": "b", "rates.py": "b"}, []),
            (shared, {"ledger.py": None, "rates.py": None}, []),
            # The judge selects the same domain, so the terms stay and no change is left.
            (RATE_ANSWER, None, ["ledger", "rates"]),
            # Without an answer, the plan does not say that the module has no other domain.
            (RuntimeError("Codex timed out."), None, ["ledger", "rates"]),
        )
        for answer, places, stay in cases:
            (self.root / ".memory/domains.json").write_text(catalog)
            judge = self.module_judge({"RATE = 1": answer}, [drop])
            with self.subTest(answer=answer), patch(JUDGE, side_effect=judge):
                plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
                self.assertEqual(
                    plan["refused"],
                    [
                        f'r: "{term}" stays, because {term}.py has no other domain.'
                        if answer is RATE_ANSWER
                        else f'r: "{term}" stays, because the judge did not read {term}.py.'
                        for term in stay
                    ],
                )
                if places is None:
                    self.assertEqual(plan["items"], [])
                    continue
                (item,) = plan["items"]
                self.assertEqual(item["moved_modules"], places)
                reply = self.apply_plan(plan)
                self.assertEqual((reply["applied"], reply["failed"]), (1, []))
                self.assertEqual(self.maintenance()["count"], 0)
                self.assertNotIn("ledger", self.catalog_domains()["r"]["aliases"])
        # The plan in the background sends no source code, so each such term stays.
        self.tidy_plan_in_background()
        (self.root / ".memory/domains.json").write_text(catalog)
        self.quiet_catalog()
        self.server.tidy_checks.end_pause(self.digest)
        judge = self.module_judge({}, [drop])
        with patch(JUDGE, side_effect=judge) as asked:
            plan = self.poll_tidy_plan()
        self.assertEqual((plan["items"], len(plan["refused"])), ([], 2))
        # A plan of the user can still settle these.
        self.assertEqual(plan["unread_moves"], 1)
        self.assertFalse(
            any("Source file:" in call.args[1] for call in asked.call_args_list)
        )

    def test_a_module_that_comes_after_the_plan_stops_the_removal_of_its_term(
        self,
    ) -> None:
        self.change_catalog(lambda data: data["domains"][0].update(aliases=["tariffs"]))
        first = json.loads((self.root / ".memory/domains.json").read_text())
        domain = first["domains"][0]["id"]
        drop = {**alias_suggestion(domain), "drop_aliases": ["tariffs"]}
        judge = self.module_judge({"RATE = 1": RATE_ANSWER}, [drop])
        with patch(JUDGE, side_effect=judge):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        item = next(item for item in plan["items"] if item["kind"] == "aliases")
        self.add_modules("tariffs.py")
        body = {"token": plan["token"], "items": [item["id"]]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual(reply["applied"], 0)
        self.assertIn("leaves tariffs.py without a domain", reply["failed"][0]["error"])
        self.assertEqual(self.catalog_domains()[domain]["aliases"], ["tariffs"])

    def test_a_plan_of_version_0_8_with_open_modules_keeps_its_changes(self) -> None:
        with patch(JUDGE, side_effect=self.module_judge({"RATE = 1": RATE_ANSWER})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.s.save_tidy_plan({**plan, "other_modules": 1})
        found = self.api("GET", "catalog/tidy").json()
        self.assertEqual(len(found["plan"]["items"]), len(plan["items"]))
        self.assertGreater(found["left"]["modules"], 0)

    def reopen_store(self) -> None:
        """Open the store of the test again, because the server changed the catalog."""
        self.s.close()
        self.s = Store(self.root, self.base / "state", vectors=False)

    def lost_module_plan(self, change: dict, answer: object, **answers: object) -> dict:
        """Prepare a plan whose change leaves ledger.py of Refunds without a domain."""
        self.s.assign_module("ledger.py", "r")
        judge = self.module_judge({"RATE = 1": answer, **answers}, [change])
        with patch(JUDGE, side_effect=judge):
            reply = self.api("POST", "catalog/tidy/prepare", {})
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()["plan"]

    def test_a_merge_moves_a_module_beside_a_local_alias(self) -> None:
        # The ID names returns.py, and a merge moves only the name and the terms.
        domain = {"id": "returns", "name": "Goods sent back"}
        self.api("POST", "catalog/domains", domain)
        self.add_modules("returns.py")
        self.s.db.execute(
            "INSERT INTO alias_proposals(domain,alias,status) VALUES('returns','dump file','accepted')"
        )
        self.s.db.commit()
        merge = {**alias_suggestion("returns"), "action": "merge", "merge_into": "b"}
        moved = ModuleSuggestion(domain="b", new_domain=None, reason="It bills.")
        judge = self.module_judge({"RATE = 1": moved}, [merge])
        with patch(JUDGE, side_effect=judge):
            reply = self.api("POST", "catalog/tidy/prepare", {})
        self.assertEqual(reply.status, 200, reply.body)
        plan = reply.json()["plan"]
        item = next(item for item in plan["items"] if item["kind"] == "merge")
        self.assertEqual(item["moved_modules"], {"returns.py": "b"})
        body = {"token": plan["token"], "items": [item["id"]]}
        result = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((result["applied"], result["failed"]), (1, []))
        self.assertNotIn("returns", self.catalog_domains())
        self.assertIn("returns", self.catalog_domains()["b"]["aliases"])

    def test_a_stop_sends_no_module_of_a_change_to_the_judge(self) -> None:
        self.s.assign_module("ledger.py", "r")
        self.add_modules("rates.py")
        (self.root / "rates.py").write_text("KIND = 'rates'\n")
        git(self.root, "commit", "-aqm", "kind")
        drop = {**alias_suggestion("r"), "drop_aliases": ["ledger"]}
        answer = self.module_judge(
            {"'rates'": RATE_ANSWER, "RATE = 1": RATE_ANSWER}, [drop]
        )
        sent = []

        def stop_at_the_first(judge: object, prompt: str, *args: object) -> str:
            if "Source file:" in prompt:
                sent.append(prompt)
                self.api("POST", "catalog/tidy/stop", {})
            return answer(judge, prompt, *args)

        with patch(JUDGE, side_effect=stop_at_the_first):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual((len(sent), plan["unread_moves"]), (1, 1))
        self.assertIn("the judge did not read ledger.py", plan["refused"][0])

    def test_a_plan_stops_after_three_failures_for_the_modules_of_changes(self) -> None:
        names = [f"rate{number}" for number in range(5)]
        self.s.assign_module("ledger.py", "r")
        self.add_modules(*(f"{name}.py" for name in names))
        for name in names:
            self.s.assign_module(f"{name}.py", "r")
        drop = {**alias_suggestion("r"), "drop_aliases": names}
        failure = RuntimeError("Codex timed out.")
        judge = self.module_judge({"RATE = 1": failure}, [drop])
        with patch(JUDGE, side_effect=judge) as asked:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        read = [call for call in asked.call_args_list if "Source file:" in call.args[1]]
        self.assertEqual((len(read), plan["unanswered"]), (3, ["Codex timed out."]))
        self.assertEqual((plan["unread_moves"], plan["items"]), (1, []))

    def test_the_dialog_of_a_domain_moves_the_modules_of_the_reviewed_change(
        self,
    ) -> None:
        drop = {**alias_suggestion("r"), "drop_aliases": ["ledger"]}
        moved = ModuleSuggestion(domain="b", new_domain=None, reason="It bills.")
        plan = self.lost_module_plan(drop, moved)
        (item,) = [item for item in plan["items"] if item["kind"] == "aliases"]
        self.reopen_store()
        node = self.s.nodes["r"]
        body = {
            "operation": "apply",
            "action": "edit",
            "id": "r",
            "version": self.s.current_catalog_version(),
            "recent": 50,
            "name": node["name"],
            "description": node.get("description", ""),
            "shown": node["aliases"],
            "aliases": [term for term in node["aliases"] if term != "ledger"],
            "modules": [],
            "tidy": {"token": plan["token"], "item": item["id"]},
        }
        reply = self.api("POST", "catalog/domains/change", body)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertIn("ledger", self.catalog_domains()["b"]["aliases"])
        self.assertEqual(self.maintenance()["count"], 0)

    def test_a_module_that_leaves_the_project_after_the_plan_moves_nowhere(
        self,
    ) -> None:
        drop = {**alias_suggestion("r"), "drop_aliases": ["ledger"]}
        moved = ModuleSuggestion(domain="b", new_domain=None, reason="It bills.")
        plan = self.lost_module_plan(drop, moved)
        git(self.root, "rm", "-q", "ledger.py")
        (item,) = [item for item in plan["items"] if item["kind"] == "aliases"]
        body = {"token": plan["token"], "items": [item["id"]]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((reply["applied"], reply["failed"]), (1, []))
        self.assertNotIn("ledger", self.catalog_domains()["b"].get("aliases", []))

    def test_no_new_domain_comes_without_a_module(self) -> None:
        self.s.assign_module("ledger.py", "r")
        new = NewDomain(id="staff", name="Staff pay", description="Pay of the staff.")
        with self.assertRaisesRegex(ValueError, "No module waits for this domain"):
            self.s.create_module_domain(new, ["ledger.py"])
        self.assertNotIn("staff", self.catalog_domains())

    def test_the_id_of_a_new_domain_can_name_its_module(self) -> None:
        new = NewDomain(id="ledger", name="Books", description="The books.")
        self.s.create_module_domain(new, ["ledger.py"])
        self.assertIn("ledger", self.catalog_domains())
        self.assertEqual(self.maintenance()["count"], 0)

    def test_two_failed_modules_and_a_failed_analysis_stop_the_plan(self) -> None:
        self.add_modules("rates.py")
        with patch(JUDGE, side_effect=RuntimeError("Codex timed out.")) as asked:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(asked.call_count, 3)
        self.assertEqual(plan["unanswered"], ["Codex timed out."])

    def test_a_new_domain_names_each_other_file_that_it_places(self) -> None:
        self.add_modules("payroll.py")
        (self.root / "payroll.py").write_text("KIND = 'payroll'\n")
        git(self.root, "commit", "-aqm", "kind")
        new = NewDomain(id="staff", name="Staff pay", description="Pay of the staff.")
        draft = ModuleSuggestion(domain=None, new_domain=new, reason="It pays staff.")
        judge = self.module_judge({"'payroll'": draft, "RATE = 1": RATE_ANSWER})
        with patch(JUDGE, side_effect=judge):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        (item,) = [item for item in plan["items"] if item["kind"] == "new_domain"]
        self.assertEqual(item["placed_modules"], [])
        # A file that comes later has the ID of the domain.
        self.add_modules("staff.py")
        body = {"token": plan["token"], "items": [item["id"]]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual(reply["applied"], 0)
        self.assertIn("also places staff.py", reply["failed"][0]["error"])
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        (item,) = [item for item in plan["items"] if item["kind"] == "new_domain"]
        self.assertEqual(item["placed_modules"], ["staff.py"])
        body["modules"] = {item["id"]: ["staff.py"]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((reply["applied"], reply["failed"]), (1, []))

    def test_the_count_of_a_plan_lists_the_files_once(self) -> None:
        answers: dict[str, object] = {"RATE = 1": RATE_ANSWER}
        for name in ("payroll", "parcels", "exports"):
            (self.root / f"{name}.py").write_text(f"KIND = '{name}'\n")
            new = NewDomain(id=f"{name}_area", name=f"All {name}", description="x")
            answers[f"'{name}'"] = ModuleSuggestion(
                domain=None, new_domain=new, reason="It has its own rules."
            )
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "areas")
        with patch(JUDGE, side_effect=self.module_judge(answers)):
            self.api("POST", "catalog/tidy/prepare", {})
        indexed_code_files.cache_clear()
        real = subprocess.check_output
        with patch.object(subprocess, "check_output", side_effect=real) as run:
            self.assertEqual(count_tidy_changes(self.s), 4)
        listings = [call for call in run.call_args_list if "ls-files" in call.args[0]]
        self.assertEqual(len(listings), 1)

    def test_a_crowded_catalog_sends_no_module_of_a_change(self) -> None:
        self.s.assign_module("ledger.py", "r")
        self.add_modules(*(f"rate{n}.py" for n in range(UNPLACED_MODULES_MAX + 1)))
        drop = {**alias_suggestion("r"), "drop_aliases": ["ledger"]}
        judge = self.module_judge({"RATE = 1": RATE_ANSWER}, [drop])
        with patch(JUDGE, side_effect=judge) as asked:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertFalse(
            any("Source file:" in call.args[1] for call in asked.call_args_list)
        )
        self.assertEqual(plan["unread_moves"], 1)

    def test_a_promotion_keeps_the_ids_and_a_kept_pair_leaves_the_plan(self) -> None:
        def share_a_term(data: dict) -> None:
            first, second = data["domains"][:2]
            first.setdefault("aliases", []).append("sync " + second["name"].lower())

        self.change_catalog(share_a_term)
        with patch(JUDGE, side_effect=self.module_judge({"RATE = 1": RATE_ANSWER})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        ids = {item["kind"]: item["id"] for item in plan["items"]}
        self.assertEqual(set(ids), {"keep_overlap", "place_module"})
        self.s.db.execute(
            "INSERT INTO alias_proposals(domain,alias,status) VALUES('s','dump file','accepted')"
        )
        self.s.db.commit()
        reply = self.api("POST", "aliases/promote", {"all": True})
        self.assertEqual(reply.status, 200, reply.body)
        after = self.api("GET", "catalog/tidy").json()["plan"]
        self.assertEqual({i["kind"]: i["id"] for i in after["items"]}, ids)

        def waiting() -> int:
            self.server.project_work_counts.clear()
            return self.request("GET", "api/projects").json()[0]["tidy_changes"]

        self.assertEqual(waiting(), 2)
        # The user keeps the pair in Alias overlaps, so the plan has no decision for it.
        (pair,) = [i for i in after["items"] if i["kind"] == "keep_overlap"]
        body = {"overlaps": pair["overlaps"]}
        self.assertEqual(self.api("POST", "catalog/overlaps/keep", body).status, 200)
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        self.assertEqual([i["kind"] for i in plan["items"]], ["place_module"])
        self.assertEqual((waiting(), plan["refused"]), (1, after["refused"]))

    def test_a_module_move_changes_no_file_of_another_domain(self) -> None:
        # The folder places the first file, so the term of Refunds places only the other one.
        for folder in ("shop/reports", "shop/desk"):
            (self.root / folder).mkdir(parents=True)
            (self.root / folder / "tariffs.py").write_text("KIND = 'tariff'\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")

        def name_the_files(data: dict) -> None:
            nodes = {node["id"]: node for node in data["domains"]}
            nodes["s"].setdefault("aliases", []).append("reports")
            nodes["r"].setdefault("aliases", []).append("desk")

        self.change_catalog(name_the_files)
        drop = {**alias_suggestion("r"), "drop_aliases": ["desk"]}
        moved = ModuleSuggestion(domain="b", new_domain=None, reason="It bills.")
        plan = self.lost_module_plan(drop, RATE_ANSWER, **{"'tariff'": moved})
        self.assertNotIn("aliases", [item["kind"] for item in plan["items"]])
        self.assertIn(
            "also places shop/reports/tariffs.py in b", " ".join(plan["refused"])
        )

    def test_a_module_without_a_commit_is_named_and_stays_open(self) -> None:
        (self.root / "tariffs.py").write_text("KIND = 'tariff'\n")
        git(self.root, "add", "tariffs.py")
        self.s.assign_module("tariffs.py", "r")
        drop = {**alias_suggestion("r"), "drop_aliases": ["tariffs"]}
        plan = self.lost_module_plan(drop, RATE_ANSWER)
        self.assertEqual(plan["unread_moves"], 1)
        self.assertIn("tariffs.py", plan["unanswered"][0])

    def test_a_judge_that_is_down_gets_few_requests(self) -> None:
        self.add_modules(*(f"rate{number}.py" for number in range(5)))

        term = "amber tag"
        self.change_catalog(
            lambda data: data["domains"].extend(
                [
                    {"id": "p", "name": "Amber"},
                    {"id": "q", "name": "Q", "aliases": [term]},
                ]
            )
        )
        self.reopen_store()
        self.s.start(term, f"Print the {term}")
        self.s.record_host_turn(term, term, term, None)
        self.s.recall(term, f"Print the {term}", term)
        with patch(JUDGE, side_effect=RuntimeError("Codex timed out.")) as asked:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(asked.call_count, 3)
        self.assertEqual((plan["items"], plan["unread_pairs"]), ([], 1))

    def test_one_name_with_two_places_names_the_conflict(self) -> None:
        (self.root / "desk").mkdir()
        (self.root / "desk/ledger.py").write_text("KIND = 'desk'\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        shared = ModuleSuggestion(domain=None, new_domain=None, reason="Many use it.")
        judge = self.module_judge({"RATE = 1": RATE_ANSWER, "'desk'": shared})
        with patch(JUDGE, side_effect=judge):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        reply = self.apply_plan(plan)
        self.assertEqual(reply["applied"], 1)
        self.assertIn("a different place", reply["failed"][0]["error"])

    def test_the_user_can_apply_a_plan_with_more_than_500_changes(self) -> None:
        self.s.assign_module("ledger.py", "r")
        names = [f"old_{number}" for number in range(501)]
        self.change_catalog(lambda data: data.update(shared_modules=names))
        with patch(JUDGE, side_effect=self.module_judge({})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(len(plan["items"]), 501)
        body = {"token": plan["token"], "items": [item["id"] for item in plan["items"]]}
        # Each change writes the catalog, so the test only looks at the request.
        target = "mem_construct.ui.interface.handler.apply_tidy_items"
        with patch(target, return_value={}) as applied:
            reply = self.api("POST", "catalog/tidy/apply", body)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(len(applied.call_args.args[2]), 501)

    def test_a_pair_that_a_placement_creates_is_left_for_the_user(self) -> None:
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["overlaps"], 0)

        def share_a_term(data: dict) -> None:
            first, second = data["domains"][:2]
            first.setdefault("aliases", []).append("sync " + second["name"].lower())

        self.change_catalog(share_a_term)
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["overlaps"], 1)

    def test_the_tidy_plan_says_why_it_left_out_a_suggested_alias(self) -> None:
        name = self.s.nodes["s"]["name"].lower()
        health = [alias_suggestion("r", name)]
        answer = self.module_judge({"RATE = 1": RATE_ANSWER}, health)
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual([item["kind"] for item in plan["items"]], ["place_module"])
        reason = f'r: "{name}" cannot be a new alias because it overlaps domain s.'
        self.assertEqual((plan["refused"], plan["problems"]), ([reason], []))

    def test_a_refused_alias_leaves_the_other_terms_in_the_tidy_plan(self) -> None:
        name = self.s.nodes["s"]["name"].lower()
        health = [alias_suggestion("r", name, "money back", "cash return")]
        answer = self.module_judge({"RATE = 1": RATE_ANSWER}, health)
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        item = next(item for item in plan["items"] if item["kind"] == "aliases")
        self.assertEqual(item["add_aliases"], ["money back", "cash return"])
        self.assertEqual(len(plan["refused"]), 1)

        # An alias accepted on this computer keeps the catalog version of the plan.
        self.s.start("parcel", "Send the parcel.")
        self.s.propose_aliases("parcel", "s", ["cash return"])
        (proposal,) = self.s.alias_proposals()
        self.s.decide_alias(proposal["id"], True)
        shown = self.api("GET", "catalog/tidy").json()["plan"]
        item = next(item for item in shown["items"] if item["kind"] == "aliases")
        self.assertEqual(item["add_aliases"], ["money back"])

        body = {"token": shown["token"], "items": [item["id"]]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((reply["applied"], reply["failed"]), (1, []))
        self.assertEqual(reply["plan"]["refused"], shown["refused"])
        nodes = json.loads(self.s.catalog_path().read_text())["domains"]
        aliases = next(node for node in nodes if node["id"] == "r")["aliases"]
        self.assertIn("money back", aliases)
        self.assertNotIn("cash return", aliases)
        self.assertNotIn(name, aliases)

    def test_one_tidy_plan_reads_each_module_until_the_user_stops_it(self) -> None:
        self.add_modules(*(f"rate{number}.py" for number in range(11)))
        answer = self.module_judge({"RATE = 1": RATE_ANSWER})
        runs = []

        def stop_at_the_second(judge: object, prompt: str, *args: object) -> str:
            if "Source file:" in prompt:
                runs.append(self.api("GET", "catalog/tidy").json()["run"])
                if len(runs) == 2:
                    self.api("POST", "catalog/tidy/stop", {})
            return answer(judge, prompt, *args)

        with patch(JUDGE, side_effect=stop_at_the_second):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        # The page shows the progress, and the plan keeps the modules with an answer.
        self.assertEqual(
            [(run["done"], run["total"]) for run in runs], [(0, 12), (1, 12)]
        )
        self.assertEqual((len(plan["items"]), plan["unread_modules"]), (2, 10))
        self.assertEqual(plan["unanswered"], [])
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual((len(plan["items"]), plan["unread_modules"]), (12, 0))

    def test_a_broken_module_judge_leaves_a_part_without_an_answer(self) -> None:
        self.add_modules("rates.py", "taxes.py", "tips.py")
        answer = self.module_judge({"RATE = 1": RuntimeError("Codex timed out.")})
        with patch(JUDGE, side_effect=answer):
            reply = self.api("POST", "catalog/tidy/prepare", {}).json()
        self.assertEqual(reply["plan"]["unanswered"], ["Codex timed out."])
        self.assertEqual(reply["plan"]["problems"], [])
        self.assertEqual(reply["plan"]["unread_modules"], 4)
        self.assertEqual(reply["run"]["error"], "Codex timed out.")

    def test_a_background_plan_takes_the_suggestions_of_the_module_check(self) -> None:
        self.tidy_plan_in_background()

        def module_prompts() -> int:
            return sum("Source file:" in call.args[1] for call in judge.call_args_list)

        answer = self.module_judge({"RATE = 1": RATE_ANSWER})
        with patch(JUDGE, side_effect=answer) as judge:
            # Without the module check, the plan sends no source code.
            plan = self.poll_tidy_plan()
            self.assertEqual((plan["items"], plan["unread_modules"]), ([], 1))
            self.assertEqual(module_prompts(), 0)
            # With it, the plan waits for the check. A check that the user stopped has not ended.
            self.s.save_tidy_plan({**plan, "catalog_version": "old"})
            old = self.api("GET", "catalog/tidy").json()["plan"]["token"]
            self.allow_module_check()
            self.server.tidy_checks.end_pause(self.digest)
            start = self.server.module_checks.start_due
            with patch.object(self.server.module_checks, "start_due"):
                self.assertEqual(self.poll_tidy_plan()["token"], old)
            self.assertEqual(module_prompts(), 0)
            start(self.digest, 0)
            self.server.module_checks.checks[self.digest].running.join(30)
            plan = self.poll_tidy_plan()
            self.assertEqual(module_prompts(), 1)
        self.assertEqual([item["module"] for item in plan["items"]], ["ledger.py"])
        self.assertEqual(plan["unread_modules"], 0)

    def test_a_catalog_change_while_the_judge_reads_modules_ends_the_plan(self) -> None:
        path = self.root / ".memory/domains.json"

        def answer(judge: object, prompt: str, *args: object) -> str:
            data = json.loads(path.read_text())
            data["domains"].append({"id": "y", "name": "Yards"})
            path.write_text(json.dumps(data))
            return json.dumps(RATE_ANSWER)

        with patch(JUDGE, side_effect=answer) as judge:
            reply = self.api("POST", "catalog/tidy/prepare", {})
        judge.assert_called_once()
        self.assertEqual(reply.status, 400)
        self.assertIsNone(self.api("GET", "catalog/tidy").json()["plan"])
        # The answer of the judge stays.
        self.assertEqual(list(self.maintenance()["suggestions"]), ["ledger.py"])

    def test_one_judge_gets_all_modules_of_a_plan(self) -> None:
        self.add_modules("rates.py")
        names = []

        def answer(judge: JudgeAgent, prompt: str, *args: object) -> str:
            names.append(judge.name)
            # The user selects another judge while this one reads.
            os.environ["MEMORY_JUDGE_PROVIDER"] = "claude"
            if "Source file:" in prompt:
                return json.dumps(RATE_ANSWER)
            return json.dumps({"suggestions": []})

        with (
            patch.dict(os.environ, {"MEMORY_JUDGE_PROVIDER": "codex"}),
            patch(JUDGE, side_effect=answer),
        ):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual((names, plan["judge"]), (["Codex"] * 3, "Codex"))

    def test_a_tidy_plan_counts_the_modules_of_a_crowded_catalog(self) -> None:
        self.add_modules(*(f"rate{n}.py" for n in range(UNPLACED_MODULES_MAX)))
        answer = self.module_judge({})
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertTrue(plan["needs_more_domains"])
        self.assertEqual(plan["unread_modules"], UNPLACED_MODULES_MAX + 1)
        self.assertEqual((plan["items"], plan["problems"]), ([], []))

    def test_a_term_that_places_a_module_waits_for_the_user(self) -> None:
        self.tidy_plan_in_background()
        (self.root / "shop/ledgers").mkdir(parents=True)
        (self.root / "shop/ledgers/rows.py").write_text("ROWS = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        # One term is the name of a file, one of a subfolder, and one of no module.
        terms = {"s": "ledger", "b": "ledgers", "r": "money back"}
        health = [alias_suggestion(domain, term) for domain, term in terms.items()]
        with patch(JUDGE, return_value=json.dumps({"suggestions": health})):
            plan = self.poll_tidy_plan()
        self.assertEqual([item["domain"] for item in plan["applied"]], ["r"])
        waiting = {
            item["domain"]: (item["risk"], item["placed_modules"])
            for item in plan["items"]
        }
        expected = {
            "s": ("review", ["ledger.py"]),
            "b": ("review", ["shop/ledgers/rows.py"]),
        }
        self.assertEqual(waiting, expected)
        modules = self.maintenance()["uncovered_modules"]
        self.assertEqual(modules, ["ledger.py", "shop/ledgers/rows.py"])
        # The user can still apply such a change.
        body = {"token": plan["token"], "items": [plan["items"][0]["id"]]}
        for modules in ("ledger.py", ["ledger.py"], {"t1": "ledger.py"}, {"t1": [1]}):
            reply = self.api("POST", "catalog/tidy/apply", {**body, "modules": modules})
            self.assertEqual(reply.status, 400)
        # The page did not name the module, for example because its file came later.
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual(reply["applied"], 0)
        self.assertIn("also places ledger.py", reply["failed"][0]["error"])
        # The approval of another change does not count. The list can also be long.
        body["modules"] = {"other": ["ledger.py"]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual(reply["applied"], 0)
        paths = [f"{'folder/' * 10}{number}.py" for number in range(1000)]
        body["modules"] = {body["items"][0]: ["ledger.py", *paths]}
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((reply["applied"], reply["failed"]), (1, []))

    def test_a_withdrawn_alias_stops_the_automatic_save(self) -> None:
        (self.root / "shop/ledgers").mkdir(parents=True)
        (self.root / "shop/ledgers/rows.py").write_text("ROWS = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        self.s.start("task", "Refund")
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO alias_proposals(task,domain,alias,status) "
                "VALUES('task','b','ledgers','accepted')"
            )
        term = alias_suggestion("s", "money")
        answer = self.module_judge({"RATE = 1": RATE_ANSWER}, [term])
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(plan["items"][0]["risk"], "safe")
        path = self.root / ".memory/domains.json"
        before = path.read_text()

        def formatted(root: Path, path: Path, text: str, command: str) -> str:
            # Another process withdraws the alias while the formatter runs.
            other = type(self.s)(self.root)
            try:
                other.withdraw_aliases([row["id"] for row in other.local_aliases()])
            finally:
                other.close()
            return text

        formatter = "mem_construct.memory.application.store_catalog.format_catalog"
        with (
            patch(formatter, formatted),
            self.server.open_store(self.digest, vectors=False) as store,
        ):
            apply_safe_items(store, plan["token"])
        self.assertEqual(path.read_text(), before)

    def test_a_term_that_adds_a_domain_to_a_module_waits_for_the_user(self) -> None:
        self.tidy_plan_in_background()
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["shared_modules"] = ["ledger"]
        next(d for d in data["domains"] if d["id"] == "b")["aliases"] = ["rows"]
        path.write_text(json.dumps(data))
        (self.root / "shop/ledgers").mkdir(parents=True)
        (self.root / "shop/ledgers/rows.py").write_text("ROWS = 1\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "more")
        self.quiet_catalog()
        # One term names a shared module, and one a folder of a module of another domain.
        health = [
            alias_suggestion(domain, term)
            for domain, term in (("s", "ledger"), ("r", "ledgers"))
        ]
        with patch(JUDGE, return_value=json.dumps({"suggestions": health})):
            plan = self.poll_tidy_plan()
        self.assertEqual(plan.get("applied", []), [])
        self.assertEqual(
            {
                item["domain"]: (item["risk"], item["placed_modules"])
                for item in plan["items"]
            },
            {
                "s": ("review", ["ledger.py"]),
                "r": ("review", ["shop/ledgers/rows.py"]),
            },
        )

    def test_the_module_check_stops_when_the_user_selects_another_judge(self) -> None:
        self.add_modules("rates.py")
        self.allow_module_check()
        self.quiet_catalog()

        def answer(judge: object, prompt: str, *args: object) -> str:
            os.environ["MEMORY_JUDGE_PROVIDER"] = "claude"
            return json.dumps(RATE_ANSWER)

        with (
            patch.dict(os.environ, {"MEMORY_JUDGE_PROVIDER": "codex"}),
            patch(JUDGE, side_effect=answer) as judge,
        ):
            self.finish_module_check()
        judge.assert_called_once()

    def test_a_plan_names_the_modules_that_wait_for_a_commit(self) -> None:
        self.s.assign_module("ledger.py", "r")
        (self.root / "draft.py").write_text("")
        git(self.root, "add", "draft.py")
        with patch(JUDGE, return_value=json.dumps({"suggestions": []})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual((plan["items"], plan["unread_modules"]), ([], 0))
        self.assertIn("Modules without a commit: 1.", plan["problems"][0])

    def test_an_invalid_judge_setting_ends_the_module_check_with_its_reason(
        self,
    ) -> None:
        self.allow_module_check()
        self.quiet_catalog()
        with (
            patch.dict(os.environ, {"MEMORY_JUDGE_EFFORT": "huge"}),
            patch(JUDGE) as judge,
        ):
            self.finish_module_check()
            state = self.api("POST", "catalog/modules/auto-check", {}).json()
        judge.assert_not_called()
        self.assertIn("MEMORY_JUDGE_EFFORT", state["error"])

    def test_a_placed_module_leaves_the_plan(self) -> None:
        term = alias_suggestion("s", "ledger")
        answer = self.module_judge({"RATE = 1": RATE_ANSWER}, [term])
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        kinds = {item["kind"]: item["id"] for item in plan["items"]}
        self.assertEqual(set(kinds), {"aliases", "place_module"})
        body = {
            "token": plan["token"],
            "items": [kinds["aliases"]],
            "modules": {kinds["aliases"]: ["ledger.py"]},
        }
        reply = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((reply["applied"], reply["plan"]["items"]), (1, []))
        # Nothing is left to decide, so the plan names no refused change either.
        self.assertEqual(reply["plan"]["refused"], [])

    def test_a_file_that_came_after_the_plan_stops_the_automatic_save(self) -> None:
        health = [
            alias_suggestion(domain, term)
            for domain, term in (("s", "parcel"), ("r", "money back"), ("b", "tariff"))
        ]
        answer = self.module_judge({"RATE = 1": RATE_ANSWER}, health)
        with patch(JUDGE, side_effect=answer):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        risks = {item["domain"]: item["risk"] for item in plan["items"][:3]}
        self.assertEqual(risks, dict.fromkeys("srb", "safe"))
        self.add_modules("parcel.py")

        def shown() -> dict:
            items = self.api("GET", "catalog/tidy").json()["plan"]["items"]
            return {
                item["domain"]: (item["risk"], item["placed_modules"])
                for item in items
                if item["kind"] == "aliases"
            }

        # The page shows the new effect, also without a new plan. One check of the plan
        # reads the files once.
        reader = "mem_construct.memory.application.store_domains.tracked_code_files"
        with patch(reader) as read:
            shown()
        read.assert_not_called()
        parcel = ("review", ["parcel.py"])
        self.assertEqual(shown(), {"s": parcel, "r": ("safe", []), "b": ("safe", [])})

        def formatted(root: Path, path: Path, text: str, command: str) -> str:
            # Another file comes while the server saves the term with its name.
            if "tariff" in text:
                self.add_modules("tariff.py")
            return text

        formatter = "mem_construct.memory.application.store_catalog.format_catalog"
        with patch(formatter, formatted):
            apply_safe_items(self.s, plan["token"])
        self.assertEqual(shown(), {"s": parcel, "b": ("review", ["tariff.py"])})
        applied = self.api("GET", "catalog/tidy").json()["plan"]["applied"]
        self.assertEqual([item["domain"] for item in applied], ["r"])

    def test_a_catalog_change_ends_the_pause_also_while_a_module_waits(self) -> None:
        self.tidy_plan_in_background()
        checks = self.server.tidy_checks
        with patch(JUDGE, return_value="no JSON"):
            failed = self.poll_tidy_plan()
        self.assertIsNotNone(checks.latest_error(self.digest))
        self.allow_module_check()
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        answer = self.module_judge({"RATE = 1": RATE_ANSWER})
        with patch(JUDGE, side_effect=answer):
            # The catalog is not quiet, and the module waits for its check.
            self.poll_tidy_plan()
            self.assertIsNone(checks.latest_error(self.digest))
            self.quiet_catalog()
            self.finish_module_check()
            plan = self.poll_tidy_plan()
        self.assertNotEqual(plan["token"], failed["token"])
        self.assertEqual([item["module"] for item in plan["items"]], ["ledger.py"])

    def test_a_failed_look_at_a_module_releases_its_claim(self) -> None:
        opener = self.server.store_opener(self.digest)
        with (
            patch.object(ModuleStore, "modules_to_judge", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            judge_module_domain(opener, "ledger.py", only_waiting=True)
        self.assertTrue(self.s.claim_module("ledger.py"))

    def test_a_module_that_another_run_settled_is_not_sent_again(self) -> None:
        opener = self.server.store_opener(self.digest)
        self.s.keep_module_suggestion("ledger.py", RATE_ANSWER)
        with patch(JUDGE) as judge:
            found = judge_module_domain(opener, "ledger.py", only_waiting=True)
            self.assertIsNone(found)
            judge.assert_not_called()
        self.assertTrue(self.s.claim_module("ledger.py"))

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
        term = alias_suggestion("s", "parcel")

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
        # The unreadable file does not hide the error of the judge.
        self.add_modules("credentials.py", "rates.py", "taxes.py", "tips.py")
        self.allow_module_check()
        self.quiet_catalog()
        with patch(JUDGE, side_effect=RuntimeError("Codex timed out.")) as judge:
            self.finish_module_check()
            self.assertEqual(judge.call_count, 3)
            errors = self.maintenance()["errors"]
            self.assertIn("readable file", errors["credentials.py"])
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

    def test_a_suggestion_names_the_closest_other_domain(self) -> None:
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        catalog["domains"].append({"id": "books", "name": "Books"})
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        other = {"domain": "books", "reason": "It has no books."}
        answer = {"domain": "r", "new_domain": None, "reason": "It holds the rate."}
        path, body = "catalog/modules/suggest", {"module": "ledger.py"}
        with patch(JUDGE) as judge:
            for invalid in (
                {"domain": "r", "reason": "The same domain."},
                {"domain": "gone", "reason": "An unknown domain."},
                {"domain": "books"},
                {"domain": "books", "reason": " "},
                "books",
            ):
                with self.subTest(considered=invalid):
                    judge.return_value = json.dumps(
                        {**answer, "also_considered": invalid}
                    )
                    self.assertGreaterEqual(self.api("POST", path, body).status, 400)
            # The judge gives null when no other domain is close.
            judge.return_value = json.dumps({**answer, "also_considered": None})
            reply = self.api("POST", path, body).json()
            self.assertEqual(reply, {"suggestion": answer})
            full = {**answer, "also_considered": other}
            judge.return_value = json.dumps(full)
            self.assertEqual(self.api("POST", path, body).json(), {"suggestion": full})
        self.assertEqual(self.maintenance()["suggestions"], {"ledger.py": full})
        # The suggestion stays without a domain that the catalog no longer has.
        catalog["domains"].pop()
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        self.assertEqual(self.maintenance()["suggestions"], {"ledger.py": answer})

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
