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
from mem_construct.agents.interface.codex import (
    host_uncached_tokens,
    trace_uncached_tokens,
    uncached_tokens,
)
from mem_construct.memory.application.store import Store


LABELING_COUNTS = (
    "by_scope_source",
    "issue_requests_sent",
    "issue_requests_followed",
    "worked_with_issue_key",
    "worked_with_issue_key_no_domain",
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
        self.s.outcome("new", False, "test")
        self.s.outcome("new", True, "corrected")
        self.assertTrue(self.s.one("SELECT success FROM outcomes")["success"])

    def test_verdict_corrections_update_existing_and_undated_activity(self) -> None:
        self.s.outcome("old", False, "Initial verdict")
        self.s.db.executescript("""
            DROP TRIGGER verdict_corrected;
            CREATE TRIGGER verdict_updated AFTER UPDATE ON outcomes BEGIN
                INSERT OR REPLACE INTO verdict_dates(outcome) VALUES(new.seq);
            END;
            DELETE FROM verdict_dates;
        """)
        self.s.close()
        self.s = Store(self.root)
        self.addCleanup(self.s.close)
        self.assertIsNone(self.s.project_activity()[0]["created"])
        self.s.outcome("old", True, "First correction")
        self.assertIsNotNone(self.s.project_activity()[0]["created"])
        with self.s.db:
            self.s.db.execute("UPDATE verdict_dates SET created='2000-01-01'")
        self.s.outcome("old", False, "Second correction")
        (event,) = self.s.project_activity()
        self.assertEqual(event["action"], "failed")
        self.assertGreater(event["created"], "2000-01-01")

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

    def test_outcomes_keep_costs_and_corrected_verdicts(self):
        self.record("Refund handling.", "r")
        self.s.start("cheap", "Fix refund", scopes=["r"])
        self.s.recall("cheap", "refund", "initial")
        self.s.outcome("cheap", True, "Independent result", 10)
        self.s.outcome("cheap", False, "Corrected verdict")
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
        self.s.db.executescript(
            "DROP TABLE examples; DROP TABLE costs; DROP TABLE host_turns;"
        )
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

    def test_host_cost_reads_completed_claude_code_turns(self):
        config = self.base / "claude"
        log = config / "projects" / "repo" / "sid.jsonl"
        log.parent.mkdir(parents=True)

        def prompt(turn, **extra):
            return {"type": "user", "sessionId": "sid", "promptId": turn, **extra}

        def answer(message, stop, uncached, written=0, **extra):
            usage = {
                "input_tokens": uncached,
                "cache_creation_input_tokens": written,
                "cache_read_input_tokens": 900,
            }
            return {
                "type": "assistant",
                "sessionId": "sid",
                "message": {"id": message, "stop_reason": stop, "usage": usage},
                **extra,
            }

        rows = [
            prompt("other"),
            answer("m0", "end_turn", 500),
            prompt("mine"),
            # Claude Code writes one line for each content block of an answer.
            answer("m1", "tool_use", 10, 30),
            answer("m1", "tool_use", 10, 30),
            answer("side", "end_turn", 700, isSidechain=True),
            prompt("mine", sessionId="elsewhere"),
            answer("m2", "end_turn", 5, sessionId="elsewhere"),
            # A tool result repeats the prompt ID of its turn.
            prompt("mine"),
            answer("m3", "stop_sequence", 7),
        ]
        failed_request = answer("error", "stop_sequence", 0, isApiErrorMessage=True)
        log.write_text("\n".join(map(json.dumps, rows)))
        with patch.dict(
            os.environ,
            {
                "CLAUDE_CONFIG_DIR": str(config),
                "CLAUDE_PROJECT_DIR": str(self.root),
                "MEMORY_TASK": "meter",
            },
        ):
            hook(
                {
                    "session_id": "sid",
                    "prompt_id": "mine",
                    "cwd": str(self.root),
                    "prompt": "Fix refund",
                    "transcript_path": str(log),
                },
                host="claude",
            )
            self.assertEqual(host_uncached_tokens(self.s, "meter"), 47)

            def total(extra):
                log.write_text("\n".join(map(json.dumps, rows + extra)))
                return host_uncached_tokens(self.s, "meter")

            # A Stop hook can continue a turn. A failed continuation ends the turn.
            self.assertIsNone(total([failed_request]))
            self.assertEqual(total([failed_request, answer("m4", "end_turn", 3)]), 50)
            # A replayed answer counts only in the turn that first wrote it.
            self.assertEqual(total([prompt("mine"), answer("m0", "end_turn", 500)]), 47)
            # An answer without usage makes the total unknown, not too low.
            no_usage = answer("m5", "end_turn", 0)
            del no_usage["message"]["usage"]
            self.assertIsNone(total([no_usage]))

            # A turn that stopped before its final answer has no known cost.
            rows[-1] = answer("m3", "tool_use", 7)
            log.write_text("\n".join(map(json.dumps, rows + [failed_request])))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))
            rows[-1] = answer("m3", "end_turn", -1)
            log.write_text("\n".join(map(json.dumps, rows)))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))

            outside = self.base / "sid.jsonl"
            outside.write_text(log.read_text())
            self.s.db.execute("UPDATE host_turns SET transcript=?", (str(outside),))
            self.assertIsNone(host_uncached_tokens(self.s, "meter"))
            self.s.db.execute("UPDATE host_turns SET transcript=?", ("bad\x00path",))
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
        self.assertEqual(report["outcomes"], {"judged": 1, "passed": 1, "failed": 0})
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

    def test_cli_verdicts_record_the_claude_code_cost(self):
        config = self.base / "claude"
        log = config / "projects" / "repo" / "sid.jsonl"
        log.parent.mkdir(parents=True)
        usage = {"input_tokens": 40, "cache_creation_input_tokens": 2}
        rows = []
        for task in "abcd":
            message = {"id": task, "stop_reason": "end_turn", "usage": usage}
            rows.append({"type": "user", "sessionId": "sid", "promptId": task})
            rows.append({"type": "assistant", "sessionId": "sid", "message": message})
            self.s.start(task, "Fix the refund export.")
            self.s.record_host_turn(task, "sid", task, str(log))
        log.write_text("\n".join(map(json.dumps, rows)))

        def cost(task: str) -> int | None:
            row = self.s.db.execute(
                "SELECT uncached FROM costs WHERE task=?", (task,)
            ).fetchone()
            return row and row["uncached"]

        for task in "abc":
            self.s.propose_outcome(task, True, "Tests pass.")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(config)}):
            self.cli("verdicts", "confirm", "a")
            self.assertEqual(cost("a"), 42)
            # A rejected proposal records no cost. A changed verdict records it.
            self.cli("verdicts", "reject", "b")
            self.assertIsNone(cost("b"))
            self.cli("verdicts", "change", "c", "It fails.")
            self.assertEqual(cost("c"), 42)
            # Without a usage argument, outcome reads the host transcript.
            self.cli("outcome", "d", "pass", "Tests pass.")
            self.assertEqual(cost("d"), 42)
            # A corrected verdict replaces the cost. An unknown total keeps it.
            with self.s.db:
                self.s.db.execute("UPDATE costs SET uncached=1 WHERE task='d'")
            self.cli("outcome", "d", "fail", "A bug.")
            self.assertEqual(cost("d"), 42)
            with self.s.db:
                self.s.db.execute("UPDATE costs SET uncached=1 WHERE task='d'")
            log.unlink()
            self.cli("outcome", "d", "fail", "A bug.")
            self.assertEqual(cost("d"), 1)

    def test_a_confirmation_refuses_a_replaced_proposal(self) -> None:
        self.s.start("a", "Fix the refund export.")
        self.s.propose_outcome("a", True, "Tests passed.")

        def proposal() -> object:
            return next(t for t in self.s.task_list() if t["id"] == "a")[
                "proposed_verdict"
            ]

        original = proposal()
        self.s.propose_outcome("a", False, "The export failed.")
        with self.assertRaisesRegex(ValueError, "proposal changed"):
            self.s.decide_verdict(
                "a", "confirm", None, None, expected_proposal=original
            )
        self.assertEqual(self.s.report()["outcomes"]["failed"], 0)
        self.s.decide_verdict("a", "confirm", None, None, expected_proposal=proposal())
        self.assertEqual(self.s.report()["outcomes"]["failed"], 1)

    def test_proposed_verdicts_count_only_after_a_decision(self):
        for task in ("a", "b", "c"):
            self.s.start(task, "refund")
        self.s.propose_outcome("a", True, "Tests pass.", ["make", "test"])
        # The agent can replace its proposal until the user decides.
        self.s.propose_outcome("a", False, "One test fails.")
        self.s.propose_outcome("b", True, "Looks done.")
        self.s.propose_outcome("c", True, "Looks done.")
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.assertEqual(
            [(p["task"], p["success"], p["check"]) for p in self.s.verdict_proposals()],
            [("a", False, None), ("b", True, None), ("c", True, None)],
        )

        self.assertEqual(
            json.loads(self.cli("verdicts", "confirm", "a"))["success"], False
        )
        self.s.decide_verdict("b", "change", "The export still fails.")
        self.s.decide_verdict("c", "reject")
        outcomes = dict(
            self.s.db.execute("SELECT task,success FROM outcomes").fetchall()
        )
        self.assertEqual(outcomes, {"a": 0, "b": 0})
        self.assertEqual(
            self.s.one("SELECT evidence FROM outcomes WHERE task='a'")["evidence"],
            "One test fails.",
        )
        self.assertEqual(
            self.s.report()["verdict_proposals"],
            {
                "pending": 0,
                "confirmed": 1,
                "changed": 1,
                "rejected": 1,
                "agreement_rate": 0.333,
            },
        )
        self.assertEqual(json.loads(self.cli("verdicts", "list")), [])

        with self.assertRaisesRegex(ValueError, "already decided"):
            self.s.propose_outcome("a", True, "Fixed now.")
        with self.assertRaisesRegex(ValueError, "no pending proposed verdict"):
            self.s.decide_verdict("a", "confirm")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.s.propose_outcome("nope", True, "Done.")
        self.s.start("d", "refund")
        self.s.propose_outcome("d", True, "Done.")
        with self.assertRaisesRegex(ValueError, "evidence for the changed verdict"):
            self.s.decide_verdict("d", "change")
        with self.assertRaisesRegex(ValueError, "check command"):
            self.s.propose_outcome("d", True, "Done.", [])

    def test_report_counts_a_shared_turn_once(self):
        with patch.dict(os.environ, {"MEMORY_TASK": "bench"}):
            for session in ("s1", "s2"):
                self.prompt(session, "t1", "Fix a refund")
        report = json.loads(self.cli("report"))
        self.assertEqual(report["tasks"]["prompts"], 2)
        self.assertEqual(report["retrieval"]["hook_lookups"], 1)
        self.assertEqual(report["retrieval"]["agent_searches"], 0)
