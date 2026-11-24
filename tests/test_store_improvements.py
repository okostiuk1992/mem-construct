import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from project_memory.catalog import classify
from project_memory.policy import choose_adaptive_action
from test_store import ProjectFixture


def worker_reply(reply):
    """Patch the Unix socket so that classify receives one worker reply."""
    sock = MagicMock()
    client = sock.return_value.__enter__.return_value
    client.makefile.return_value.__enter__.return_value = io.BytesIO(
        json.dumps(reply).encode()
    )
    return patch("project_memory.catalog.socket.socket", sock)


# These tests check the Laya worker path, so they select it.
@patch.dict(os.environ, {"MEMORY_CLASSIFIER": "laya"})
class ClassifierProvenanceTests(ProjectFixture):
    def test_rules_override_skips_the_worker(self):
        with patch.dict(os.environ, {"MEMORY_CLASSIFIER": "rules"}):
            labels = classify("Fix the refund total", self.s.nodes, "domain")
        self.assertEqual(labels["classifier"], "rules")
        self.assertEqual(labels["classifier_override"], "rules")
        self.assertNotIn("fallback", labels)
        self.assertEqual((labels["scopes"], labels["scope_source"]), (["r"], "rules"))
        tagged = classify("Fix it @domain(s)", self.s.nodes, "fixed")
        self.assertEqual(
            (tagged["scopes"], tagged["scope_source"]), (["s"], "explicit_tag")
        )

    def test_scope_source_names_the_model_or_the_alias(self):
        reply = {
            "kind": "fix",
            "scopes": ["s"],
            "classifier": "laya",
            "confidence": 0.4,
        }
        with worker_reply(reply):
            labels = classify("Labels print in the wrong order", self.s.nodes, "domain")
        self.assertEqual((labels["scopes"], labels["scope_source"]), (["s"], "model"))
        self.assertEqual(labels["kind_source"], "model")
        reply = {"kind": "fix", "scopes": ["unknown"], "classifier": "laya"}
        with worker_reply(reply):
            labels = classify("Fix the refund", self.s.nodes, "domain")
        self.assertEqual(
            (labels["scopes"], labels["scope_source"]), (["r"], "catalog_alias")
        )

    def test_low_confidence_kind_uses_keywords_only_when_enabled(self):
        reply = {
            "kind": "other",
            "scopes": ["unknown"],
            "classifier": "laya",
            "confidence": 0.03,
        }
        with worker_reply(reply):
            labels = classify("Add a refund preview", self.s.nodes, "laya")
        self.assertEqual((labels["kind"], labels["kind_source"]), ("other", "model"))
        with patch.dict(os.environ, {"MEMORY_LAYA_MIN_KIND_CONFIDENCE": "0.2"}):
            with worker_reply(reply):
                labels = classify("Add a refund preview", self.s.nodes, "laya")
            self.assertEqual(
                (labels["kind"], labels["model_kind"], labels["kind_source"]),
                ("feature", "other", "rules_low_confidence"),
            )
            confident = {**reply, "confidence": 0.5}
            with worker_reply(confident):
                labels = classify("Add a refund preview", self.s.nodes, "laya")
            self.assertEqual(labels["kind"], "other")
        with patch.dict(os.environ, {"MEMORY_LAYA_MIN_KIND_CONFIDENCE": "2"}):
            with self.assertRaises(ValueError):
                classify("Add a refund preview", self.s.nodes, "laya")

    def test_invalid_worker_confidence_uses_keyword_fallback(self):
        for confidence in ("0.1", True, float("nan"), -0.1, 1.1):
            reply = {
                "kind": "other",
                "scopes": ["unknown"],
                "classifier": "laya",
                "confidence": confidence,
            }
            with (
                self.subTest(confidence=confidence),
                patch.dict(os.environ, {"MEMORY_LAYA_MIN_KIND_CONFIDENCE": "0.2"}),
                worker_reply(reply),
            ):
                labels = classify("Add a refund preview", self.s.nodes, "laya")
                self.assertEqual(labels["classifier"], "rules")
                self.assertEqual(labels["fallback"], "ValueError")


class StoreImprovementTests(ProjectFixture):
    def cli(self, *args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "project_memory.cli",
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
            "project_memory.cli",
            "hook",
            "--mode",
            "fixed",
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
        self.s.start("p1", "Fix the settlement helper", "fixed")
        self.assertNotIn(
            mid, [r["id"] for r in self.s.recall("p1", "settlement helper")["records"]]
        )
        self.s.edit(mid, "verify", "Reviewed both traces.")
        self.s.start("p2", "Fix the settlement helper", "fixed")
        self.assertIn(
            mid, [r["id"] for r in self.s.recall("p2", "settlement helper")["records"]]
        )
        with self.assertRaises(ValueError):
            self.s.submit("old", "x", "y", ["r"], "anecdote")

    def test_utility_ignores_searches_after_the_verdict(self):
        used = self.record("Refund deadline is 30 days.", "r")
        late = self.record("Shipping cutoff is noon.", "s")
        for task, passed in (("t1", True), ("t2", False)):
            self.s.start(task, "Fix a refund", "fixed")
            self.s.recall(task, "refund deadline")
            self.s.outcome(task, passed, "Independent check.")
        self.s.recall("t1", "shipping cutoff")
        self.s.start("t3", "Fix a refund", "fixed")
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
    def test_alternative_policies_reuse_the_same_outcome_evidence(self):
        known = {
            "recall1": {"n": 2, "rate": 1.0, "cost": 80},
            "recall2": {"n": 2, "rate": 1.0, "cost": 40},
        }
        available = ["recall1", "recall2", "recall3"]
        self.assertEqual(choose_adaptive_action("greedy", known, available), "recall2")
        self.assertEqual(choose_adaptive_action("ucb", known, available), "recall3")


if __name__ == "__main__":
    unittest.main()
