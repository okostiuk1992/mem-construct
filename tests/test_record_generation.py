"""Record generation preserves candidate state and binds recommendations to their evidence."""

import json
import os
import stat
import subprocess
import sys
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_store import ProjectFixture
from test_task_tools import SUMMARY

from mem_construct.agents.application.judge_record import (
    prepare_assistance,
    prepare_record_review,
    record_judge_prompt,
    save_record_review,
)
from mem_construct.agents.application.task_prompt import JUDGE_PROMPT_MAX_CHARS
from mem_construct.memory.application.checks import run_check
from mem_construct.agents.infrastructure.judge import (
    parse_review,
    run_record_judge,
    run_record_advice,
)
from mem_construct.agents.infrastructure.record_improvement import (
    parse_record_improvement,
    run_record_improvement,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent

IMPROVEMENT = {
    "text": "The export rounds each refund amount to cents.",
    "evidence": "The user confirmed the export format. The rounding test passed.",
    "example": "A refund of 1.005 exports as 1.01.",
    "check": ["make", "test"],
}


class RecordGenerationTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.memory = self.s.submit(
            "new", "The export rounds refunds.", "The rounding test passed."
        )["id"]
        self.log = self.base / "record-codex-log.json"
        self.codex = self.base / "codex"
        self.codex.write_text(
            FAKE_CODEX.format(python=sys.executable, log=str(self.log))
        )
        self.codex.chmod(self.codex.stat().st_mode | stat.S_IXUSR)
        self.judge = JudgeAgent("codex", str(self.codex))

    def test_advice_requires_text_and_keeps_model_tools_disabled(self) -> None:
        advice = {
            "recommendation": "Read the refund test.",
            "missing_evidence": "",
            "questions": "Which date?",
        }
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(advice)}):
            self.assertEqual(run_record_advice(self.judge, "Compare."), advice)
        call = json.loads(self.log.read_text())
        self.assertEqual(call["args"][call["args"].index("--sandbox") + 1], "read-only")
        for invalid in (
            {"questions": None},
            {"missing_evidence": "x" * 4001},
            {"recommendation": ""},
            {"check": ["make"]},
        ):
            with patch(
                "mem_construct.agents.infrastructure.judge.run_agent",
                return_value=json.dumps({**advice, **invalid}),
            ):
                with self.assertRaises(RuntimeError):
                    run_record_advice(self.judge, "Compare.")

    def test_improvement_generation_reads_latest_summary_and_changes_nothing(self):
        self.s.update_task_summary("new", SUMMARY)
        before = self.s.inspect(self.memory)
        prepared = prepare_assistance(
            self.s,
            self.memory,
            "improve",
            "I checked the exported format.",
            False,
            None,
        )
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(IMPROVEMENT)}):
            proposal = run_record_improvement(self.judge, prepared.prompt)
        self.assertEqual(proposal, IMPROVEMENT)
        self.assertEqual(self.s.inspect(self.memory), before)
        call = json.loads(self.log.read_text())
        self.assertIn(SUMMARY["goal"], call["prompt"])
        self.assertIn("I checked the exported format.", call["prompt"])
        self.assertIn("A proposed check is not an executed check", call["prompt"])
        self.assertEqual(call["args"][call["args"].index("--sandbox") + 1], "read-only")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertIsNone(self.s.candidates()[0]["proposed_review"])

    def test_review_again_captures_version_and_preserves_user_attribution(self):
        self.s.propose_review(self.memory, False, "More evidence was needed.")
        prepared = prepare_record_review(
            self.s, self.memory, "I confirmed the example."
        )
        answer = {
            "decision": "accept",
            "reason": "The user confirmed the example.",
            "evidence": "The user confirmed the example.",
        }
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(answer)}):
            review = run_record_judge(self.judge, prepared.prompt)
        saved = save_record_review(
            self.s, self.memory, review, expected_version=prepared.record_version
        )
        self.assertTrue(saved["accept"])
        self.assertEqual(saved["record_version"], prepared.record_version)
        self.assertEqual(self.s.inspect(self.memory)["status"], "candidate")
        self.assertIn("observed test results", prepared.prompt)
        self.assertIn("I confirmed the example.", prepared.prompt)

    def test_changed_candidate_keeps_review_bound_to_its_original_version(self):
        prepared = prepare_record_review(self.s, self.memory)
        self.s.apply_record_improvement(
            self.memory, IMPROVEMENT, expected_version=prepared.record_version
        )
        saved = save_record_review(
            self.s,
            self.memory,
            {"accept": True, "reason": "Old reason.", "evidence": "Old evidence."},
            expected_version=prepared.record_version,
            record_snapshot=prepared.record_snapshot,
        )
        self.assertTrue(saved["stale"])
        history = self.s.record_review_history(self.memory)
        self.assertEqual(history[-1]["record_snapshot"], prepared.record_snapshot)
        self.assertNotEqual(history[-1]["record_snapshot"]["text"], IMPROVEMENT["text"])
        self.assertEqual(saved["record_version"], prepared.record_version)
        self.assertEqual(self.s.inspect(self.memory)["status"], "candidate")

    def test_improvement_rejects_invalid_fields_and_unsafe_command_shapes(self):
        invalid = [
            "not JSON",
            "[]",
            json.dumps({**IMPROVEMENT, "verified": True}),
            json.dumps({**IMPROVEMENT, "text": " "}),
            json.dumps({**IMPROVEMENT, "text": "x" * 2001}),
            json.dumps({**IMPROVEMENT, "example": "x" * 321}),
            json.dumps({**IMPROVEMENT, "check": "make test"}),
            json.dumps({**IMPROVEMENT, "check": ["Run the resolver test."]}),
            json.dumps({**IMPROVEMENT, "check": ["make\ntest"]}),
            json.dumps({**IMPROVEMENT, "check": ["x"] * 33}),
        ]
        for answer in invalid:
            with self.subTest(answer=answer[:60]), self.assertRaises(RuntimeError):
                parse_record_improvement(answer)
        self.assertEqual(
            parse_record_improvement(
                json.dumps({**IMPROVEMENT, "example": None, "check": None})
            )["check"],
            None,
        )
        for answer in (
            {"decision": "accept", "reason": "r", "evidence": "x", "extra": True},
            {"decision": "reject", "reason": "r", "evidence": "x" * 4001},
        ):
            with self.assertRaises(RuntimeError):
                parse_review(json.dumps(answer))

    def test_record_prompt_is_bounded_without_truncating_summary_json(self):
        evidence = self.s.review_evidence(self.memory)
        evidence["task_summary"] = {**SUMMARY, "current_state": "x" * 20_000}
        with patch(
            "mem_construct.agents.application.judge_record.transcript_excerpt",
            return_value="BEGIN" + "x" * 200_000 + "END",
        ):
            prompt = record_judge_prompt(evidence, "commit" * 10_000, "context" * 1000)
        self.assertLessEqual(len(prompt), JUDGE_PROMPT_MAX_CHARS)
        summary = json.loads(
            prompt.split("Latest task summary (agent-reported):\n")[1].split("\n\n")[0]
        )
        self.assertEqual(summary, evidence["task_summary"])
        self.assertIn("text omitted", prompt)
        self.assertTrue(prompt.endswith("END"))
        with self.assertRaisesRegex(ValueError, "8000"):
            prepare_record_review(self.s, self.memory, "x" * 8001)

    def test_missing_worktree_marks_evidence_unavailable(self):
        evidence = self.s.review_evidence(self.memory)
        evidence["start_head"] = "abc123"
        evidence["worktree_root"] = str(self.base / "removed")
        with patch.object(self.s, "review_evidence", return_value=evidence):
            prepared = prepare_assistance(
                self.s, self.memory, "improve", "", False, None
            )
        self.assertIn("Commit evidence is unavailable", prepared.prompt)

    def test_passing_check_cannot_verify_a_changed_record(self):
        captured = prepare_record_review(self.s, self.memory).record_version

        def changed_during_check(command, cwd):
            self.s.apply_record_improvement(
                self.memory, IMPROVEMENT, expected_version=captured
            )
            return subprocess.CompletedProcess(command, 0)

        with patch(
            "mem_construct.memory.application.checks.subprocess.run",
            side_effect=changed_during_check,
        ):
            with self.assertRaisesRegex(ValueError, "changed|version|stale"):
                run_check(self.s, self.memory, ["make", "test"], None)
        self.assertEqual(self.s.inspect(self.memory)["status"], "candidate")

    def test_check_with_stale_confirmation_never_runs(self):
        with patch("mem_construct.memory.application.checks.subprocess.run") as execute:
            with self.assertRaisesRegex(ValueError, "changed"):
                run_check(
                    self.s, self.memory, ["make", "test"], None, expected_version="old"
                )
        execute.assert_not_called()

    def test_active_revision_proposal_preserves_source_and_verified_evidence(self):
        self.s.edit(
            self.memory,
            "verify",
            "The user verified the export boundary.",
            example="1.005 exports as 1.01.",
        )
        before = self.s.inspect(self.memory)
        prepared = prepare_assistance(
            self.s,
            self.memory,
            "improve",
            "Clarify the rounding boundary.",
            False,
            None,
        )
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(IMPROVEMENT)}):
            proposal = run_record_improvement(self.judge, prepared.prompt)
        self.assertEqual(proposal, IMPROVEMENT)
        self.assertEqual(self.s.inspect(self.memory), before)
        self.assertEqual(self.s.candidates(), [])
        self.assertEqual(prepared.record_version, before["record_version"])
        self.assertEqual(prepared.record_snapshot["status"], "active")
        self.assertIn("Status: active", prepared.prompt)
        self.assertIn(
            "Verified proof:\nThe user verified the export boundary.", prepared.prompt
        )
        self.assertIn("Verified example:\n1.005 exports as 1.01.", prepared.prompt)
        self.assertIn("creates a separate revision candidate", prepared.prompt)
        self.assertIn("active original remains unchanged", prepared.prompt)

    def test_active_record_does_not_gain_candidate_review_or_ignore_proof_changes(self):
        self.s.edit(self.memory, "verify", "The first verification passed.")
        prepared = prepare_assistance(self.s, self.memory, "improve", "", False, None)
        with self.assertRaisesRegex(ValueError, "candidate"):
            prepare_record_review(self.s, self.memory)
        self.s.edit(self.memory, "verify", "The user checked the latest boundary.")
        self.assertNotEqual(
            prepared.record_version, self.s.inspect(self.memory)["record_version"]
        )
        self.assertEqual(
            prepared.record_snapshot["proof"], "The first verification passed."
        )
        self.s.edit(self.memory, "forget")
        with self.assertRaisesRegex(ValueError, "candidate|active"):
            prepare_assistance(self.s, self.memory, "improve", "", False, None)
