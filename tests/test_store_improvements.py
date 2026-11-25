import json
import subprocess
import sys
import unittest

from mem_construct.classification.domain.catalog import classify
from mem_construct.memory.domain.policy import ucb_action
from test_store import ProjectFixture


class ClassifierProvenanceTests(ProjectFixture):
    def test_labels_record_the_frozen_classifier(self):
        labels = classify("Fix the refund total", self.s.nodes)
        self.assertEqual(labels["classifier"], "rules")
        self.assertEqual(labels["classifier_override"], "rules-modules")
        self.assertNotIn("fallback", labels)
        self.assertEqual((labels["scopes"], labels["scope_source"]), (["r"], "rules"))
        tagged = classify("Fix it @domain(s)", self.s.nodes)
        self.assertEqual(
            (tagged["scopes"], tagged["scope_source"]), (["s"], "explicit_tag")
        )


class StoreImprovementTests(ProjectFixture):
    def cli(self, *args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "--project",
                str(self.root),
                *args,
            ],
            capture_output=True,
            text=True,
        )

    def test_invalid_hook_request_does_not_write_state(self):
        payload = {
            "cwd": str(self.root),
            "session_id": "invalid-hook",
            "prompt": "Fix a refund",
        }
        command = [
            sys.executable,
            "-m",
            "mem_construct.cli",
            "hook",
        ]
        result = subprocess.run(
            command,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout, "")
        self.assertIn("needs a turn ID", result.stderr)
        saved = self.s.db.execute(
            "SELECT count(*) FROM tasks WHERE id=?", ("invalid-hook",)
        ).fetchone()
        self.assertEqual(saved[0], 0)

    def test_pitfall_needs_verification_before_recall(self):
        claim = "The settlement helper stays unchanged in a fresh checkout."
        mid = self.s.submit("old", claim, "Two failed traces.", ["r"], "pitfall")["id"]
        self.s.start("p1", "Fix the settlement helper")
        self.assertNotIn(
            mid, [r["id"] for r in self.s.recall("p1", "settlement helper")["records"]]
        )
        self.s.edit(mid, "verify", "Reviewed both traces.")
        self.s.start("p2", "Fix the settlement helper")
        self.assertIn(
            mid, [r["id"] for r in self.s.recall("p2", "settlement helper")["records"]]
        )
        with self.assertRaises(ValueError):
            self.s.submit("old", "x", "y", ["r"], "anecdote")

    def test_utility_ignores_searches_after_the_verdict(self):
        used = self.record("Refund deadline is 30 days.", "r")
        late = self.record("Shipping cutoff is noon.", "s")
        for task, passed in (("t1", True), ("t2", False)):
            self.s.start(task, "Fix a refund")
            self.s.recall(task, "refund deadline")
            self.s.outcome(task, passed, "Independent check.")
        self.s.recall("t1", "shipping cutoff")
        self.s.start("t3", "Fix a refund")
        self.s.recall("t3", "refund deadline")
        stats = {r["id"]: r for r in self.s.utility()}
        self.assertEqual(
            {
                k: stats[used][k]
                for k in ("tasks", "passed", "failed", "unjudged", "pass_rate")
            },
            {"tasks": 3, "passed": 1, "failed": 1, "unjudged": 1, "pass_rate": 0.5},
        )
        self.assertEqual((stats[late]["tasks"], stats[late]["pass_rate"]), (0, None))
        out = self.cli("stats")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(json.loads(out.stdout)), 2)

    def test_recheck_reports_drift_without_changing_status(self):
        flag = self.root / "flag.txt"
        flag.write_text("ok")
        mid = self.s.submit("old", "The flag reads ok.", "Fixture.", ["s"])["id"]
        probe = (
            "import pathlib,sys; sys.exit(pathlib.Path('flag.txt').read_text() != 'ok')"
        )
        checked = self.cli("check", str(mid), "--", sys.executable, "-c", probe)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        passed = self.cli("recheck")
        self.assertEqual(passed.returncode, 0, passed.stderr)
        (row,) = json.loads(passed.stdout)
        self.assertEqual(
            (row["id"], row["passed"], row["verified_revision"]), (mid, True, "unborn")
        )
        flag.write_text("changed")
        failed = self.cli("recheck", str(mid))
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(json.loads(failed.stdout)[0]["passed"])
        self.assertEqual(self.s.inspect(mid)["status"], "active")
        self.s.edit(mid, "forget")
        self.assertEqual(json.loads(self.cli("recheck").stdout), [])
        self.assertNotEqual(self.cli("recheck", str(mid)).returncode, 0)


class PolicyDecisionTests(unittest.TestCase):
    def test_ucb_tries_an_action_without_evidence(self):
        known = {
            "recall1": {"n": 2, "rate": 1.0, "cost": 80},
            "recall2": {"n": 2, "rate": 1.0, "cost": 40},
        }
        available = ["recall1", "recall2", "recall3"]
        self.assertEqual(ucb_action(known, available), "recall3")


if __name__ == "__main__":
    unittest.main()
