"""Summary generation proposes context without changing task state."""

import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_store import ProjectFixture
from test_task_tools import SUMMARY

from mem_construct.agents.application.judge_verdict import JUDGE_PROMPT_MAX_CHARS
from mem_construct.agents.application.summarize_task import (
    SUMMARY_WORKTREES_MAX_CHARS,
    draft_summary,
    prepare_summary,
    repository_worktrees,
)
from mem_construct.agents.infrastructure.summary import (
    SUMMARY_CONTENT_MAX_CHARS,
    parse_summary,
    run_summary_generation,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


class SummaryGenerationTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.log = self.base / "summary-codex-log.json"
        self.codex = self.base / "codex"
        self.codex.write_text(
            FAKE_CODEX.format(python=sys.executable, log=str(self.log))
        )
        self.codex.chmod(self.codex.stat().st_mode | stat.S_IXUSR)
        self.judge = JudgeAgent("codex", str(self.codex))

    def test_generation_accepts_pending_verdict_and_does_not_save(self):
        self.s.propose_outcome("new", False, "The visual check remains.")
        prepared = prepare_summary(
            self.s, "new", "I checked the new UI in Chrome. No issues."
        )
        self.assertEqual(prepared.base_revision, 0)
        answer = {
            **SUMMARY,
            "validation": [
                "The user reports checking the new UI in Chrome with no issues."
            ],
        }
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(answer)}):
            proposal = run_summary_generation(self.judge, prepared.prompt)
        self.assertEqual(proposal, answer)
        self.assertIsNone(self.s.task_summary("new"))
        self.assertEqual(
            self.s.verdict_proposals()[0]["evidence"], "The visual check remains."
        )
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        call = json.loads(self.log.read_text())
        self.assertIn("user-reported evidence", call["prompt"])
        self.assertIn("No issues.", call["prompt"])
        self.assertIn("Do not return a verdict", call["prompt"])
        self.assertIn("Preserve supported decisions", call["prompt"])
        self.assertIn("Omit work done in other repositories", call["prompt"])
        self.assertIn(f"Task worktree: {self.s.root}", call["prompt"])
        self.assertIn(
            f"Current worktrees of the task repository:\n{self.s.root}\n",
            call["prompt"],
        )
        self.assertEqual(call["args"][call["args"].index("--sandbox") + 1], "read-only")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))

    def test_draft_saves_a_proposal_or_the_failure(self):
        run = self.s.claim_summary_draft("new")
        domains = {
            "suggestions": [
                {"id": "r", "reason": "The task fixes the refund export."},
                {"id": "unknown", "reason": "Not in the catalog."},
            ]
        }
        answers = {
            "FAKE_CODEX_ANSWER": json.dumps(SUMMARY),
            "FAKE_CODEX_DOMAINS": json.dumps(domains),
        }
        with patch.dict(os.environ, answers):
            draft_summary(self.s, "new", self.judge, run)
        draft = self.s.summary_draft("new")
        self.assertEqual((draft["status"], draft["proposal"]), ("ready", SUMMARY))
        self.assertEqual(
            draft["domain_suggestions"],
            [{"id": "r", "reason": "The task fixes the refund export."}],
        )
        self.assertIn("Project catalog", json.loads(self.log.read_text())["prompt"])
        self.assertIsNone(self.s.task_summary("new"))

        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(SUMMARY)}):
            with self.assertRaisesRegex(RuntimeError, "list of domain suggestions"):
                draft_summary(
                    self.s, "new", self.judge, self.s.claim_summary_draft("new")
                )
        self.assertEqual(self.s.summary_draft("new")["status"], "failed")

        with patch.dict(os.environ, {"FAKE_CODEX_FAIL": "1"}):
            with self.assertRaises(RuntimeError):
                draft_summary(
                    self.s, "new", self.judge, self.s.claim_summary_draft("new")
                )
        self.assertEqual(self.s.summary_draft("new")["status"], "failed")

    def test_draft_retries_once_with_new_summary_and_turn(self):
        run = self.s.claim_summary_draft("new")
        prompts = []

        def generate(judge: JudgeAgent, prompt: str) -> dict:
            prompts.append(prompt)
            if len(prompts) == 1:
                self.s.record_host_turn("new", "session", "latest", None)
                self.s.update_task_summary("new", {**SUMMARY, "goal": "Updated goal."})
            return {**SUMMARY, "title": f"Attempt {len(prompts)}"}

        module = "mem_construct.agents.application.summarize_task"
        with (
            patch(f"{module}.run_summary_generation", side_effect=generate),
            patch(f"{module}.suggest_summary_domains", return_value=[]),
        ):
            draft_summary(self.s, "new", self.judge, run)
        self.assertEqual(len(prompts), 2)
        self.assertIn("Updated goal.", prompts[1])
        self.assertFalse(self.s.summary_draft("new")["stale"])
        saved = self.s.apply_summary_draft("new", run)
        self.assertEqual(
            (saved["title"], saved["covered_turn"]), ("Attempt 2", "latest")
        )

    def test_a_replaced_run_skips_the_domain_call(self):
        run = self.s.claim_summary_draft("new")

        def replace(judge: JudgeAgent, prompt: str) -> dict:
            self.s.record_summary_push("new")
            self.s.claim_summary_draft("new", push_from="new")
            return SUMMARY

        module = "mem_construct.agents.application.summarize_task"
        with (
            patch(f"{module}.run_summary_generation", side_effect=replace),
            patch(f"{module}.suggest_summary_domains") as domains,
        ):
            draft_summary(self.s, "new", self.judge, run)
        domains.assert_not_called()
        self.assertEqual(self.s.summary_draft("new")["status"], "running")

    def test_preparation_captures_revision_and_latest_turn(self):
        self.s.update_task_summary("new", SUMMARY, "turn-1")
        self.s.record_host_turn("new", "session", "turn-2", None)
        prepared = prepare_summary(self.s, "new")
        self.s.update_task_summary(
            "new", {**SUMMARY, "remaining": ["Review the diff."]}, "turn-3"
        )
        self.assertEqual(prepared.base_revision, 1)
        self.assertEqual(prepared.covered_turn, "turn-2")
        self.assertLessEqual(len(prepared.prompt), JUDGE_PROMPT_MAX_CHARS)
        self.assertIn(SUMMARY["goal"], prepared.prompt)

    def test_worktree_list_keeps_complete_paths_within_budget(self):
        roots = [Path("/w") / f"{n:03d}{'x' * 95}" for n in range(30)]
        with patch(
            "mem_construct.agents.application.summarize_task.worktrees",
            return_value=roots,
        ):
            listed = repository_worktrees(self.s)
        self.assertEqual(listed.splitlines()[:-1], [str(r) for r in roots[:19]])
        self.assertTrue(listed.endswith("(11 more are not listed.)\n"))
        self.assertLessEqual(len(listed), SUMMARY_WORKTREES_MAX_CHARS + 40)

    def test_additional_context_cannot_exceed_budget(self):
        with self.assertRaisesRegex(ValueError, "8000"):
            prepare_summary(self.s, "new", "x" * 8001)

    def test_invalid_generated_content_does_not_save(self):
        invalid = [
            "not json",
            "[]",
            json.dumps({**SUMMARY, "verdict": "pass"}),
            json.dumps({**SUMMARY, "goal": " "}),
            json.dumps({**SUMMARY, "decisions": "Keep the format."}),
            json.dumps({**SUMMARY, "validation": [3]}),
            json.dumps({**SUMMARY, "changes": [""]}),
            json.dumps({**SUMMARY, "goal": "x" * SUMMARY_CONTENT_MAX_CHARS}),
        ]
        for answer in invalid:
            with self.subTest(answer=answer[:60]), self.assertRaises(RuntimeError):
                parse_summary(answer)
        self.assertIsNone(self.s.task_summary("new"))

    def test_generator_reports_codex_failure_without_saving(self):
        prepared = prepare_summary(self.s, "new")
        with patch.dict(os.environ, {"FAKE_CODEX_FAIL": "1"}):
            with self.assertRaisesRegex(RuntimeError, "status 3"):
                run_summary_generation(self.judge, prepared.prompt)
        self.assertIsNone(self.s.task_summary("new"))

    def test_real_missing_worktree_is_explicit_and_does_not_block_summary(self):
        evidence = self.s.summary_evidence("new")
        evidence["start_head"] = "abc123"
        evidence["worktree_root"] = str(self.base / "removed-worktree")
        with patch.object(self.s, "summary_evidence", return_value=evidence):
            prepared = prepare_summary(self.s, "new")
        self.assertIn(
            "Commit evidence is unavailable for this task worktree", prepared.prompt
        )
        self.assertIsNone(self.s.task_summary("new"))
