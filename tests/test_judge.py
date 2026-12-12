"""Codex or Claude judges a task on request. Its verdict waits as a proposal for the user."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.agents.application.judge_record import (
    build_record_judge_prompt,
    save_record_review,
)
from mem_construct.agents.application.judge_verdict import request_verdict_proposal
from mem_construct.agents.infrastructure.judge import (
    RECORD_JUDGE_INSTRUCTIONS,
    CLAUDE_SYSTEM_PROMPT,
    MESSAGE_MAX_CHARS,
    TRANSCRIPT_MAX_CHARS,
    VERDICT_SCHEMA,
    parse_review,
    parse_verdict,
    run_judge,
    run_record_judge,
    transcript_excerpt,
)
from mem_construct.agents.infrastructure.record_improvement import (
    IMPROVEMENT_INSTRUCTIONS,
)
from mem_construct.workspace.infrastructure.settings import (
    JudgeAgent,
    judge_agent_setting,
)

# The fake Codex records its arguments, its folder, and two settings, then answers.
FAKE_CODEX = """#!{python}
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
with open({log!r}, "w") as log:
    json.dump({{"args": args, "cwd": os.getcwd(), "prompt": prompt,
               "reminder": os.environ.get("MEMORY_SUBMIT_REMINDER"),
               "verdicts": os.environ.get("MEMORY_AGENT_VERDICTS")}}, log)
if os.environ.get("FAKE_CODEX_FAIL"):
    print("model refused", file=sys.stderr)
    sys.exit(3)
answer = args[args.index("--output-last-message") + 1]
with open(args[args.index("--output-schema") + 1]) as schema:
    asks_domains = "suggestions" in json.load(schema)["properties"]
with open(answer, "w") as out:
    if asks_domains and os.environ.get("FAKE_CODEX_DOMAINS"):
        out.write(os.environ["FAKE_CODEX_DOMAINS"])
        sys.exit(0)
    out.write(os.environ.get("FAKE_CODEX_ANSWER") or json.dumps(
        {{"verdict": "pass", "reason": "The requested change passed make test.",
          "evidence": "make test passed.", "check": ["make", "test"]}}))
"""

# The fake Claude records its arguments, its folder, and two settings, then prints the
# JSON result of a print run.
FAKE_CLAUDE = """#!{python}
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
with open({log!r}, "w") as log:
    json.dump({{"args": args, "cwd": os.getcwd(), "prompt": prompt,
               "reminder": os.environ.get("MEMORY_SUBMIT_REMINDER"),
               "verdicts": os.environ.get("MEMORY_AGENT_VERDICTS")}}, log)
print(os.environ.get("FAKE_CLAUDE_REPLY") or json.dumps({{"is_error": False,
    "structured_output": {{"verdict": "pass", "reason": "The requested change passed make test.",
    "evidence": "make test passed.",
                           "check": ["make", "test"]}}}}))
"""

CLAUDE_LINES = [
    {"type": "user", "message": {"content": "Fix the refund export."}},
    {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "I run the tests."},
                {"type": "tool_use", "name": "Bash", "input": {"command": "make test"}},
            ]
        },
    },
    {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": "12 passed"}]},
    },
    {"type": "api-request", "data": "ignored"},
]
CODEX_LINES = [
    {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Done."}],
        },
    },
    {
        "type": "response_item",
        "payload": {"type": "function_call", "name": "shell", "arguments": "{}"},
    },
    {
        "type": "response_item",
        "payload": {"type": "function_call_output", "output": "ok"},
    },
]


class JudgeTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.log = self.base / "codex-log.json"
        self.codex = self.base / "codex"
        self.codex.write_text(
            FAKE_CODEX.format(python=sys.executable, log=str(self.log))
        )
        self.codex.chmod(self.codex.stat().st_mode | stat.S_IXUSR)
        self.judge = JudgeAgent("codex", str(self.codex))
        transcript = self.base / "t.jsonl"
        lines = [json.dumps(line) for line in CLAUDE_LINES] + ["not json"]
        transcript.write_text("\n".join(lines))
        self.s.record_host_turn("new", "new", "turn-1", str(transcript))
        self.s.recall("new", "Fix the refund export.", "turn-1")

    def test_macos_judge_finds_node_when_the_app_has_only_system_paths(self) -> None:
        self.codex.write_text(
            FAKE_CODEX.format(python="/usr/bin/env node", log=str(self.log))
        )
        (self.base / "node").symlink_to(sys.executable)
        system = "/usr/bin:/bin:/usr/sbin:/sbin"
        with (
            patch.dict(os.environ, {"PATH": system}),
            patch("sys.platform", "darwin"),
            patch(
                "mem_construct.agents.infrastructure.judge.MACOS_COMMAND_DIRS",
                (str(self.base),),
            ),
        ):
            self.assertTrue(run_judge(JudgeAgent("codex", "codex"), "test")["success"])
            with patch(
                "mem_construct.agents.infrastructure.judge.MACOS_COMMAND_DIRS", ()
            ):
                self.assertTrue(run_judge(self.judge, "test")["success"])
            self.assertEqual(os.environ["PATH"], system)

    def test_record_prompts_explain_the_proof_of_an_accepted_recommendation(
        self,
    ) -> None:
        prefix = "Accepted the judge recommendation"
        page = (
            Path(__file__).parents[1] / "src/mem_construct/ui/interface/static/app.js"
        )
        self.assertIn(f"`{prefix}: ${{proposal.evidence}}`", page.read_text())
        for instructions in (RECORD_JUDGE_INSTRUCTIONS, IMPROVEMENT_INSTRUCTIONS):
            self.assertIn(f'A proof that starts with "{prefix}"', instructions)

    def test_transcript_excerpt_reads_both_hosts_and_keeps_the_ends(self):
        claude = self.base / "t.jsonl"
        codex = self.base / "c.jsonl"
        codex.write_text("\n".join(json.dumps(line) for line in CODEX_LINES))
        text = transcript_excerpt([str(claude), str(codex), str(self.base / "missing")])
        self.assertEqual(
            text.splitlines(),
            [
                "USER: Fix the refund export.",
                "ASSISTANT: I run the tests.",
                'ASSISTANT: [tool Bash] {"command": "make test"}',
                "USER: [tool result] 12 passed",
                "ASSISTANT: Done.",
                "ASSISTANT: [tool shell] {}",
                "TOOL: [tool result] ok",
            ],
        )
        long = self.base / "long.jsonl"
        long.write_text(
            json.dumps({"type": "user", "message": {"content": "start " + "x" * 9_000}})
        )
        clipped = transcript_excerpt([str(long)])
        self.assertLessEqual(len(clipped), MESSAGE_MAX_CHARS + 10)
        self.assertTrue(clipped.startswith("USER: start"))

    def test_excerpt_keeps_agent_answers_before_old_tool_lines(self):
        def say(role, text):
            return {"type": role, "message": {"content": text}}

        def tool(n):
            block = {"type": "tool_result", "content": f"output {n} " + "y" * 500}
            return {"type": "user", "message": {"content": [block]}}

        events = [
            say("user", "Pick the domains of ABC-1."),
            say("assistant", "Domains: billing."),
        ]
        events += [tool(n) for n in range(400)]
        events += [
            say("user", "Now fix the export."),
            say("assistant", "Fixed. Tests pass."),
        ]
        transcript = self.base / "mixed.jsonl"
        transcript.write_text("\n".join(json.dumps(e) for e in events))

        text = transcript_excerpt([str(transcript)])
        self.assertLess(len(text), TRANSCRIPT_MAX_CHARS + 200)
        for line in (
            "USER: Pick the domains",
            "ASSISTANT: Domains: billing.",
            "ASSISTANT: Fixed.",
        ):
            self.assertIn(line, text)
        # The latest tool lines stay. The oldest ones give way to the answers.
        self.assertIn("output 399", text)
        self.assertNotIn("output 0 ", text)
        self.assertRegex(text, r"\[… \d+ lines omitted …\]")
        lines = text.splitlines()
        self.assertLess(
            lines.index("ASSISTANT: Domains: billing."),
            lines.index("USER: Now fix the export."),
        )

    def test_parse_verdict_refuses_bad_answers(self):
        for text in (
            "not json",
            '{"verdict": "maybe", "reason": "r", "evidence": "x", "check": null}',
            '{"verdict": "pass", "reason": "r", "evidence": " ", "check": null}',
            '{"verdict": "pass", "reason": "r", "evidence": "x", "check": []}',
            # A verdict without its deciding reason is refused.
            '{"verdict": "pass", "evidence": "x", "check": null}',
            '{"verdict": "pass", "reason": " ", "evidence": "x", "check": null}',
        ):
            with self.assertRaises(RuntimeError, msg=text):
                parse_verdict(text)
        self.assertEqual(
            parse_verdict(
                '{"verdict": "fail", "reason": " The suite fails. ", '
                '"evidence": "Tests fail.", "check": null}'
            ),
            {
                "success": False,
                "reason": "The suite fails.",
                "evidence": "Tests fail.",
                "check": None,
            },
        )

    def test_request_saves_a_pending_proposal_and_isolates_codex(self):
        proposal = request_verdict_proposal(self.s, "new", self.judge)
        self.assertEqual(
            (proposal["success"], proposal["check"], proposal["status"]),
            (True, ["make", "test"], "pending"),
        )
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        [pending] = self.s.verdict_proposals()
        self.assertEqual(
            (pending["task"], pending["evidence"]), ("new", "make test passed.")
        )

        call = json.loads(self.log.read_text())
        args = call["args"]
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertEqual((call["reminder"], call["verdicts"]), ("off", "off"))
        self.assertIn("First query:\nFix the refund export.", call["prompt"])
        self.assertIn("ASSISTANT: [tool Bash]", call["prompt"])

        with self.assertRaisesRegex(ValueError, "pending proposed verdict"):
            request_verdict_proposal(self.s, "new", self.judge)

    def test_the_reason_stays_with_the_proposal_and_its_history(self):
        request_verdict_proposal(self.s, "new", self.judge)
        reason = "The requested change passed make test."
        [pending] = self.s.verdict_proposals()
        self.assertEqual(pending["reason"], reason)
        self.s.decide_verdict("new", "reject")
        [archived] = self.s.task_verdict_history("new")
        self.assertEqual((archived["status"], archived["reason"]), ("rejected", reason))
        # A proposal from an earlier version has no reason.
        self.s.propose_outcome("new", False, "It fails.")
        [pending] = self.s.verdict_proposals()
        self.assertIsNone(pending["reason"])

    def test_request_reports_a_failed_or_bad_judge(self):
        with patch.dict(os.environ, {"FAKE_CODEX_FAIL": "1"}):
            with self.assertRaisesRegex(RuntimeError, "status 3: model refused"):
                request_verdict_proposal(self.s, "new", self.judge)
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": "no"}):
            with self.assertRaisesRegex(RuntimeError, "JSON"):
                request_verdict_proposal(self.s, "new", self.judge)
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            request_verdict_proposal(
                self.s, "new", JudgeAgent("codex", str(self.base / "no-codex"))
            )
        self.assertEqual(self.s.verdict_proposals(), [])

    def test_claude_judges_without_tools_settings_or_session_files(self):
        claude = self.base / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(self.log)))
        claude.chmod(0o700)
        judge = JudgeAgent("claude", str(claude))

        proposal = request_verdict_proposal(self.s, "new", judge)
        self.assertEqual((proposal["success"], proposal["status"]), (True, "pending"))
        call = json.loads(self.log.read_text())
        args = call["args"]
        self.assertEqual(
            json.loads(args[args.index("--json-schema") + 1]), VERDICT_SCHEMA
        )
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--system-prompt") + 1], CLAUDE_SYSTEM_PROMPT)
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        for flag in (
            "--print",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--disable-slash-commands",
        ):
            self.assertIn(flag, args)
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertEqual((call["reminder"], call["verdicts"]), ("off", "off"))
        self.assertIn("First query:\nFix the refund export.", call["prompt"])

    def test_claude_reports_an_error_or_a_missing_answer(self):
        claude = self.base / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(self.log)))
        claude.chmod(0o700)
        judge = JudgeAgent("claude", str(claude))
        for reply, problem in (
            ("not json", "did not answer with JSON"),
            ('{"is_error": true, "result": "Not logged in"}', "error: Not logged in"),
            ('{"is_error": false, "result": "text"}', "no structured answer"),
        ):
            with patch.dict(os.environ, {"FAKE_CLAUDE_REPLY": reply}):
                with self.assertRaisesRegex(RuntimeError, problem):
                    request_verdict_proposal(self.s, "new", judge)
        with self.assertRaisesRegex(RuntimeError, "Claude did not start.*CLAUDE"):
            run_judge(JudgeAgent("claude", str(self.base / "no-claude")), "prompt")
        self.assertEqual(self.s.verdict_proposals(), [])

    def test_judge_setting_picks_the_provider_and_its_command(self):
        unset = {
            k: v for k, v in os.environ.items() if not k.startswith("MEMORY_JUDGE")
        }
        for env, agent in (
            ({}, JudgeAgent("codex", "codex")),
            ({"MEMORY_JUDGE_CODEX": "/bin/codex"}, JudgeAgent("codex", "/bin/codex")),
            ({"MEMORY_JUDGE_PROVIDER": "claude"}, JudgeAgent("claude", "claude")),
            (
                {"MEMORY_JUDGE_PROVIDER": "claude", "MEMORY_JUDGE_CLAUDE": "/bin/cl"},
                JudgeAgent("claude", "/bin/cl"),
            ),
        ):
            with patch.dict(os.environ, {**unset, **env}, clear=True):
                self.assertEqual(judge_agent_setting(), agent)
        with patch.dict(os.environ, {"MEMORY_JUDGE_PROVIDER": "gemini"}):
            with self.assertRaisesRegex(ValueError, "codex or claude"):
                judge_agent_setting()
        env = {"MEMORY_JUDGE_PROVIDER": "claude", "MEMORY_JUDGE_CLAUDE": " "}
        with patch.dict(os.environ, env):
            with self.assertRaisesRegex(ValueError, "MEMORY_JUDGE_CLAUDE"):
                judge_agent_setting()

    def test_unproven_verdict_proposes_nothing(self):
        answer = json.dumps(
            {
                "verdict": "unproven",
                "reason": "No check result is available.",
                "evidence": "No check output.",
                "check": None,
            }
        )
        self.assertIsNone(parse_verdict(answer)["success"])
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": answer}):
            with self.assertRaisesRegex(
                ValueError, "no proof.*No check result is available.*No check output"
            ):
                request_verdict_proposal(self.s, "new", self.judge)
        self.assertEqual(self.s.verdict_proposals(), [])
        self.assertEqual(self.s.report()["outcomes"]["judged"], 0)
        self.assertIn(
            "Answer unproven when", json.loads(self.log.read_text())["prompt"]
        )

    def submit_candidate(self) -> int:
        return self.s.submit(
            "new",
            "The refund export rounds each amount to cents.",
            "make test passed.",
            kind="rule",
            example="1.005 exports as 1.01.",
            check=["make", "test"],
        )["id"]

    def test_record_judge_proposes_a_review_that_changes_no_record(self):
        memory = self.submit_candidate()
        answer = json.dumps(
            {
                "decision": "reject",
                "reason": "No observed check supports the claim.",
                "evidence": "No test ran.",
            }
        )
        prompt = build_record_judge_prompt(self.s, memory)
        for part in (
            "Claim:\nThe refund export rounds each amount to cents.",
            "Evidence of the submitter:\nmake test passed.",
            "Proposed example:\n1.005 exports as 1.01.",
            "Proposed check:\nmake test",
            "ASSISTANT: [tool Bash]",
        ):
            self.assertIn(part, prompt)

        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": answer}):
            review = run_record_judge(self.judge, prompt)
        saved_review = save_record_review(self.s, memory, review)
        self.assertFalse(saved_review["accept"])
        self.assertEqual(saved_review["evidence"], "No test ran.")
        # The reason stays with the recommendation and its history.
        reason = "No observed check supports the claim."
        self.assertEqual(saved_review["reason"], reason)
        [candidate] = self.s.candidates()
        self.assertEqual(candidate["proposed_review"]["reason"], reason)
        self.assertEqual(candidate["review_history"][-1]["reason"], reason)
        [candidate] = self.s.candidates()
        self.assertEqual(candidate["status"], "candidate")
        self.assertEqual(candidate["proposed_review"]["accept"], review["accept"])
        self.assertEqual(candidate["proposed_review"]["evidence"], review["evidence"])
        call = json.loads(self.log.read_text())
        schema = call["args"][call["args"].index("--output-schema") + 1]
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertTrue(schema.endswith("schema.json"))

        self.assertIn("Claim:", build_record_judge_prompt(self.s, memory))
        # A retry of the write replaces the proposal while the record is a candidate.
        self.s.propose_review(memory, True, "The transcript shows the test.")
        self.assertTrue(self.s.candidates()[0]["proposed_review"]["accept"])

    def test_record_judge_refuses_a_decided_record_and_a_bad_answer(self):
        memory = self.submit_candidate()
        other = self.s.submit("new", "A second claim.", "Seen in the code.")["id"]
        self.assertIsNone(self.s.candidates()[1]["proposed_review"])
        self.s.edit(other, "forget")
        with self.assertRaisesRegex(ValueError, "not a candidate"):
            build_record_judge_prompt(self.s, other)
        with self.assertRaisesRegex(ValueError, "not a candidate"):
            self.s.propose_review(other, True, "Late answer.")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            build_record_judge_prompt(self.s, 999)
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.s.propose_review(memory, True, " ")

        for text, problem in (
            ("no", "JSON"),
            (
                '{"decision": "maybe", "reason": "r", "evidence": "x"}',
                "accept or reject",
            ),
            ('{"decision": "accept", "reason": "r", "evidence": " "}', "no evidence"),
            # A review without its deciding reason is refused.
            ('{"decision": "accept", "evidence": "x"}', "accept or reject"),
            ('{"decision": "accept", "reason": " ", "evidence": "x"}', "no reason"),
        ):
            with self.assertRaisesRegex(RuntimeError, problem):
                parse_review(text)
        # The task verdict of the default fake answer is not a review.
        with self.assertRaisesRegex(RuntimeError, "accept or reject"):
            run_record_judge(self.judge, "prompt")

    def test_cli_request_uses_the_judge_setting(self):
        env = {**os.environ, "MEMORY_JUDGE_CODEX": str(self.codex)}
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "--project",
                str(self.root),
                "verdicts",
                "request",
                "new",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "pending")
        again = subprocess.run(
            [
                sys.executable,
                "-m",
                "mem_construct.cli",
                "--project",
                str(self.root),
                "verdicts",
                "request",
                "new",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(again.returncode, 1)
        self.assertIn("pending proposed verdict", again.stderr)
