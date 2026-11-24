import concurrent.futures
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from project_memory.catalog import (
    catalog_overlaps,
    checked_catalog,
    classify,
    rule_labels,
)
from project_memory.cli import context, hook
from project_memory.install import install_repository
from project_memory.codex import (
    host_uncached_tokens,
    trace_uncached_tokens,
    uncached_tokens,
)
from project_memory.store import Store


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
        self.s.start("old", "refund", mode="fixed")
        self.s.start("new", "refund", mode="domain", scopes=["r"])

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
        self.s.outcome("new", False, "test")
        self.s.outcome("new", True, "corrected")
        q = self.s.one("SELECT q FROM policy")["q"]
        self.assertAlmostEqual(q, 0.5 + 0.15 * (1 + 0.3 * (1 - 1 / 30) - 0.5))
        self.s.outcome("new", True, "duplicate")
        self.assertAlmostEqual(q, self.s.one("SELECT q FROM policy")["q"])

    @patch.dict(os.environ, {"MEMORY_CLASSIFIER": "laya"})
    def test_task_type_only_skips_domain_questions(self):
        sock = MagicMock()
        reply = {"kind": "feature", "scopes": ["unknown"], "classifier": "laya"}

        def classify_with_worker(prompt, mode):
            client = sock.return_value.__enter__.return_value
            client.makefile.return_value.__enter__.return_value = io.BytesIO(
                json.dumps(reply).encode()
            )
            with patch("project_memory.catalog.socket.socket", sock):
                labels = classify(prompt, self.s.nodes, mode)
            return labels, json.loads(client.sendall.call_args.args[0])[1]

        labels, nodes = classify_with_worker("Add a refund in billing.py", "laya")
        self.assertEqual(nodes, {})
        self.assertEqual(labels["scopes"], ["r"])
        labels, nodes = classify_with_worker("Add logging in billing.py", "domain")
        self.assertEqual(nodes, self.s.nodes)
        self.assertEqual(labels["requested_scopes"], ["unknown"])
        labels, nodes = classify_with_worker("Fix an issue @domain(s)", "domain")
        self.assertEqual((labels["scopes"], nodes), (["s"], {}))

    def test_initial_coverage_and_budget(self):
        self.record("Refund shipping rule about packaging.", "r")
        ship = self.record("Shipping policy for packing.", "s")
        refund = self.record("Refund policy for prepaid orders.", "r")
        for mode in ("laya", "domain"):
            task = "both-" + mode
            self.s.start(task, "Refund and shipping policies.", mode, ["r", "s"])
            result = self.s.recall(
                task,
                "Refund policy for prepaid orders and shipping policy for packing.",
            )
            self.assertEqual(result["action"], "cover")
            self.assertEqual({x["id"] for x in result["records"]}, {ship, refund})
            self.s.start("one-" + mode, "Refund", mode, ["r"])
            self.assertEqual(
                len(self.s.recall("one-" + mode, "Refund policy")["records"]), 1
            )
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
        for mode in ("laya", "domain"):
            self.s.start(mode, "Prepare a joint estimate @domain(b) @domain(s)", mode)
            result = self.s.recall(mode, "Prepare a joint estimate.")
            self.assertEqual({r["id"] for r in result["records"]}, {ledger, carrier})

    @patch.dict(
        os.environ,
        {"MEMORY_ADAPTIVE_POLICY": "greedy", "MEMORY_ADAPTIVE_INITIAL": "fixed"},
    )
    def test_verified_success_precedes_cost(self):
        self.record("Refund handling.", "r")
        self.record("Refund deadline.", "r")

        def open_task(name):
            self.s.start(name, "Fix refund", "laya", ["r"])
            self.s.recall(name, "refund", "initial")

        for name, action, cost in [
            ("expensive", "recall1", 100),
            ("cheap", "recall2", 10),
        ]:
            open_task(name)
            with patch.object(self.s, "_adaptive_action", return_value=action):
                self.s.recall(name, "refund", "second")
            self.s.outcome(name, True, "Independent result", cost)
        open_task("probe")
        self.assertEqual(
            self.s.recall("probe", "refund", "second")["action"], "recall2"
        )
        self.s.outcome("cheap", False, "Corrected verdict")
        open_task("probe2")
        self.assertEqual(
            self.s.recall("probe2", "refund", "second")["action"], "recall1"
        )
        self.assertEqual(
            self.s.one("SELECT uncached FROM costs WHERE task='cheap'")["uncached"], 10
        )
        with self.assertRaises(ValueError):
            self.s.outcome("cheap", True, "Bad meter", -1)
        self.assertFalse(
            self.s.one("SELECT success FROM outcomes WHERE task='cheap'")["success"]
        )

    def test_cli_check_example_and_meter(self):
        mid = self.s.submit("old", "Refund amount.", "Contract", ["r"], "rule")["id"]
        prefix = [
            sys.executable,
            "-m",
            "project_memory.cli",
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
                "--example",
                "18 yields 17",
                str(mid),
                "--",
                sys.executable,
                "-c",
                "assert 18//17*17 == 17",
            ],
            capture_output=True,
            check=True,
        )
        path = self.base / "usage.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 200, "cached_input_tokens": cached},
                    }
                )
                for cached in [180, 140]
            )
        )
        subprocess.run(
            prefix
            + [
                "outcome",
                "old",
                "pass",
                "Independent check passed.",
                "--usage-jsonl",
                str(path),
            ],
            capture_output=True,
            check=True,
        )
        self.assertEqual(
            self.s.one("SELECT uncached FROM costs WHERE task='old'")["uncached"], 80
        )
        self.assertIsNone(uncached_tokens({"input_tokens": 200}))
        path.write_text('{"type":"turn.completed","usage":{}}\n')
        with self.assertRaises(ValueError):
            trace_uncached_tokens(path)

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
        with patch.dict(os.environ, {"MEMORY_CLASSIFIER": "rules"}):
            labels = classify(
                "Add an endpoint for the quota of a user.", nodes, "domain"
            )
        self.assertEqual(labels["scopes"], ["quotas"])
        # An explicit tag still wins.
        self.assertEqual(
            classify("Fix @domain(users) quota names.", nodes, "domain")["scopes"],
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
        with patch.dict(os.environ, {"MEMORY_CLASSIFIER": "rules-modules"}):
            labels = classify("Fix process_debts.py for the cluster.", nodes, "domain")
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
        self.s.start("both", "Fix the refund rounding on billing invoices.", "domain")
        result = self.s.recall("both", "refund rounding on billing invoices")
        self.assertEqual(result["action"], "cover")
        self.assertEqual({r["id"] for r in result["records"]}, {invoice, refund})

    def test_a_verified_task_teaches_its_wording_to_the_record_it_found(self):
        scale = self.record("Shipping weighs parcels on the dock scale.", "s")
        wording = "Correct how heavy boxes get measured before dispatch."

        def first_lookup(task):
            self.s.start(task, wording, "domain")
            return [r["id"] for r in self.s.recall(task, wording, "initial")["records"]]

        on = patch.dict(os.environ, {"MEMORY_LEARNED_WORDING": "on"})
        with on:
            self.assertEqual(first_lookup("teach"), [])
            found = self.s.recall("teach", "dock scale for parcels", "follow-up")
            self.assertEqual([r["id"] for r in found["records"]], [scale])
            self.s.outcome("teach", True, "The packing test passed.")
            # A search after the verdict teaches nothing.
            self.s.recall("teach", "unrelated archive cleanup", "late")
            self.assertEqual(first_lookup("learned")[:1], [scale])
        self.assertEqual(first_lookup("rule-off"), [])
        self.s.outcome("teach", False, "The packing test failed on review.")
        with on:
            self.assertEqual(first_lookup("corrected"), [])
        with patch.dict(os.environ, {"MEMORY_LEARNED_WORDING": "always"}):
            with self.assertRaisesRegex(ValueError, "MEMORY_LEARNED_WORDING"):
                first_lookup("bad")

    def test_the_three_record_first_lookup_needs_no_policy(self):
        for text in ("Refund rounding.", "Refund deadline.", "Refund approval."):
            self.record(text, "r")
        for initial, action, count in (
            ("three", "recall3", 3),
            ("fixed", "recall1", 1),
        ):
            with patch.dict(os.environ, {"MEMORY_ADAPTIVE_INITIAL": initial}):
                task = "first-" + initial
                self.s.start(task, "Fix the refund handling.", "domain")
                result = self.s.recall(task, "Fix the refund handling.", "initial")
            self.assertEqual(
                (result["action"], len(result["records"])), (action, count)
            )
        with patch.dict(os.environ, {"MEMORY_ADAPTIVE_INITIAL": "three"}):
            self.s.start("nothing", "Rename a variable.", "domain")
            result = self.s.recall("nothing", "Rename a variable.", "initial")
        self.assertEqual((result["action"], result["records"]), ("skip", []))
        with patch.dict(os.environ, {"MEMORY_ADAPTIVE_INITIAL": "deep"}):
            self.s.start("bad", "Fix the refund handling.", "domain")
            with self.assertRaisesRegex(ValueError, "fixed, learned, or three"):
                self.s.recall("bad", "Fix the refund handling.", "initial")

    def test_existing_store_and_replayed_events(self):
        mid = self.record("Legacy refund record.", "r")
        first = self.s.recall("new", "refund", "old-turn")
        del first["records"][0]["example"]
        self.s.db.execute("UPDATE events SET result=?", (json.dumps(first),))
        self.s.db.executescript(
            "DROP TABLE examples; DROP TABLE costs; DROP TABLE host_turns;"
        )
        reopened = Store(self.root)
        self.assertIsNone(reopened.inspect(mid)["example"])
        self.assertEqual(reopened.recall("new", "refund", "old-turn"), first)
        self.assertIn("Legacy refund record", context(first))

    def test_host_cost_only_uses_completed_turns_in_this_task(self):
        home = self.base / "codex"
        log = home / "sessions" / "rollout.jsonl"
        log.parent.mkdir(parents=True)
        header = {"type": "session_meta", "payload": {"id": "sid"}}

        def event(kind, **kwargs):
            return {"type": "event_msg", "payload": {"type": kind, **kwargs}}

        def cost(total, cached):
            return event(
                "token_count",
                info={
                    "total_token_usage": {
                        "input_tokens": total,
                        "cached_input_tokens": cached,
                    }
                },
            )

        rows = [
            header,
            event("task_started", turn_id="other"),
            cost(100, 30),
            event("task_complete", turn_id="other"),
            event("task_started", turn_id="mine"),
            cost(260, 130),
            cost(260, 130),
            event("task_complete", turn_id="mine"),
            event("task_started", turn_id="cached"),
            cost(300, 170),
        ]
        with patch.dict(os.environ, {"CODEX_HOME": str(home), "MEMORY_TASK": "meter"}):
            for turn in ("mine", "cached"):
                hook(
                    {
                        "session_id": "sid",
                        "turn_id": turn,
                        "cwd": str(self.root),
                        "prompt": "Fix refund",
                        "transcript_path": str(log),
                    }
                )
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))
            rows.append(event("task_complete", turn_id="cached"))
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertEqual(host_uncached_tokens(self.s, "meter"), 60)
            rows[-1] = event("turn_aborted", turn_id="cached")
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))
            rows[-1] = event("task_complete", turn_id="cached")
            rows[0] = {"type": "session_meta", "payload": {"id": "unrelated"}}
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))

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
        c = classify("fix refund", self.s.nodes, "domain")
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
                "project_memory.cli",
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
        self.assertEqual(report["outcomes"], {"judged": 0, "passed": 0, "failed": 0})
        self.assertEqual(
            report["aliases"], {"pending": 0, "accepted": 0, "rejected": 0}
        )

    def test_report_counts_hook_use_reviews_and_outcomes(self):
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
        self.s.outcome("sess", True, "The refund tests pass.")
        self.s.propose_aliases("other", "s", ["parcel"])

        report = json.loads(self.cli("report"))
        self.assertEqual(
            report["tasks"] | {"by_domain": None},
            {
                "total": 4,
                "from_hook": 2,
                "prompts": 3,
                "no_domain": 1,
                "by_domain": None,
            },
        )
        self.assertEqual(report["tasks"]["by_domain"]["r"], 3)
        self.assertEqual(
            report["retrieval"],
            {
                "hook_lookups": 3,
                "hook_lookups_with_records": 2,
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
                "active_with_check": 0,
            },
        )
        self.assertEqual(report["outcomes"], {"judged": 1, "passed": 1, "failed": 0})
        self.assertEqual(
            report["aliases"], {"pending": 1, "accepted": 0, "rejected": 0}
        )

    def test_report_counts_a_shared_turn_once(self):
        with patch.dict(os.environ, {"MEMORY_TASK": "bench"}):
            for session in ("s1", "s2"):
                self.prompt(session, "t1", "Fix a refund")
        report = json.loads(self.cli("report"))
        self.assertEqual(report["tasks"]["prompts"], 2)
        self.assertEqual(report["retrieval"]["hook_lookups"], 1)
        self.assertEqual(report["retrieval"]["agent_searches"], 0)
