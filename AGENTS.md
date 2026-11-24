# MemConstruct

Keep project memory scoped to its Git repository. Linked worktrees share the same store.
Keep a memory out of retrieval until a verifier or the user confirms it.

The benchmarks, evaluations, and recorded results are in [memory-harness](https://github.com/okostiuk1992/memory-harness).

## Development

Check the branch and working tree before editing. Preserve existing work.
For a substantial change, trace the affected entry points and their callers before choosing where to edit.
Use the read-only `explorer` role for a bounded investigation when delegation is authorized.
Use the Python version in `.python-version` and the Poetry version specified in `pyproject.toml`.
Run `make setup` to install the locked development environment.
Run `make setup EXTRAS=embeddings` for checks that need the worker.
Run `make lock` after changing dependency requirements. Review and include the resulting `poetry.lock` changes.
After validation, use the read-only `reviewer` role when delegation is authorized.
Confirm each finding against the source. Rerun affected checks after a fix.

## Coding

- Reuse existing configuration, contracts, and helpers. Prefer the standard library before adding a dependency.
- Name constants and configuration fields for the project concept they represent. Trace producers and consumers before changing a field.
- Keep verification and persistence rules in `Store`. Keep CLI, hook, and MCP input validation at their existing boundaries.
- Use one authoritative source for each stored fact. Preserve compatibility with existing SQLite stores, tool payloads, and benchmark reports.
- Keep the `MEMORY_*` setting names. Existing settings files and agent configuration use them.
- Keep the recognition of the `pebbletrail` and 0.1.0 markers in `install.py`, so `install` and `uninstall` can clean up an earlier install.
- Keep the move of `~/.local/state/pebbletrail` and `~/.local/state/project-memory` to `~/.local/state/mem-construct` in `state.py`. Earlier stores depend on it.
- Run only the frozen configuration. `src/mem_construct/frozen-config.json` is the one source of its values. A new freeze in memory-harness changes them.
- Keep SQLite transactions short. Run classifier, model, and external command calls outside write transactions. Make retryable writes idempotent.
- Add type annotations to new interfaces. Validate external data before narrowing its type.
- Keep imports at module scope. Explain a local import when it avoids a cycle or defers an optional dependency.
- Separate logical phases with a blank line. Use a loop when a comprehension hides branching.
- Name a complex predicate when its name explains a project rule. Keep simple checks inline.

## Validation

- Run `make pre-commit` after editing the hook configuration.
- Run `make typecheck` to check the package types.
- Run `make test` for code changes. Use `make docker-test` for the Linux environment.
- Exercise changed behavior through its normal entry point. Use raw inputs when testing CLI, hook, or MCP parsing.
- For changed persistence or state transitions, cover relevant older stores, retries, partial failures, and project isolation.
- Keep new checks reachable through an existing Make target or a documented evaluation command.
- For retrieval, classifier, or policy changes, run `make live-deliveries` and `make screen-built` in memory-harness before and after the change.
- Diagnose failures and rerun the original check after a fix. Report baseline failures and checks that could not run.

## Writing

Use ASD-STE100 guidance for technical English. On this Mac, read `~/.codex/skills/asd-ste100/SKILL.md` before writing.
Use active voice, complete sentences, and one instruction per sentence.
Limit procedural sentences to 20 words and descriptive sentences to 25 words when meaning permits.
Keep temporary investigation notes and transcripts out of Git.
