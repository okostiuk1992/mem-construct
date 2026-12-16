"""Task tools keep progress separate from verified memory."""

import json
import os
import subprocess
import sys
from unittest.mock import patch

from test_repository_install import mcp_calls
from test_store import ProjectFixture

from mem_construct.agents.application.task_prompt import (
    JUDGE_PROMPT_MAX_CHARS,
    MILESTONES_MAX_COUNT,
    judge_prompt,
)
from mem_construct.memory.domain.tasks import TASK_SUMMARY_MAX_CHARS


SUMMARY = {
    "title": "Fix the refund export",
    "goal": "Export each refund once.",
    "current_state": "The implementation is complete.",
    "decisions": ["Keep the existing file format."],
    "changes": ["Deduplicate refund rows."],
    "validation": ["make test passed."],
    "remaining": [],
}


class TaskToolTests(ProjectFixture):
    def cli(self, *args):
        run = subprocess.run(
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
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_cli_and_mcp_submit_richer_claims_and_recall_local_notes(self) -> None:
        result = json.loads(
            self.cli(
                "submit",
                "old",
                "Round refund amounts.",
                "Verified by test.",
                "--applies-when",
                "the order ships",
                "--exceptions",
                "Keep tax.",
                "--rationale",
                "Tax code.",
            )
        )
        mid = result["id"]
        record = self.s.edit(mid, "verify", "Verified by a user.")
        self.s.save_recall_note(mid, "Local hint.", "", record["record_version"])
        replies = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("inspect", {"memory": mid}),
                ("recall", {"task": "new", "query": "Round refund amounts."}),
                (
                    "submit",
                    {
                        "task": "old",
                        "text": "Keep records.",
                        "evidence": "Test.",
                        "applies_when": "an order ships",
                        "exceptions": "Skip returns.",
                        "rationale": "Auditing.",
                    },
                ),
            ],
        )
        self.assertFalse(any(error for error, _ in replies), replies)
        inspection, recall, proposed = [json.loads(payload) for _, payload in replies]
        self.assertIn("Tax code.", inspection["evidence"])
        self.assertIn("Keep tax.", recall["records"][0]["text"])
        self.assertIn("order ships", recall["records"][0]["text"])
        self.assertEqual(recall["records"][0]["user_note"], "Local hint.")
        self.assertIn("unverified local context", recall["guidance"])
        self.assertNotIn("Tax code.", str(recall))
        candidate = json.loads(self.cli("inspect", str(proposed["id"])))
        self.assertIn("Skip returns.", candidate["text"])
        self.assertIn("Auditing.", candidate["evidence"])
        self.assertEqual(candidate["status"], "candidate")

    def test_summary_draft_command_claims_its_own_run(self):
        self.s.claim_summary_draft("old")
        self.assertEqual(
            json.loads(self.cli("summary-draft", "old")),
            {"task": "old", "status": "running elsewhere"},
        )

    def test_mcp_summary_and_milestone_round_trip(self):
        calls = [
            (
                "update_task_summary",
                {"task": "new", **SUMMARY, "covered_turn": "turn-1"},
            ),
            ("get_task_summary", {"task": "new"}),
            (
                "record_milestone",
                {
                    "task": "new",
                    "title": "Export fix",
                    "status": "passed",
                    "evidence": "The duplicate-row test passed.",
                },
            ),
            (
                "record_milestone",
                {
                    "task": "new",
                    "title": "Export fix",
                    "status": "unknown",
                    "evidence": "The duplicate-row test passed.",
                },
            ),
        ]
        replies = mcp_calls(self.root, dict(os.environ), calls)
        self.assertEqual([error for error, _ in replies], [False, False, False, True])
        summary = json.loads(replies[1][1])
        self.assertEqual(summary["revision"], 1)
        self.assertEqual(summary["covered_turn"], "turn-1")
        self.assertEqual(summary["goal"], SUMMARY["goal"])
        self.assertEqual(self.s.one("SELECT count(*) AS n FROM memories")["n"], 0)

    def test_invalid_skip_reports_a_cli_error(self) -> None:
        for task, reason in (
            ("new", " "),
            ("new", "x" * 501),
            ("absent", "No changes."),
        ):
            run = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mem_construct.cli",
                    "--project",
                    str(self.root),
                    "skip-memory",
                    task,
                    reason,
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertTrue(run.stderr)
            self.assertNotIn("Traceback", run.stderr)

    def test_skip_requires_a_reason_and_does_not_create_memory(self):
        replies = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("skip_memory", {"task": "new", "reason": " "}),
                ("skip_memory", {"task": "new", "reason": "Existing rule."}),
            ],
        )
        self.assertEqual([error for error, _ in replies], [True, False])
        self.s.record_stop("new", True)
        self.assertEqual(self.s.capture_counts()["skipped"], 1)
        self.cli("skip-memory", "new", "Only formatting changed.")
        self.assertEqual(
            self.s.task_list("new")[0]["skip_reason"], "Only formatting changed."
        )
        self.assertFalse(self.s.record_summaries())

    def test_cli_summary_and_milestone(self):
        summary = json.loads(
            self.cli(
                "task-summary",
                "new",
                "--title",
                SUMMARY["title"],
                "--goal",
                SUMMARY["goal"],
                "--current-state",
                SUMMARY["current_state"],
                "--decision",
                SUMMARY["decisions"][0],
                "--change",
                SUMMARY["changes"][0],
                "--validation",
                SUMMARY["validation"][0],
                "--covered-turn",
                "turn-2",
            )
        )
        self.assertEqual(summary["revision"], 1)
        self.assertEqual(json.loads(self.cli("task-summary", "new")), summary)
        milestone = json.loads(
            self.cli(
                "milestone",
                "new",
                "Export fix",
                "partial",
                "One check remains.",
            )
        )
        self.assertEqual(milestone["status"], "partial")


class JudgeContextBudgetTests(ProjectFixture):
    def evidence(self):
        return {
            "task": "task" * 1000,
            "labels": {"kind": "fix", "scopes": ["scope" * 1000]},
            "summary": {**SUMMARY, "revision": 1, "covered_turn": "turn-1"},
            "milestones": [
                {"id": number, "evidence": "Passed."} for number in range(1000)
            ],
            "queries": ["request" * 10_000],
            "transcripts": [],
        }

    def test_total_budget_keeps_summary_and_recent_complete_milestones(self):
        evidence = self.evidence()
        evidence["summary"]["current_state"] = "x" * 20_000
        with patch(
            "mem_construct.agents.application.task_prompt.transcript_excerpt",
            return_value="BEGIN" + "x" * 200_000 + "END",
        ):
            prompt = judge_prompt(
                evidence, "commit" * 10_000, instructions="Summarize."
            )
        self.assertLessEqual(len(prompt), JUDGE_PROMPT_MAX_CHARS)
        summary = json.loads(
            prompt.split("Current task summary (agent-reported):\n")[1].split("\n\n")[0]
        )
        self.assertEqual(summary, evidence["summary"])
        milestones = json.loads(
            prompt.split("omitted_count reports excluded entries):\n")[1].split("\n\n")[
                0
            ]
        )
        self.assertEqual(len(milestones["assessments"]), MILESTONES_MAX_COUNT)
        self.assertEqual(milestones["assessments"][-1]["id"], 999)
        self.assertEqual(milestones["omitted_count"], 1000 - MILESTONES_MAX_COUNT)
        self.assertIn("text omitted", prompt)
        self.assertTrue(prompt.endswith("END"))

    def test_oversized_milestone_is_omitted_without_breaking_json(self):
        evidence = self.evidence()
        evidence["milestones"][-1]["evidence"] = "x" * JUDGE_PROMPT_MAX_CHARS
        prompt = judge_prompt(evidence, "", instructions="Summarize.")
        milestones = json.loads(
            prompt.split("omitted_count reports excluded entries):\n")[1].split("\n\n")[
                0
            ]
        )
        self.assertEqual(milestones, {"assessments": [], "omitted_count": 1000})

    def test_oversized_legacy_summary_requires_a_shorter_replacement(self):
        evidence = self.evidence()
        evidence["summary"]["goal"] = "x" * TASK_SUMMARY_MAX_CHARS
        with self.assertRaisesRegex(ValueError, "Replace it with a shorter summary"):
            judge_prompt(evidence, "", instructions="Summarize.")
