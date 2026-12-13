# MemConstruct

Keep project memory scoped to its Git repository. Linked worktrees share the same store.
Keep a memory out of retrieval until a verifier or the user confirms it.

The benchmarks, evaluations, and recorded results are in [memory-harness](https://github.com/okostiuk1992/memory-harness).

## Development

Check the branch and working tree before editing. Preserve existing work.
For a substantial change, trace the affected entry points and their callers before choosing where to edit.
Use the read-only `explorer` role for a bounded investigation when delegation is authorized.
Codex loads `explorer` from `.codex/agents/explorer.toml`. Claude Code loads it from `.claude/agents/explorer.md`.
Use the Python version in `.python-version` and the Poetry version specified in `pyproject.toml`.
Run `make setup` to install the locked development environment.
Run `make setup EXTRAS=embeddings` for checks that need the worker.
Run `make lock` after changing dependency requirements. Review and include the resulting `poetry.lock` changes.
Keep each change single-purpose. Do not mix a behavior change and a refactor in one commit.
After validation, follow the [development loop](docs/engineering/development-loop.md) for review.
Codex loads `reviewer` from `.codex/agents/reviewer.toml`. Claude Code loads it from `.claude/agents/reviewer.md`.
After the `reviewer` loop stops successfully, follow [cross-model review](docs/engineering/development-loop.md#cross-model-review).
Follow [learn from issues](docs/engineering/development-loop.md#learn-from-issues).

## Architecture

`tests/test_architecture.py` checks each architecture rule that a test can check.

Bounded contexts in `src/mem_construct`:

- `memory`: records, their verification, retrieval, the recall policy, and task history. This is the core domain.
- `classification`: the domain catalog, the labels of a task, and alias rules.
- `embedding`: the vectors of records and queries, and the embedding worker.
- `workspace`: the repository of a store, the store folder, and the settings.
- `agents`: the prompt and stop hooks, the MCP server, the agent configuration files, and the Codex runner.
- `ui`: the local web UI that reviews the stores on this machine.

Layers and structure:

- `<context>/domain`: rules without I/O. Use only the standard library and other domain modules.
  Domain code can use `json` and `hashlib` to compute shared record IDs in memory.
- `<context>/application`: use cases. They apply domain rules and own transactions.
- `<context>/infrastructure`: adapters to SQLite, Git, files, settings, and the embedding worker.
- `<context>/interface`: adapters that parse input from people, agents, and hosts, and format output.
- `shared`: technical helpers without a project rule. Do not put a feature here.
- `cli.py`: the composition root. It can import every context.
- `codex.py`: the old path of `agents/interface/codex.py`. memory-harness imports it. Do not add code to it.

Create a layer folder only when it holds a module.
A `__init__.py` file holds only a docstring.

Dependency rules:

- Domain code imports only domain code of any context.
- Application code does not import interface code.
- Infrastructure code does not import application or interface code.
- Context and shared code do not import a composition root.
- Domain and application code do not read the process environment. They get `MEMORY_*` settings from `workspace/infrastructure/settings.py`.
- Run SQL on a store only in the `Store` modules and `memory/infrastructure/database.py`. Add a `Store` method when another module needs stored data.
- Only the `worker` function in `embedding/infrastructure/worker.py` imports `torch` and `transformers`.
- Application code can call an infrastructure function directly. Add a port only when a second adapter or a test double needs it.
- A dependency across contexts follows the same layer direction. Prefer a change in one context. Explain a change across contexts before you make it.

Use cases and boundaries:

- Keep verification and persistence rules in `Store`. Put record rules that need no store in `memory/domain/records.py`.
- `Store` is the application service and the SQLite repository of the memory context. Keep its schema in `memory/infrastructure/database.py`.
- `Store` in `memory/application/store.py` holds retrieval. It extends a chain of part classes in `memory/application/store_*.py`, one module for each purpose.
  `store_connection` < `store_catalog` < `store_tasks` < `store_records` < `store_sharing` < `store_reports` < `store_summaries` < `store_evidence` < `store`.
  A part calls only methods of its own part and of the parts below it. Put a new method in the part of its purpose.
- Give each `Store` method one application goal. A query does not change state. A command changes state and can return its result.
- Name a new operation with a verb and its subject. Do not add generic `*Service`, `*Manager`, or `*Helper` classes.
- Keep interface handlers thin. A handler validates input, calls the application, and formats the result. It holds no SQL or business rule.
- Give each CLI command one handler in `cli.py`. Register the handler in `DIRECT_COMMANDS` or `STORE_COMMANDS`.
- Keep CLI, hook, MCP, and HTTP input validation at their existing boundaries.
- Validate external data where it enters. This includes hook payloads, MCP arguments, HTTP bodies, settings files, catalogs, transcripts, and worker replies.
- Trust the values that `Store` returns. Do not repeat their shape checks in an adapter.
- Keep each guard that has a concrete purpose. Trace its producer and consumers before you remove it.
- Do not add a fallback that hides a failure. Catch only the exceptions that a boundary reports, and report them.
- Keep `mem_construct.cli` as the module that hooks and MCP entries run. Installed agent files name it.
- memory-harness imports the context modules directly. Update its imports in the same change when you move or rename a module.
- When you change a context, a layer, or a dependency rule, update this section and `tests/test_architecture.py` in the same change.

## Coding

- Reuse existing configuration, contracts, and helpers. Prefer the standard library before adding a dependency.
- Name constants and configuration fields for the project concept they represent. Trace producers and consumers before changing a field.
- Use one authoritative source for each stored fact. Preserve compatibility with existing SQLite stores, tool payloads, and benchmark reports.
- Keep the `MEMORY_*` setting names. Existing settings files and agent configuration use them.
- Run only the frozen configuration. `src/mem_construct/frozen-config.json` is the one source of its values. A new freeze in memory-harness changes them.
- Keep SQLite transactions short. Run classifier, model, and external command calls outside write transactions. Make retryable writes idempotent.
- Annotate the parameters and the return type of each function and method. `make typecheck` refuses a function without them.
- Annotations let mypy and the IDE check each call against its signature. Validate external data before narrowing its type.
- Use a `TypedDict` or a dataclass for a structured result that crosses a module boundary.
- Write small functions with one purpose. Split a function when it has more than one reason to change, not only because it is long.
- Use early returns for exclusive cases. Keep the main path at the lowest indentation level.
- Prefer clear local duplication to a generic abstraction. Extract a helper when two callers apply the same rule.
- Name a limit or a repeated literal as a module constant. Keep one definition for each constant.
- Keep imports at module scope. Explain a local import when it avoids a cycle or defers an optional dependency.
- Separate the logical phases of a long function with one blank line, as PEP 8 recommends. Phases include input checks, reads, computation, writes, and the result.
- Use blank lines sparingly. Do not split a short function or tightly coupled lines. Do not put a blank line after a line that ends with a colon.
- Use a loop when a comprehension hides branching.
- Name a predicate when a guard combines more than two conditions or when its name explains a project rule.
  Keep simple checks inline. Preserve short-circuit evaluation and type narrowing.
- Remove code and names in the change that makes them unused.

## Validation

- Run `make pre-commit` after editing the hook configuration.
- Run `make typecheck` to check the package types.
- Run `make test` for code changes. Use `make docker-test` for the Linux environment.
- Add an architecture check to `tests/test_architecture.py` when a new layer rule can be checked.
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
