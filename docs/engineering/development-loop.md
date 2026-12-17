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

If you have permission to delegate, start this loop after the `reviewer` loop succeeds.
For a separate review request, report findings against the requested commits. Distinguish that assessment from approval to release.

- For work done in Claude, run local Codex Astra 6.3 at `high` effort.
- For work done in Codex, run local Claude Opus 5.5 at `xhigh` effort.

### Select the changes

Use commit IDs and read-only Git access for external review. Keep the full patch out of the prompt and standard input.
The external model processes the source it reads. Commit IDs alone give it no access to the code.
Check the applicable transfer permissions before you start.

1. Select the agreed base and tip for each repository. Use the range that the user specifies.
2. Resolve both IDs with `git rev-parse --verify "<ref>^{commit}"`. Check ancestry with `git merge-base --is-ancestor <base> <tip>`.
3. Check `git log --oneline <base>..<tip>` and `git diff --name-status <base> <tip>` locally.
4. Inspect the changes for unrelated work and sensitive data. Limit access to the agreed files and necessary source context.
5. Check `git status --short --untracked-files=all` for changes outside the commits.
6. For a review of specific commits, exclude working tree changes. Report any in-scope changes outside the range.
7. For a full change review, include staged, unstaged and untracked changes in scope through an authorized read-only snapshot.
   If a snapshot is unavailable, report incomplete coverage. Never commit, push or upload a patch to obtain coverage.

### Limit access

Run the reviewer in an empty temporary directory. Disable hooks, session persistence, delegation and unrelated integrations.
For Claude, use `--restricted --tools "" --permission-mode dontAsk --strict-mcp-config`.
Use `--settings '{"disableAllHooks":true}' --no-session-persistence`.

Supply only a scoped read-only Git adapter through `--mcp-config`. Allow only its change and source readers through `--allowedTools`.
Keep the review prompt immediately after `-p`.
For Codex, use `--ephemeral --disable hooks -s read-only`. Disable the memory server and other unrelated tools.
Enforce the same repository and file limits for both reviewers.

- Bind each approved range to its local repository and resolved IDs before the review.
- Restrict change reads to `git --literal-pathspecs diff --no-ext-diff --no-textconv <base> <tip> -- <approved-paths>`.
- Restrict context reads to approved paths and line ranges at the pinned revisions.
- Check the requested range and paths before each read. Reject arbitrary commands, filesystem access and writes.
- Test one allowed read and one denied read before review. If scoped access fails, report the gap.

### Check coverage

Give the reviewer each project name, commit range, scope, validation results and any authorized snapshot identifiers.
Request one read-only pass for correctness, regressions and project-rule violations. For linked projects, include both sides of the contract.
Require confirmation that the reviewer read every change in every range, including all pages and authorized additions.
An empty change set, failed setup, missing input or unconfirmed coverage makes the pass incomplete.
Request an ID, severity, project, file and line, impact and smallest safe fix for each finding.
On later passes, include previous findings and dispositions. Refresh the tip for any fixes that belong to the review.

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
