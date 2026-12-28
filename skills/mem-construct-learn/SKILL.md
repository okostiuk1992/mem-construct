---
name: mem-construct-learn
description: Submit a reusable project fact, business rule, or failure cause to MemConstruct for review. Use this skill when the user requests learning or a hook requests evidence.
---

# Submit project knowledge for review

Use the target Git repository and its local MemConstruct store.
Submit only a new, reusable claim that concrete evidence supports.
Skip routine changes, known rules, and speculation. Exclude credentials, private transcripts, and unrelated personal data.

For a store from before 0.4.0, confirm a backup before first access with 0.4.0 or later.
Migration permanently deletes task verdict data. Follow the [upgrade instructions](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#upgrade-to-040).

## Prepare one candidate

- State the claim in `text`. In `evidence`, identify the relevant test or file and the observed result.
- State the condition in `applies_when` and any verified exceptions in `exceptions`. Include `rationale` only when evidence explains the reason.
- Start `text` with one short sentence that states the rule. The review shows this sentence as the title.
  Put details in later sentences. Put file names and code names in backticks.
  Name a file path in the claim only if the claim depends on that file. A later review flags the memory when the file is missing.
- Keep the claim concise. Include only details that change how the agent applies it.
- Choose `fact` for project behavior or `pitfall` for a demonstrated failure cause.
- For a business rule, choose `rule`. Include one concrete input and expected result in `example`.
- Prefer a boundary case that distinguishes the correct result from a plausible mistake.
- If the claim depends on specific code or configuration, copy up to five whole lines into `source_lines`.
  Choose a line that must change when the claim becomes wrong. Give each `path` from the repository root.
- If the claim corrects or replaces earlier memories or drafts, list each ID and the reason in `replaces`.
  Do not write these IDs in the claim. The earlier memories stay unchanged until the approval of the new one. Only the user retires active memories.
  In 0.7.0 and later, MemConstruct refuses a claim whose text says that it replaces a memory that `replaces` does not list.
  Remove the ID from the text and list the memory in `replaces`.
- If a test proves the claim, propose its exact command. Use individual arguments without shell operators.
  Use repository-relative paths and `PATH` executables instead of absolute, worktree, or version-manager paths such as `.nvm/`.

## Submit through one interface

Reuse the task ID from the prompt hook or a previous CLI lookup.
With the project's `mem-construct` MCP server, call `submit` with `task`, `text`, `evidence`, and `kind`.
Include `example` for a rule. Pass a proposed test as an argument list in `check`.
Omit `scopes` to use the task domains. In 0.6.0 and later, MemConstruct strips background domains automatically when paired with a foreground domain. If the task lacks a domain, MemConstruct checks the claim and then the example.
MemConstruct 0.5.0 adds `applies_when`, `exceptions` and `rationale` to MCP submission. Its CLI accepts `--applies-when`, `--exceptions`, and `--rationale`. MemConstruct 0.6.0 adds `source_lines` and `replaces` to MCP submission, and `--line PATH TEXT` and `--replaces ID REASON` to the CLI.
With clients before 0.5.0, include the conditions and exceptions in the claim. With clients before 0.6.0, name the source file and the replaced memory in the evidence.
Keep the reason in the evidence.

For CLI access, run `memc` in the target repository.
Only start a task when no current task ID exists. Use a unique ID. Replace the sample task description with a sanitized description of the current task.

```sh
task=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
memc start "$task" 'Check refund rounding' && printf '%s\n' "$task"
```

Replace `TASK_ID` with the printed ID or the existing task ID, even in a new shell.
Replace the sample claim, evidence, example, and command with actual project data.
Omit `--check-command` if no test proves the claim.

```sh
task='TASK_ID'
memc submit "$task" 'Refunds round down to whole cents.' \
  'The boundary test returned 17 cents for 17.9 cents.' \
  --kind rule --example '17.9 cents yields 17 cents.' \
  --check-command 'python3 -m unittest tests.test_refund_boundary'
```

If neither interface works, report the failure.
If the CLI is missing, suggest `uv tool install mem-construct` or `pipx install mem-construct` from PyPI.
Do not install software without authorization. See the [installation guide](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#quick-install).
Report the returned `id`, `status`, and any `possible_duplicate`.
A candidate stays outside recall until the user, a verifier, or an automatic check confirms it.
In 0.6.0 and later, a standard test command in `check` can run without a question after the agent stops.
If it passes, it can approve a fact or pitfall. Business rules, conflicts and possible duplicates wait for the user.
Propose only a safe, focused test. The user can set `MEMORY_AUTO_APPROVE` to `off` to stop automatic approval.
Keep manual verification instructions in the evidence. Never pass them as an executable check.
Do not confirm your own candidate. For a candidate that waits, the user can inspect the proposed command in `memc review` before running it.

For optional assistance in 0.5.0 and later, guide the reviewer to **Get a second opinion** in the UI. Older versions show **Ask Codex** or **Ask Claude**.
Ask the reviewer to check the exact request for sensitive information before selecting **Send request**. Repository excerpts and local notes are optional.
A generated test runs with user permissions. Execution, committing and pushing each require a separate decision.
A passing generated test supplies evidence. The reviewer must still verify the candidate.

## Answer a hook request

These requests need 0.6.0 or later. Skip a request if its tool is unavailable.

- If a hook asks for a memory decision and nothing qualifies, call `skip_memory(task, reason)` or run `memc skip-memory TASK REASON`. Give a specific reason without sensitive data.
- If a hook asks for the domain of a new module, call `suggest_module_domain` with `task`, `module` and `reason`.
  Also give exactly one of `domain`, `new_domain` (`id`, `name`, `description`) or `shared=true`.
  If another existing domain is close, set `also_considered` to its `domain` ID and the `reason` why it fits less well.
  With the status `placed`, include the catalog change in the commit of the module. With `pending`, the user decides. With `covered`, do nothing.
