# Development loop

Follow this procedure for review after validation passes. The [AGENTS.md](../../AGENTS.md) rules take precedence.

## Reviewer review

If you have permission to delegate, use the read-only `reviewer` role.
Without that permission, report review as not run.
The Claude Code `reviewer` has no shell.
For this reviewer, include the full diff against the comparison baseline in the invocation message.
Also include the list of untracked files and the validation results.
Run the focused checks that the reviewer instructions require, and include their results.
Ask the reviewer to confirm that it read each input.
Run at most three `reviewer` passes for each change request. Count every invocation, including failed ones.
Classify each finding as `confirmed`, `rejected`, or `requires-human`.
Confirm each finding against the source. Fix only confirmed findings. Rerun affected checks after a fix.
Report `requires-human` findings to the user.
The `reviewer` loop stops successfully when a complete pass covers the latest fixes and finds no confirmed issues.
A `reviewer` pass is complete only when the reviewer confirms that it read all its input.
After the third pass, report remaining findings and review gaps.

## Cross-model review

If you have permission to delegate and the `reviewer` loop stops successfully, run a cross-model review loop:

- For work done in Claude, run local Codex Sol 6.2 at `xhigh` effort.
- For work done in Codex, run local Claude Opus 5.5 at `high` effort in plan mode.

Each pass reviews the full change: branch commits, staged and unstaged edits, and untracked files.
The agreed scope is the set of paths that the change request covers.
Replace `<paths>` with the quoted paths in the agreed scope.
Run each command in one shell invocation from the repository.
A failed setup or a failed pipeline is a failed pass.
An empty diff is a failed pass, unless the change contains only untracked files.
A pass without confirmation that the reviewer read all its input is a failed pass.

```bash
set -o pipefail; base=$(git merge-base origin/main HEAD) && git diff "$base" -- <paths> | codex exec --ephemeral --disable hooks -c mcp_servers.mem-construct.enabled=false -s read-only -m gpt-6.2-sol -c model_reasoning_effort=xhigh "$prompt"
```

```bash
set -o pipefail; base=$(git merge-base origin/main HEAD) && git diff "$base" -- <paths> | claude -p "$prompt" --no-session-persistence --settings '{"disableAllHooks":true}' --model claude-opus-5-5 --effort high --permission-mode plan --tools "Read,Grep,Glob" --strict-mcp-config
```

Keep the prompt immediately after `-p`. Both commands disable unmanaged hooks and the memory MCP server, which can write state.
The prompt states the agreed scope and lists new untracked files for the reviewer to read.
It asks the reviewer to confirm that it read the diff and each listed file.
It asks for one read-only pass without file changes, state changes, or delegation.
It asks for a review of correctness, regressions, and project-rule violations.
It asks for each finding with an ID, severity, file:line evidence, impact, and the smallest safe fix.
On later passes, include the previous findings and their dispositions.

Triage cross-model findings the same way as `reviewer` findings. Keep the workspace unchanged while a pass runs.
The cross-model loop has its own counter of at most three passes per change request.
Count every invocation, including failed ones.
The next cross-model pass reviews fixes made after a cross-model pass. These fixes need no further `reviewer` pass.
Report fixes made after the third cross-model pass as lacking review.
Claim successful review only after a clean final cross-model pass or a permitted cross-model skip.

Report cross-model review as skipped only when the CLI is not installed or not authenticated on the first attempt.
Report any other failed pass as incomplete. A failed pass ends the loop.
Triage any findings that the failed pass returned. Report fixes since the last completed pass as lacking review.
Do not retry with another model.

## Learn from issues

When existing checks miss a confirmed bug, confirmed review finding, or repeated failure, add an automatic check.
Prefer, in order, a Ruff rule, a mypy type constraint, a regression test, or a check in `tests/test_architecture.py`.
Add the check in the same change when it is in scope. Add it with the fix, before validation and the next review pass.
Confirm that the check fails without the fix.
If the check is out of scope, report it as a follow-up with the proposed check.
If no automatic check is feasible, report why. Skip one-off typos.

## Report

Report both pass counts, findings, triage, added automatic checks, and remaining review gaps.
