import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_construct.classification.domain.catalog import (
    catalog_overlaps,
    checked_catalog,
    classify,
    path_scopes,
    path_text,
    rule_labels,
)
from mem_construct.agents.interface.hooks import context, hook
from mem_construct.agents.infrastructure.install import install_repository
from mem_construct.agents.interface.codex import uncached_tokens
from mem_construct.memory.application.store import Store


LABELING_COUNTS = (
    "by_scope_source",
    "issue_requests_sent",
    "issue_requests_followed",
    "worked_with_issue_key",
    "worked_with_issue_key_no_domain",
)


class ProjectCatalogTests(unittest.TestCase):
    def test_generic_verbs_do_not_select_the_cli(self):
        path = Path(__file__).resolve().parents[1] / ".memory/domains.json"
        nodes = checked_catalog(json.loads(path.read_text()))
        self.assertEqual(rule_labels("Update the README", nodes)[1], ["unknown"])
        self.assertEqual(
            rule_labels("Update the retrieval tests", nodes)[1], ["memory"]
        )


class ProjectFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.repo("main")
        cp = self.root / ".memory/domains.json"
        cp.parent.mkdir()
        cp.write_text(
            json.dumps(
                {
                    "version": 1,
                    "domains": [
                        {"id": "b", "name": "Billing"},
                        {
                            "id": "r",
                            "parent": "b",
                            "name": "Refunds",
                            "aliases": ["refund"],
                        },
                        {"id": "s", "name": "Shipping"},
                    ],
                }
            )
        )
        env = patch.dict(
            os.environ,
            {
                "MEMORY_STATE": str(self.base / "state"),
                "MEMORY_SOCKET": str(self.base / "missing.sock"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.s = Store(self.root)
        self.s.start("old", "refund")
        self.s.start("new", "refund", scopes=["r"])

    def repo(self, name):
        root = self.base / name
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        return root

    def record(self, text, scope):
        mid = self.s.submit("old", text, "Evidence for this record.", [scope])["id"]
        self.s.edit(mid, "verify", "Confirmed by maintainer.")
        return mid


class MemoryTests(ProjectFixture):
    def test_recall_and_corrections(self):
        ship = self.record("Round the charge.", "s")
        bill = self.record("Round the charge down.", "r")
        self.assertEqual(
            self.s.recall("new", "charge", "initial")["records"][0]["id"], bill
        )
        self.s.edit(bill, "scope", scopes=["s"])
        self.s.edit(ship, "scope", scopes=["r"])
        self.assertEqual(
            self.s.recall("new", "charge", "second")["records"][0]["id"], ship
        )
        self.s.edit(ship, "verify", "revised", replaces=bill)
        self.assertNotIn(
            bill, [r["id"] for r in self.s.recall("new", "charge")["records"]]
        )
        self.s.edit(ship, "forget")
        self.assertEqual(self.s.recall("old", "charge")["records"], [])
        self.s.edit(ship, "restore")
        self.assertEqual(self.s.recall("old", "charge")["records"][0]["id"], ship)
        self.assertFalse(
            Store(self.repo("separate"))
            .db.execute("SELECT id FROM memories")
            .fetchall()
        )

    def test_policy_replay(self):
        self.record("Refund contract", "r")
        one = self.s.recall("new", "refund", "initial")
        self.assertEqual(one, Store(self.root).recall("new", "refund", "initial"))

    def test_initial_coverage_and_budget(self):
        self.record("Refund shipping rule about packaging.", "r")
        ship = self.record("Shipping policy for packing.", "s")
        refund = self.record("Refund policy for prepaid orders.", "r")
        self.s.start("both", "Refund and shipping policies.", scopes=["r", "s"])
        result = self.s.recall(
            "both",
            "Refund policy for prepaid orders and shipping policy for packing.",
        )
        self.assertEqual(result["action"], "cover")
        self.assertEqual({x["id"] for x in result["records"]}, {ship, refund})
        self.s.start("one", "Refund", scopes=["r"])
        self.assertEqual(len(self.s.recall("one", "Refund policy")["records"]), 1)
        with patch.dict(os.environ, {"MEMORY_RECALL_TOKEN_BUDGET": "8"}):
            self.s.start("tiny", "Refund", scopes=["r"])
            self.assertEqual(self.s.recall("tiny", "Refund policy")["records"], [])

    def test_rule_examples_require_confirmation_and_survive_restart(self):
        mid = self.s.submit(
            "old", "Round the charge down.", "Observed", ["r"], "rule", "18 yields 18"
        )["id"]
        with self.assertRaises(ValueError):
            self.s.edit(mid, "verify", "Tested the claim.")
        self.assertEqual(self.s.inspect(mid)["status"], "candidate")
        verified = self.s.edit(
            mid, "verify", "Oracle checked 18.", example="18 yields 17"
        )
        self.assertEqual(verified["proposed_example"], "18 yields 18")
        payload = context(Store(self.root).recall("new", "Round the charge down."))
        self.assertIn("18 yields 17", payload)
        self.assertNotIn("18 yields 18", payload)
        replacement = self.s.submit(
            "old", "A replacement.", "New contract", ["r"], "rule"
        )["id"]
        with self.assertRaises(ValueError):
            self.s.edit(replacement, "verify", "New proof", replaces=mid)
        self.assertEqual(self.s.inspect(mid)["status"], "active")

    def test_scope_coverage_can_use_different_vocabulary(self):
        ledger = self.record("Accrue seventeen units.", "r")
        carrier = self.record("Reserve five places.", "s")
        self.s.start("joint", "Prepare a joint estimate @domain(b) @domain(s)")
        result = self.s.recall("joint", "Prepare a joint estimate.")
        self.assertEqual({r["id"] for r in result["records"]}, {ledger, carrier})

    def test_cli_check_example(self):
        mid = self.s.submit("old", "Refund amount.", "Contract", ["r"], "rule")["id"]
        prefix = [
            sys.executable,
            "-m",
            "mem_construct.cli",
            "--project",
            str(self.root),
        ]
        fail = subprocess.run(
            prefix
            + [
                "check",
                "--example",
                "18 yields 17",
                str(mid),
                "--",
                sys.executable,
                "-c",
                "raise SystemExit(1)",
            ],
            capture_output=True,
        )
        self.assertNotEqual(fail.returncode, 0)
        self.assertIsNone(self.s.inspect(mid)["example"])
        subprocess.run(
            prefix
            + [
                "check",
                # The web UI copies this form.
                "--example=--18 yields 17",
                str(mid),
                "--",
                sys.executable,
                "-c",
                "assert 18//17*17 == 17",
            ],
            capture_output=True,
            check=True,
        )
        self.assertEqual(self.s.inspect(mid)["example"], "--18 yields 17")
        self.assertIsNone(uncached_tokens({"input_tokens": 200}))

    def test_unknown_scope_searches_the_project(self):
        self.record("Shipping credit uses a separate divisor.", "s")
        bill = self.record("Refunds round down to seventeen cents.", "r")
        self.s.start(
            "ambiguous", "Explain the rounding calculation.", scopes=["unknown"]
        )
        result = self.s.recall("ambiguous", "seventeen cents")
        self.assertIn(bill, [r["id"] for r in result["records"]])

    def test_return_instruction_does_not_request_returns_domain(self):
        nodes = {"returns": {"name": "Returns", "aliases": ["return"]}}
        self.assertEqual(
            rule_labels("Return the number recorded in returns.py.", nodes)[1],
            ["unknown"],
        )
        self.assertEqual(
            rule_labels("Apply the return policy to the order.", nodes)[1], ["returns"]
        )

    def test_changed_paths_vote_for_domains(self):
        nodes = {
            "users": {"name": "Users", "aliases": ["user"], "background": True},
            "quotas": {"name": "Quotas", "aliases": ["quota"]},
            "billing": {"name": "Billing"},
            "export": {"name": "Export"},
            "tax": {"name": "Tax"},
            "reports": {"name": "Reports"},
        }
        self.assertEqual(
            path_text("src/UserQuota-api/quota_limits.test.ts"),
            "src User Quota api quota limits test",
        )
        # A background domain drops out when another domain has the share.
        self.assertEqual(
            path_scopes(["users/quota.ts", "users/model.py", "README"], nodes),
            ["quotas"],
        )
        self.assertEqual(path_scopes(["users/model.py"], nodes), ["users"])
        # A path can name more than one domain. The label keeps 3 of the four.
        self.assertEqual(
            path_scopes(
                ["billing/tax_export/Reports.py", "billing/tax/export_reports.ts"],
                nodes,
            ),
            ["billing", "export", "reports"],
        )
        self.assertEqual(
            path_scopes(
                ["billing/tax_export/Reports.py", "billing/a.ts", "quota/b.ts"], nodes
            ),
            ["billing"],
        )
        self.assertEqual(
            path_scopes(["billing/a.ts", "tax/b.ts", "quota/c"], nodes), []
        )
        self.assertEqual(path_scopes([], nodes), [])

    def test_background_domains_label_a_task_only_when_nothing_else_matches(self):
        nodes = {
            "users": {"name": "Users", "aliases": ["user"], "background": True},
            "api": {"name": "API", "aliases": ["endpoint"], "background": True},
            "quotas": {"name": "Quotas", "aliases": ["quota"]},
        }
        self.assertEqual(
            rule_labels("Add an endpoint for the quota of a user.", nodes)[1],
            ["quotas"],
        )
        # Background domains still label a task that names no other domain.
        self.assertEqual(
            rule_labels("Add an endpoint that renames a user.", nodes)[1],
            ["users", "api"],
        )
        labels = classify("Add an endpoint for the quota of a user.", nodes)
        self.assertEqual(labels["scopes"], ["quotas"])
        # An explicit tag still wins.
        self.assertEqual(
            classify("Fix @domain(users) quota names.", nodes)["scopes"],
            ["users"],
        )
        with self.assertRaises(ValueError):
            checked_catalog(
                {
                    "version": 1,
                    "domains": [{"id": "u", "name": "U", "background": "yes"}],
                }
            )

    def test_background_domains_with_modules_families_and_overlaps(self):
        nodes = {
            "clusters": {
                "id": "clusters",
                "name": "Clusters",
                "aliases": ["cluster"],
                "background": True,
            },
            "debts": {
                "id": "debts",
                "name": "Debts",
                "aliases": ["debt", "process_debts"],
            },
            "quotas": {
                "id": "quotas",
                "name": "Quotas",
                "aliases": ["quota", "cluster quota"],
            },
            "billing": {"id": "billing", "name": "Billing"},
            "billing_api": {
                "id": "billing_api",
                "parent": "billing",
                "name": "Billing API",
                "background": True,
            },
        }
        # A module name counts when the rules found only background domains.
        labels = classify("Fix process_debts.py for the cluster.", nodes)
        self.assertEqual(
            (labels["scopes"], labels["scope_source"]), (["debts"], "module_name")
        )
        # A background child does not hide its foreground parent.
        self.assertEqual(
            rule_labels("Fix the billing API for quotas.", nodes)[1],
            ["quotas", "billing"],
        )
        # A foreground alias that contains a background label is not an overlap.
        self.assertEqual(catalog_overlaps(nodes), [])
        nodes["clusters"]["aliases"].append("cluster quota limit")
        # A background alias that contains a foreground label can never win.
        self.assertIn(
            {
                "domain": "clusters",
                "alias": "cluster quota limit",
                "also_labels": "quotas",
            },
            catalog_overlaps(nodes),
        )

    def test_an_id_overlaps_only_an_alias_with_the_same_words(self):
        nodes = {
            "patient": {"id": "patient", "name": "Patients", "aliases": ["patient"]},
            "patient_visits": {"id": "patient_visits", "name": "Upcoming visits"},
        }
        # The keyword rules do not read the ID, so part of it labels no domain.
        self.assertEqual(rule_labels("Fix the patient page.", nodes)[1], ["patient"])
        self.assertEqual(catalog_overlaps(nodes), [])
        for alias, conflict in (
            ("patient visits page", None),
            ("patient visits", "it overlaps domain patient_visits"),
        ):
            words = frozenset(alias.split())
            self.assertEqual(
                Store.alias_conflict(nodes, "patient", words), conflict, alias
            )
        # An ID inside a longer alias is not an overlap.
        nodes["patient"]["aliases"].append("patient visits page")
        self.assertEqual(catalog_overlaps(nodes), [])
        # The module classifier matches the whole ID.
        nodes["patient"]["aliases"].append("patient_visits")
        self.assertEqual(
            catalog_overlaps(nodes),
            [
                {
                    "domain": "patient",
                    "alias": "patient_visits",
                    "also_labels": "patient_visits",
                }
            ],
        )
        # Neither a family nor a background domain makes the same words safe.
        for fields in ({"parent": "patient"}, {"background": True}):
            with self.subTest(fields=fields):
                related = {
                    **nodes,
                    "patient_visits": {**nodes["patient_visits"], **fields},
                }
                self.assertEqual(
                    [row["alias"] for row in catalog_overlaps(related)],
                    ["patient_visits"],
                )

    def test_a_task_that_names_a_child_and_its_parent_gets_both(self):
        nodes = self.s.nodes
        self.assertEqual(
            rule_labels("Fix the refund rounding on billing invoices.", nodes)[1],
            ["b", "r"],
        )
        self.assertEqual(rule_labels("Fix the refund rounding.", nodes)[1], ["r"])
        # A child name that contains the parent name does not name the parent.
        nested = {
            "b": {"name": "Billing"},
            "r": {"name": "Billing refunds", "parent": "b"},
        }
        self.assertEqual(rule_labels("Fix billing refunds.", nested)[1], ["r"])
        invoice = self.record("Invoices close on the last day of the month.", "b")
        refund = self.record("Refunds round down to seventeen cents.", "r")
        self.s.start("both", "Fix the refund rounding on billing invoices.")
        result = self.s.recall("both", "refund rounding on billing invoices")
        self.assertEqual(result["action"], "cover")
        self.assertEqual({r["id"] for r in result["records"]}, {invoice, refund})

    def test_existing_store_and_replayed_events(self):
        mid = self.record("Legacy refund record.", "r")
        first = self.s.recall("new", "refund", "old-turn")
        del first["records"][0]["example"]
        self.s.db.execute("UPDATE events SET result=?", (json.dumps(first),))
        self.s.db.executescript("DROP TABLE examples; DROP TABLE host_turns;")
        reopened = Store(self.root)
        self.assertIsNone(reopened.inspect(mid)["example"])
        self.assertEqual(reopened.recall("new", "refund", "old-turn"), first)
        self.assertIn("Legacy refund record", context(first))
        # An older store holds actions that no lookup selects now. Their replay stays.
        for retired in ("recall1", "recall2", "procedure", "consolidate", "forget"):
            saved = {**first, "action": retired}
            with reopened.db:
                reopened.db.execute(
                    "UPDATE events SET action=?,result=?", (retired, json.dumps(saved))
                )
            self.assertEqual(reopened.recall("new", "refund", "old-turn"), saved)

    def test_concurrent_submission_and_hook(self):
        def insert(i):
            return Store(self.root).submit("old", "One observation", "Proof")["id"]

        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(len(set(pool.map(insert, range(8)))), 1)
        payload = {
            "session_id": "s",
            "turn_id": "t",
            "prompt": "fix a refund",
            "cwd": str(self.root),
        }
        self.assertEqual(hook(payload), hook(payload))
        self.assertEqual(self.s.one("SELECT count(*) n FROM events")["n"], 1)
        c = classify("fix refund", self.s.nodes)
        self.assertEqual((c["classifier"], c["scopes"]), ("rules", ["r"]))

    def test_catalog_rename_and_hook_install(self):
        mid = self.record("local custom rule", "r")
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"][1]["name"] = "Rebates"
        path.write_text(json.dumps(data))
        self.assertEqual(
            Store(self.root).recall("new", "refund")["records"][0]["id"], mid
        )
        folder = self.root / ".codex"
        folder.mkdir()
        existing = {"type": "command", "command": "echo existing"}
        h = folder / "hooks.json"
        h.write_text(
            json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [existing]}]}})
        )
        for _ in range(2):
            install_repository(self.root)
        self.assertEqual(len(json.loads(h.read_text())["hooks"]["UserPromptSubmit"]), 2)
        install_repository(self.root, remove=True)
        self.assertEqual(
            json.loads(h.read_text())["hooks"]["UserPromptSubmit"],
            [{"hooks": [existing]}],
        )


class ReportTests(ProjectFixture):
    def cli(self, *args: str, stdin: str | None = None) -> str:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "--project",
                str(self.root),
                *args,
            ],
            input=stdin,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def prompt(self, session: str, turn: str, prompt: str) -> None:
        payload = {
            "session_id": session,
            "turn_id": turn,
            "cwd": str(self.root),
            "prompt": prompt,
        }
        self.cli("hook", stdin=json.dumps(payload))

    def test_report_of_an_empty_store(self):
        report = json.loads(self.cli("report"))
        self.assertEqual(report["tasks"]["from_hook"], 0)
        self.assertEqual(report["retrieval"]["hook_lookups"], 0)
        self.assertIsNone(report["records"]["acceptance_rate"])
        self.assertNotIn("outcomes", report)
        self.assertNotIn("verdict_proposals", report)
        self.assertEqual(
            report["aliases"], {"pending": 0, "accepted": 0, "rejected": 0}
        )

    def test_report_counts_hook_use_and_reviews(self):
        delivered = self.record("Refunds need a reason code.", "r")
        self.record("Warehouse codes have four digits.", "s")
        rejected = self.s.submit("old", "A guess about refunds.", "Unchecked.", ["r"])[
            "id"
        ]
        self.s.edit(rejected, "forget")
        retired = self.record("An old refund limit.", "r")
        self.s.edit(retired, "forget")
        self.s.submit("old", "A pending refund note.", "Seen in a log.", ["r"])

        self.prompt("sess", "t1", "Fix a refund")
        self.prompt("sess", "t2", "Fix the refund again")
        self.prompt("other", "t1", "Tidy the readme")
        self.s.recall("sess", "refund reason")
        self.s.recall("sess", "refund code")
        self.s.recall("other", "readme")
        self.s.propose_aliases("other", "s", ["parcel"])

        report = json.loads(self.cli("report"))
        self.assertEqual(
            report["tasks"] | {"by_domain": None},
            {
                "total": 4,
                "from_hook": 2,
                "prompts": 3,
                "no_domain": 1,
                "no_domain_with_issue_key": 0,
                "domains_from_recall": 0,
                "by_scope_source": {"explicit_tag": 1, "rules": 3},
                "issue_requests_sent": 0,
                "issue_requests_followed": 0,
                "worked_with_issue_key": 0,
                "worked_with_issue_key_no_domain": 0,
                "provisional_confirmed": {"recall": 0, "recall_tag": 0},
                "provisional_replaced": {"recall": 0, "recall_tag": 0},
                "prompt_label_disagreed": 0,
                "by_domain": None,
            },
        )
        self.assertEqual(report["tasks"]["by_domain"]["r"], 3)
        self.assertEqual(
            report["retrieval"],
            {
                "hook_lookups": 3,
                "hook_lookups_with_records": 2,
                "hook_lookups_counted": 3,
                # "Tidy the readme" names no domain, so each active record is in scope.
                "hook_lookups_with_in_scope_records": 3,
                "hook_misses": 1,
                "agent_searches": 3,
                "tasks_with_repeat_searches": 1,
                "active_records_never_delivered": 1,
            },
        )
        self.assertIn(
            delivered,
            json.loads(
                self.s.one("SELECT records FROM events ORDER BY seq")["records"]
            ),
        )
        self.assertEqual(
            report["records"],
            {
                "by_status": {
                    "candidate": 1,
                    "active": 2,
                    "superseded": 0,
                    "forgotten": 2,
                },
                "accepted": 3,
                "rejected": 1,
                "acceptance_rate": 0.75,
                "without_domain": 0,
                "active_with_check": 0,
            },
        )
        self.assertEqual(report["reminders"], {"sent": 0, "with_submission": 0})
        self.assertEqual(
            report["aliases"], {"pending": 1, "accepted": 0, "rejected": 0}
        )

    def drop_fixture_tasks(self) -> None:
        self.s.db.execute("DELETE FROM task_worktrees")
        self.s.db.execute("DELETE FROM task_heads")
        self.s.db.execute("DELETE FROM tasks")
        self.s.db.commit()

    def test_report_of_an_empty_store_has_no_labeling_counts(self):
        self.drop_fixture_tasks()
        report = json.loads(self.cli("report"))
        self.assertEqual(
            {k: report["tasks"][k] for k in LABELING_COUNTS},
            dict.fromkeys(LABELING_COUNTS, 0) | {"by_scope_source": {}},
        )
        self.assertEqual(report["records"]["without_domain"], 0)

    def test_report_of_an_earlier_store_has_no_labeling_counts(self):
        # A label of an earlier store has no scope source, and the task has no stop.
        old = {"kind": "other", "scopes": ["unknown"]}
        self.drop_fixture_tasks()
        self.s.db.execute(
            "INSERT INTO tasks VALUES('early',?,?)", (json.dumps(old), "domain")
        )
        self.s.db.commit()
        report = json.loads(self.cli("report"))
        self.assertEqual(
            {k: report["tasks"][k] for k in LABELING_COUNTS},
            dict.fromkeys(LABELING_COUNTS, 0) | {"by_scope_source": {"none": 1}},
        )

    def test_report_counts_labeling_for_each_scope_source(self):
        self.drop_fixture_tasks()
        self.prompt("rules", "t1", "Fix a refund")
        self.prompt("module", "t1", "Edit shipping.py")
        self.prompt("tagged", "t1", "Tidy APS-1 @domain(s)")
        self.prompt("recall", "t1", "Read APS-504.")
        self.s.recall("recall", "Fix a refund reason")
        self.prompt("followed", "t1", "Read APS-505.")
        self.s.recall("followed", "Tidy the notes")
        self.prompt("ignored", "t1", "Read APS-506.")
        self.prompt("dismissed", "t1", "Read APS-507.")
        for task in ("tagged", "recall", "followed", "ignored", "dismissed"):
            self.s.record_stop(task, True)
        self.s.dismiss_task("dismissed", True)
        self.s.submit("ignored", "APS tickets need a reviewer.", "Seen.")
        self.s.submit("ignored", "APS codes are numbers.", "Seen.", ["s"])

        report = json.loads(self.cli("report"))
        self.assertEqual(
            {k: report["tasks"][k] for k in LABELING_COUNTS},
            {
                "by_scope_source": {
                    "explicit_tag": 1,
                    "module_name": 1,
                    "recall": 1,
                    "rules": 4,
                },
                # A first prompt with an explicit tag named its domain.
                "issue_requests_sent": 4,
                "issue_requests_followed": 2,
                "worked_with_issue_key": 4,
                "worked_with_issue_key_no_domain": 2,
            },
        )
        self.assertEqual(report["records"]["without_domain"], 1)

    def test_report_separates_misses_from_lookups_without_records(self):
        self.prompt("empty", "t1", "Fix a refund")
        self.record("Refunds need a reason code.", "r")
        # A lookup without a domain can find each active record, but its words find none.
        self.prompt("miss", "t1", "Read APS-504.")
        self.prompt("hit", "t1", "Fix a refund reason")
        # A lookup of an older store has no in-scope count.
        self.s.db.execute("DELETE FROM lookup_coverage WHERE task='hit'")
        self.s.db.commit()

        retrieval = json.loads(self.cli("report"))["retrieval"]
        self.assertEqual(
            {k: retrieval[k] for k in retrieval if k.startswith("hook_")},
            {
                "hook_lookups": 3,
                "hook_lookups_with_records": 1,
                "hook_lookups_counted": 2,
                "hook_lookups_with_in_scope_records": 1,
                "hook_misses": 1,
            },
        )

    def test_report_counts_issue_keys_relabels_reminders_and_deliveries(self):
        refund = self.record("Refunds need a reason code.", "r")
        self.prompt("ticket", "t1", "Read APS-504.")
        self.prompt("relabeled", "t1", "Read APS-505.")
        self.prompt("encoding", "t1", "Convert the notes to UTF-8.")
        self.s.recall("relabeled", "Fix a refund reason")
        self.s.db.execute("INSERT INTO submit_reminders(task) VALUES('ticket')")
        self.s.db.execute("INSERT INTO submit_reminders(task) VALUES('relabeled')")
        self.s.db.commit()
        self.s.submit("relabeled", "Refund codes are numbers.", "Seen.", ["r"])

        report = json.loads(self.cli("report"))
        self.assertEqual(
            (
                report["tasks"]["no_domain_with_issue_key"],
                report["tasks"]["domains_from_recall"],
            ),
            (1, 1),
        )
        self.assertEqual(report["reminders"], {"sent": 2, "with_submission": 1})
        deliveries = {r["id"]: r["deliveries"] for r in self.s.records()}
        self.assertEqual(deliveries[refund], 1)
        recalled = {r["id"]: r["last_recalled"] for r in self.s.records()}
        self.assertTrue(recalled.pop(refund))
        self.assertEqual(set(recalled.values()), {None})

    def test_report_counts_a_shared_turn_once(self):
        with patch.dict(os.environ, {"MEMORY_TASK": "bench"}):
            for session in ("s1", "s2"):
                self.prompt(session, "t1", "Fix a refund")
        report = json.loads(self.cli("report"))
        self.assertEqual(report["tasks"]["prompts"], 2)
        self.assertEqual(report["retrieval"]["hook_lookups"], 1)
        self.assertEqual(report["retrieval"]["agent_searches"], 0)
