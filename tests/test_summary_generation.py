"""Summary generation proposes context without changing task state."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_store import ProjectFixture
from test_task_tools import SUMMARY

from mem_construct.workspace.infrastructure.project import git
from mem_construct.agents.application.capture_memory import propose_memory
from mem_construct.agents.application.task_prompt import JUDGE_PROMPT_MAX_CHARS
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

    def test_automatic_fact_cannot_absorb_an_explicit_rule(self) -> None:
        self.s.record_stop("new", True)
        self.s.record_summary_push("new")
        run = self.s.claim_summary_draft("new", push_from="new", push_head="a" * 40)
        candidate = dict(
            text="Export once.",
            evidence="Initial.",
            kind="fact",
            example=None,
            scopes=["r"],
        )
        self.s.save_summary_draft("new", run, SUMMARY, 0, None, [], candidate)
        self.assertTrue(self.s.claim_submit_reminder("new"))
        with self.assertRaisesRegex(ValueError, "automatic"):
            self.s.submit(
                "new",
                "Export once.",
                "Test passed.",
                kind="rule",
                example="Two copies produce one row.",
            )
        self.assertEqual(self.s.capture_counts()["missing"], 1)
        self.assertEqual(self.s.report()["reminders"]["with_submission"], 0)
        self.s.submit("new", "Export once.", "Initial.")
        self.assertEqual(self.s.report()["reminders"]["with_submission"], 1)

    def test_failed_candidate_write_keeps_the_summary(self) -> None:
        self.s.record_summary_push("new")
        run = self.s.claim_summary_draft("new", push_from="new", push_head="a" * 40)
        self.s.db.execute("""CREATE TEMP TRIGGER fail_candidate BEFORE INSERT ON push_candidates
            BEGIN SELECT RAISE(ABORT, 'candidate save failed'); END""")
        candidate = dict(
            text="Export once.",
            evidence="Initial.",
            kind="fact",
            example=None,
            scopes=["r"],
        )
        self.s.save_summary_draft("new", run, SUMMARY, 0, None, [], candidate)
        self.assertIn("failed", self.s.summary_draft("new")["error"])
        self.assertFalse(self.s.record_summaries())
        self.assertEqual(
            self.s.apply_summary_draft("new", run)["title"], SUMMARY["title"]
        )

    def test_empty_push_range_keeps_the_pushed_head(self) -> None:
        git(self.root, "commit", "--allow-empty", "-qm", "Initial")
        self.s.start("push", "Push")
        self.s.record_summary_push("push")
        run = self.s.claim_summary_draft(
            "push", push_from="push", push_head=self.s.head()
        )
        git(self.root, "commit", "--allow-empty", "-qm", "Unpublished")
        with (
            patch(
                "mem_construct.agents.application.summarize_task.run_summary_generation",
                return_value=SUMMARY,
            ) as generate,
            patch(
                "mem_construct.agents.application.summarize_task.suggest_summary_domains",
                return_value=[],
            ),
            patch("mem_construct.agents.application.capture_memory.run_agent") as agent,
        ):
            draft_summary(self.s, "push", self.judge, run)
            self.assertNotIn("Unpublished", generate.call_args.args[1])
            agent.assert_not_called()

    def test_unknown_scope_does_not_share_unrelated_claims(self) -> None:
        self.s.start("unlabeled", "Miscellaneous")
        self.s.submit("old", "Unrelated claim.", "Evidence.", scopes=["unknown"])
        self.s.submit("unlabeled", "Same task.", "Evidence.", scopes=["unknown"])
        with (
            patch(
                "mem_construct.agents.application.capture_memory.changed_symbols",
                return_value="test +1 -0",
            ),
            patch(
                "mem_construct.agents.application.capture_memory.run_agent",
                return_value=json.dumps(
                    dict.fromkeys(("kind", "text", "example", "evidence"), "")
                ),
            ) as agent,
        ):
            propose_memory(self.s, "unlabeled", ("a", "b"), self.judge, SUMMARY)
            self.assertNotIn("Unrelated claim.", agent.call_args.args[1])
            self.assertIn("Same task.", agent.call_args.args[1])

    def test_push_captures_only_new_unverified_claims_at_the_pinned_commit(self):
        def commit(name):
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(self.root), "commit", "-qm", name], check=True
            )

        (self.root / "test_export.py").write_text(
            "def test_unique_export(): assert unique(rows)\n"
        )
        (self.root / "billing.py").write_text("def unique(rows): return set(rows)\n")
        commit("Test unique exports")
        self.s.record_stop("new", True)
        head = self.s.head()
        self.s.record_summary_push("new")
        run = self.s.claim_summary_draft(
            "new", push_from="new", push_head=self.s.head()
        )
        (self.root / "private.py").write_text("def unrelated_later_change(): pass\n")
        commit("Later change")
        answer = {
            "text": "Export each refund once.",
            "evidence": "test_unique_export passed.",
            "kind": "rule",
            "example": "Two copies of the same refund produce one row.",
        }
        with (
            patch(
                "mem_construct.agents.application.summarize_task.run_summary_generation",
                return_value=SUMMARY,
            ),
            patch(
                "mem_construct.agents.application.summarize_task.suggest_summary_domains",
                return_value=[],
            ),
            patch(
                "mem_construct.agents.application.capture_memory.run_agent",
                return_value=json.dumps(answer),
            ) as agent,
        ):
            draft_summary(self.s, "new", self.judge, run)
            prompt = agent.call_args.args[1]
            self.assertIn("test_unique_export", prompt)
            self.assertIn("make test passed", prompt)
            self.assertNotIn("unrelated_later_change", prompt)
            self.assertEqual(
                self.s.capture_counts(),
                {"missing": 1, "skipped": 0, "submitted": 0, "extracted": 1},
            )
            self.s.submit(
                "new",
                answer["text"],
                answer["evidence"],
                kind="rule",
                example=answer["example"],
            )
            self.assertEqual(
                self.s.capture_counts(),
                {"missing": 0, "submitted": 1, "skipped": 0, "extracted": 1},
            )
            self.assertFalse(self.s.claim_submit_reminder("new"))
            [record] = self.s.record_summaries()
            self.assertEqual(record["status"], "candidate")
            self.assertEqual(self.s.inspect(record["id"])["revision"], head)
            self.assertFalse(self.s.has_active_records())
            self.s.record_summary_push("new")
            retry = self.s.claim_summary_draft(
                "new", push_from="new", push_head=self.s.head()
            )
            draft_summary(self.s, "new", self.judge, retry)
            self.assertEqual(len(self.s.record_summaries()), 1)
            agent.return_value = '{"kind":"rule"}'
            self.s.record_summary_push("new")
            retry = self.s.claim_summary_draft(
                "new", push_from="new", push_head=self.s.head()
            )
            draft_summary(self.s, "new", self.judge, retry)
            self.assertIn("extraction failed", self.s.summary_draft("new")["error"])
            self.assertEqual(self.s.summary_draft("new")["status"], "ready")
            self.assertEqual(len(self.s.record_summaries()), 1)

    def test_late_proposals_cannot_write_after_replacement_or_summary_change(self):
        candidate = {
            "text": "Each refund has one reference.",
            "kind": "fact",
            "evidence": "The refund test passed.",
            "example": None,
            "scopes": ["r"],
        }
        self.s.record_summary_push("old")
        first = self.s.claim_summary_draft(
            "old", push_from="old", push_head=self.s.head()
        )
        self.s.record_summary_push("old")
        second = self.s.claim_summary_draft(
            "old", push_from="old", push_head=self.s.head()
        )
        self.s.save_summary_draft("old", first, SUMMARY, 0, None, [], candidate)
        self.assertTrue(self.s.summary_draft_running("old", second))
        self.s.update_task_summary("old", SUMMARY)
        self.s.save_summary_draft("old", second, SUMMARY, 0, None, [], candidate)
        self.assertTrue(self.s.summary_draft("old")["stale"])
        self.assertFalse(self.s.record_summaries())

    def test_push_filters_private_input_and_rejects_private_answers(self):
        (self.root / "test_refund.py").write_text(
            "def test_refund(): assert refunded(order)\ntoken = 'private_value'\n"
        )
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "commit", "-qm", "Refunds"], check=True
        )
        self.s.start("followup", "refund")
        (self.root / "test_refund.py").write_text(
            '"""\ndef fake_declaration():\nprivate_value_from_text\n"""\n'
            "def test_refund_once(): assert refunded(order)\n"
            "token = 'changed_private_value'\n"
        )
        subprocess.run(
            ["git", "-C", str(self.root), "commit", "-qam", "Test refund"], check=True
        )
        self.s.record_summary_push("followup")
        run = self.s.claim_summary_draft(
            "followup", push_from="followup", push_head=self.s.head()
        )
        with (
            patch(
                "mem_construct.agents.application.summarize_task.run_summary_generation",
                return_value=SUMMARY,
            ),
            patch(
                "mem_construct.agents.application.summarize_task.suggest_summary_domains",
                return_value=[],
            ),
            patch(
                "mem_construct.agents.application.capture_memory.run_agent",
                return_value=json.dumps(
                    {
                        "kind": "fact",
                        "text": "token=private",
                        "evidence": "Verified.",
                        "example": "",
                    }
                ),
            ) as agent,
        ):
            draft_summary(self.s, "followup", self.judge, run)
            prompt = agent.call_args.args[1]
            self.assertIn("test_refund_once", prompt)
            self.assertNotIn("private_value", prompt)
            self.assertNotIn("fake_declaration", prompt)
            self.assertIn(
                "extraction failed", self.s.summary_draft("followup")["error"]
            )
            manual = self.s.claim_summary_draft("followup")
            draft_summary(self.s, "followup", self.judge, manual)
            agent.assert_called_once()
            self.assertFalse(self.s.record_summaries())

    def test_generation_does_not_save_the_proposal(self) -> None:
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
