"""Place modules in the catalog through the raw requests of memc ui."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_ui import ServerFixture

from mem_construct.classification.domain.catalog import classify
from mem_construct.classification.infrastructure.catalog_files import tracked_code_files
from mem_construct.classification.domain.modules import ModuleSuggestion, NewDomain
from mem_construct.memory.application.store_modules import UNPLACED_MODULES_MAX


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.check_output(
        ["git", "-C", str(root), *identity, *args], text=True
    ).strip()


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
