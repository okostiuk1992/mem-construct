"""Test the memory judge and the evidence it receives."""

import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.agents.application.judge_record import (
    build_record_judge_prompt,
    save_record_review,
)
from mem_construct.agents.infrastructure.judge import (
    RECORD_JUDGE_INSTRUCTIONS,
    CLAUDE_SYSTEM_PROMPT,
    MESSAGE_MAX_CHARS,
    TRANSCRIPT_MAX_CHARS,
    REVIEW_SCHEMA,
    failure_detail,
    parse_review,
    run_record_judge,
    transcript_excerpt,
)
from mem_construct.agents.infrastructure.record_improvement import (
    IMPROVEMENT_INSTRUCTIONS,
    run_record_assessment,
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
    fields = set(json.load(schema)["properties"])
asks_domains = bool({{"suggestions", "new_domain"}} & fields)
with open(answer, "w") as out:
    if asks_domains and os.environ.get("FAKE_CODEX_DOMAINS"):
        out.write(os.environ["FAKE_CODEX_DOMAINS"])
        sys.exit(0)
    out.write(os.environ.get("FAKE_CODEX_ANSWER") or json.dumps(
        {{"ok": True}} if "ok" in fields else
        {{"decision": "accept", "reason": "The check supports the claim.",
          "evidence": "make test passed."}}))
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
asks_ok = "ok" in json.loads(args[args.index("--json-schema") + 1])["properties"]
print(os.environ.get("FAKE_CLAUDE_REPLY") or json.dumps({{"is_error": False,
    "structured_output": {{"ok": True}} if asks_ok else {{"decision": "accept", "reason": "The check supports the claim.",
    "evidence": "make test passed."}}}}))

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

    @unittest.skipIf(
        shutil.which("node", path="/usr/bin:/bin"), "The system path holds Node.js."
    )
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
            self.assertTrue(
                run_record_judge(JudgeAgent("codex", "codex"), "test")["accept"]
            )
            with patch(
                "mem_construct.agents.infrastructure.judge.MACOS_COMMAND_DIRS", ()
            ):
                self.assertTrue(run_record_judge(self.judge, "test")["accept"])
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

    def test_transcript_excerpt_reads_antigravity_and_skips_system_and_thinking(self):
        agy = self.base / "agy.jsonl"
        events = [
            {
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nFix the export.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
            },
            {"type": "SYSTEM_MESSAGE", "content": "Internal system message"},
            {
                "type": "PLANNER_RESPONSE",
                "thinking": "Internal thinking",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "make test"}}
                ],
            },
            {
                "type": "GENERIC",
                "content": "Created At: 2026-12-18T10:00:00Z",
            },
            {
                "type": "GENERIC",
                "content": "Created At: 2026-12-18T10:00:00Z\nCompleted At: 2026-12-18T10:00:01Z\nok",
            },
            {"type": "PLANNER_RESPONSE", "content": "Fixed and tested."},
            {"type": "USER_INPUT", "content": "Thanks!"},
        ]
        agy.write_text("\n".join(json.dumps(e) for e in events))
        text = transcript_excerpt([str(agy)])
        self.assertEqual(
            text.splitlines(),
            [
                "USER: Fix the export.",
                'ASSISTANT: [tool run_command] {"CommandLine": "make test"}',
                "TOOL: [tool result] ok",
                "ASSISTANT: Fixed and tested.",
                "USER: Thanks!",
            ],
        )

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

    def test_record_review_isolates_codex(self) -> None:
        prompt = build_record_judge_prompt(self.s, self.submit_candidate())
        run_record_judge(self.judge, prompt)
        call = json.loads(self.log.read_text())
        args = call["args"]
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertEqual((call["reminder"], call["verdicts"]), ("off", "off"))
        self.assertIn("ASSISTANT: [tool Bash]", call["prompt"])

    def test_combined_assessment_for_both_providers(self) -> None:
        claude = self.base / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(self.log)))
        claude.chmod(0o700)
        response = {
            "review": {
                "decision": "needs_verification",
                "reason": "Ambiguous.",
                "evidence": "Only broad checks passed.",
                "questions": "",
                "missing_evidence": "A boundary test.",
            },
            "comparison": "No matches.",
            "verification": "Check the limit.",
            "proposal": None,
        }
        env = {
            "FAKE_CODEX_ANSWER": json.dumps(response),
            "FAKE_CLAUDE_REPLY": json.dumps(
                {"is_error": False, "structured_output": response}
            ),
        }
        with patch.dict(os.environ, env):
            codex = run_record_assessment(self.judge, "Review.")
            args = json.loads(self.log.read_text())["args"]
            self.assertIn("features.shell_tool=false", args)
            self.assertIn("features.unified_exec=false", args)
            self.assertTrue(codex["review"]["needs_verification"])
            self.assertFalse(codex["review"]["accept"])
            self.assertEqual(
                codex,
                run_record_assessment(JudgeAgent("claude", str(claude)), "Review."),
            )
            args = json.loads(self.log.read_text())["args"]
            self.assertEqual(args[args.index("--tools") + 1], "")
        steps = "Run the resolver test with mixed routing."
        draft = {
            "text": "Use remote routing.",
            "evidence": "The user confirmed this.",
            "example": None,
            "check": [steps],
        }
        with patch.dict(
            os.environ,
            {"FAKE_CODEX_ANSWER": json.dumps({**response, "proposal": draft})},
        ):
            result = run_record_assessment(self.judge, "Review.")
        self.assertEqual(result["review"], codex["review"])
        self.assertIn(steps, result["verification"])
        self.assertEqual(result["proposal"], {**draft, "check": None})
        full = {**response, "proposal": draft, "verification": "v" * 4000}
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": json.dumps(full)}):
            result = run_record_assessment(self.judge, "Review.")
        self.assertEqual(result["verification"], full["verification"])
        self.assertEqual(result["proposal"], {**draft, "check": None})
        for invalid in (
            {"comparison": []},
            {"proposal": {"text": "Missing fields."}},
            {"review": None},
        ):
            with patch.dict(
                os.environ, {"FAKE_CODEX_ANSWER": json.dumps({**response, **invalid})}
            ):
                with self.assertRaises(RuntimeError):
                    run_record_assessment(self.judge, "Review.")

    def test_request_reports_a_failed_or_bad_judge(self):
        with patch.dict(os.environ, {"FAKE_CODEX_FAIL": "1"}):
            with self.assertRaisesRegex(RuntimeError, "status 3: model refused"):
                run_record_judge(self.judge, "test")
        with patch.dict(os.environ, {"FAKE_CODEX_ANSWER": "no"}):
            with self.assertRaisesRegex(RuntimeError, "JSON"):
                run_record_judge(self.judge, "test")
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            run_record_judge(JudgeAgent("codex", str(self.base / "no-codex")), "test")

    def test_claude_judges_without_tools_settings_or_session_files(self):
        claude = self.base / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(self.log)))
        claude.chmod(0o700)
        judge = JudgeAgent("claude", str(claude))

        self.assertTrue(run_record_judge(judge, "test")["accept"])
        call = json.loads(self.log.read_text())
        args = call["args"]
        self.assertEqual(
            json.loads(args[args.index("--json-schema") + 1]), REVIEW_SCHEMA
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
                    run_record_judge(judge, "test")
        with self.assertRaisesRegex(RuntimeError, "Claude did not start.*CLAUDE"):
            run_record_judge(
                JudgeAgent("claude", str(self.base / "no-claude")), "prompt"
            )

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
            (
                {
                    "MEMORY_JUDGE_CODEX_MODEL": "gpt-6",
                    "MEMORY_JUDGE_CLAUDE_MODEL": "opus[1m]",
                    "MEMORY_JUDGE_EFFORT": "low",
                    "MEMORY_JUDGE_PROVIDER": "claude",
                },
                JudgeAgent("claude", "claude", model="opus[1m]", effort="low"),
            ),
            (
                {
                    "MEMORY_JUDGE_CODEX_MODEL": "default",
                    "MEMORY_JUDGE_EFFORT": "default",
                },
                JudgeAgent("codex", "codex"),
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

    def test_a_wrong_model_or_reasoning_level_is_refused(self):
        for key, value in (
            ("MEMORY_JUDGE_CODEX_MODEL", "--sandbox"),
            ("MEMORY_JUDGE_CODEX_MODEL", "two words"),
            ("MEMORY_JUDGE_EFFORT", "huge"),
        ):
            env = {"MEMORY_JUDGE_PROVIDER": "codex", key: value}
            with patch.dict(os.environ, env):
                with self.assertRaisesRegex(ValueError, key):
                    judge_agent_setting()

    def test_a_failed_run_names_the_reason_without_the_warnings(self):
        claude = json.dumps({"is_error": True, "result": "Unknown model."})
        codex = "warning: old flag\nERROR: Not supported.\nERROR: Not supported.\n"
        for stdout, stderr, detail in (
            (claude, "[unrecognized_model]", "Unknown model."),
            ("", codex, "Not supported."),
            ("", " model refused ", "model refused"),
            ("only stdout", "", "only stdout"),
            ("the reason", "warning: old flag", "the reason\nwarning: old flag"),
            ('{"result": ""}', "the reason", '{"result": ""}\nthe reason'),
        ):
            self.assertEqual(failure_detail(stdout, stderr), detail)

    def test_the_judge_gets_the_chosen_model_and_reasoning_level(self):
        claude = self.base / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(self.log)))
        claude.chmod(0o700)
        for provider, command, effort in (
            ("codex", self.codex, ["-c", 'model_reasoning_effort="high"']),
            ("claude", claude, ["--effort", "high"]),
        ):
            with self.subTest(provider):
                run_record_judge(JudgeAgent(provider, str(command)), "test")
                plain = json.loads(self.log.read_text())["args"]
                self.assertNotIn("--model", plain)
                self.assertNotIn(effort[1], plain)
                judge = JudgeAgent(provider, str(command), "some-model", "high")
                run_record_judge(judge, "test")
                args = json.loads(self.log.read_text())["args"]
                start = args.index("--model")
                self.assertEqual(
                    args[start : start + 4], ["--model", "some-model", *effort]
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

    def test_cli_rejects_retired_task_commands(self) -> None:
        for command in ("verdicts", "outcome"):
            result = subprocess.run(
                [sys.executable, "-m", "mem_construct.cli", command],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("invalid choice", result.stderr)
