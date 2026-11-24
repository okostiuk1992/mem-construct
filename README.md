# Project memory for Codex

The harness stores verified project knowledge across tasks. It classifies each task with keyword rules and, optionally, the local Laya model. It retrieves records with SQLite full-text search and a policy adapted from MemCon. [Related work](docs/related-work.md) describes which parts of the published methods the harness uses. Each Git repository has one store outside its worktree. Linked worktrees share the store.

## Install

Use Python 3.15.2 from `.python-version` and Poetry 2.5.1. The interpreter must support SQLite FTS5 and load SQLite extensions. On macOS, use Homebrew Python. The python.org and pyenv builds cannot load SQLite extensions, so the sqlite-vec index fails there.
If Poetry is absent, install it with `pipx install 'poetry==2.5.1'`.
Run these commands from this package directory.

```sh
brew install python@3.15
make setup
make test
```

`make setup` selects Homebrew `python@3.15` first, then pyenv, then `python3`. It stops if the interpreter cannot load SQLite extensions. To use another interpreter, pass the path to its Python 3.15.2 executable as `PYTHON`.
Poetry installs dependencies from `poetry.lock` in `.venv`.
To install the optional Laya classifier and run its worker, use these commands.

```sh
make setup EXTRAS=laya
poetry run project-memory download-model .model
poetry run project-memory worker .model
```

`download-model` writes the pinned Laya checkpoint to `.model`. It also puts the pinned embedder, `sentence-transformers/all-MiniLM-L6-v2`, in the local Hugging Face cache. The worker needs the embedder for hybrid retrieval, and it does not download files. Keep the worker running while Codex uses memory. The worker loads the pinned checkpoint into memory. It serves local requests through a private Unix socket. Model inference works offline after download. If the worker is unavailable, the harness uses local rules.

Activate `.venv/bin/activate` from this package directory in another terminal. In the target Git repository, run the following commands.

```sh
project-memory install
project-memory doctor
```

Open a new Codex session. Use `/hooks` to review and trust the project memory hook. Codex also requires project trust for project MCP configuration. The installer merges its entries into the project configuration. A second install replaces its entries where they are and keeps the order of the other entries. These files hold the path of the harness Python, so Git must not commit them. The installer adds them to `info/exclude` in the shared Git directory. This file applies to every worktree, and Git never commits it. Use `--no-git-exclude` to skip this step. `uninstall` removes the entries of the agents that it removes. The install result and `doctor` list in `not_ignored` each agent file that Git does not ignore. A tracked file stays in this list, because an exclude entry has no effect on it. Run `project-memory uninstall` to remove the integration.

### Repository settings and worktrees

Linked worktrees share one store, but Codex reads `.codex/` in each worktree. Use `--all-worktrees` to install into every worktree of the repository.

```sh
project-memory catalog-draft > ~/memory/platform-domains.json
project-memory install --all-worktrees --profile guarded --catalog ~/memory/platform-domains.json
project-memory doctor
```

`catalog-draft` prints one domain for each Python module that Git tracks. A module in a subpackage gets the subpackage as its parent domain. The draft leaves out tests, migrations, and private modules. Add descriptions and aliases in the words that your tasks use before you install the catalog. The `source` field is a note, and the classifier does not read it. A draft works when each module holds one business area. When a few large modules hold many areas, use the draft only as a list of module names. Write business domains yourself, and keep each module name as an alias of its domain.

Check the catalog after each change:

```sh
project-memory catalog-check --prompt "Fix the refund rounding."
```

The report names each ID, name, or alias that also labels another domain. A child alias can contain the words of its parent. The rules then keep the parent only when the prompt names it with other words. A child alias that is part of a parent name takes the prompts of the parent, so the report names it. The report gives the domains of each `--prompt`. It also labels the first prompt of the recent tasks in the store, 50 by default, and lists the prompts that matched no domain. Those prompts show the words that your aliases miss.

Mark a domain with `"background": true` when it is a data-model noun or a technical layer that most tasks mention, for example users, orgs, api, or database. A background domain labels a task only when no other domain matches. For example, "Add an endpoint for the quota of a cluster user" gets only `quotas`. Without background domains, it gets users, clusters, quotas, and api, and the first lookup must cover four domains. A task that names only background domains still gets them. A module name in the prompt then also counts. An alias of a domain can contain the name of a background domain, because the rules then drop the background domain.

The report also checks the modules of the project. `uncovered_modules` lists the tracked modules that no domain ID, name, or alias names. Add the module name as an alias of its domain. A large module can hold the rules of many domains. List such a module or package in the top-level `shared_modules` array of the catalog, and the report leaves it out. A module is also covered when a domain names its package folder. The report compares names without case. It treats each alias in snake_case as a module name. `stale_module_aliases` lists each such alias that names no tracked module or folder, for example after a rename. `stale_shared_modules` does the same for `shared_modules`. Run `catalog-check` after you add, rename, or remove a module.

A committed `.memory/domains.json` is the best home for a catalog, because the team reviews it and every worktree gets it. If `MEMORY_CATALOG` points to another file while the repository tracks `.memory/domains.json`, `install` and `doctor` report a warning. Run `install --profile PROFILE --no-catalog` to use the tracked file. The install result and `doctor` show the full `project-memory` command in `command`. Use it when the command is not on your `PATH`.

`--profile` writes `settings.json` in the store folder, next to `store.sqlite3`. The hook, the MCP server, and the CLI read this file in every worktree, including worktrees that you add later. A variable in the process environment overrides the file. The MCP server reads the file when it starts, so start a new Codex session after you change the settings. `doctor` shows each setting, its source, and each file value that an environment variable hides.

| Profile | Settings |
|---|---|
| `default` | None. The package defaults apply. |
| `guarded` | `MEMORY_CLASSIFIER=rules-modules`, `MEMORY_RETRIEVAL=hybrid`, `MEMORY_VECTOR_GUARD=on`, `MEMORY_DOMAIN_PROPOSALS=on` |

`--catalog` saves the absolute path of the catalog as `MEMORY_CATALOG`. A relative path on the command line starts at the current folder. A later `install --profile` keeps the saved catalog path and `MEMORY_SOCKET`. Use `--no-catalog` to remove the saved catalog path. Before it writes, the installer checks the catalog. For the `guarded` profile, it also checks that sqlite-vec loads and that the worker answers an embed request. If a check fails, or one worktree has a conflict, the installer changes no file. If a write fails, the installer restores the files that it changed. `uninstall` removes the hook and MCP entries and keeps the settings file. It creates no file in a worktree without the integration. It removes a file that holds nothing after the removal. A new worktree has no integration until you run `install` in it. `doctor` lists the worktrees without one. It also reports a settings file that it cannot read. It runs the same checks as the installer and lists each problem.

### Command link and reminders

```sh
project-memory install --link-command --git-hooks
```

`--link-command` adds the link `~/.local/bin/project-memory` to the command of this installation. Most shells have this folder on the `PATH`. The result reports `on_path`. The installer refuses to replace a file, or a link to another installation. `uninstall --link-command` removes only the link to this installation. Later, `doctor` reports `command_on_path`: whether `project-memory` on your `PATH` runs the same installation as the hooks. If it does not, `command_hint` tells you what to do. For example, it names another installation that takes the name, or a missing `PATH` folder.

`--git-hooks` adds `post-merge` and `post-checkout` hooks to the shared Git hooks folder, so every worktree gets them. After a pull or a branch change, a hook runs `project-memory remind`. That command prints one line only when something waits for you:

```text
project-memory: 3 candidates to review (project-memory review); 1 alias proposals (project-memory aliases list)
```

The line can also name modules without a domain, catalog entries for removed modules, and saved checks that ran 20 or more commits ago. `remind` reads the store and the catalog. It never runs a check, because a check can be slow or need services. It creates no store when the repository has none. A hook never makes the Git command fail. The installer refuses to replace a hook that it did not write. It also refuses when `core.hooksPath` points outside the Git folder of the repository. Such a folder holds team files or hooks of other repositories. `uninstall --git-hooks` removes the hooks.

### Maintain the catalog

Do these steps when a reminder names them, or when you change modules:

1. For candidates to review, run `project-memory review`.
2. For alias proposals, run `project-memory aliases list`. Accept or reject each proposal.
3. For modules without a domain, or catalog entries for removed modules, run `project-memory catalog-check`. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
4. After you edit the catalog, run `project-memory catalog-check --prompt "..."` with the words of a typical task. Read `overlaps` and the domains of each prompt.
5. Commit the catalog changes through a pull request.

### Domain aliases from tasks

The keyword rules label a task with a domain when the prompt contains all words of the domain name or of one of its aliases. A draft catalog has no aliases. With `MEMORY_DOMAIN_PROPOSALS=on`, the prompt hook adds a request when no domain matched. The request lists the domain IDs. It asks the agent to call the MCP tool `propose_aliases` with 1 to 3 phrases from the prompt, if the work belongs to a domain. A proposal changes no retrieval until you accept it.

```sh
project-memory aliases list
project-memory aliases accept 3 5
project-memory aliases reject 4
```

`accept` adds the alias to the catalog that is in effect. A catalog in the repository changes in the current worktree only, so commit it to share the alias. `doctor` shows the number of pending proposals in `pending_aliases`. The store keeps the lowercase words of each phrase. It skips a phrase of generic words and a phrase that the domain already has. It also skips a phrase that overlaps the name or an alias of another domain. Such a phrase would make the keyword rules label two domains. Set `MEMORY_DOMAIN_PROPOSALS` through the profile, not only in the shell. The MCP server reads the settings file when it starts, and it adds the `propose_aliases` tool only when the setting is on. A new setting changes the Codex MCP entry, so run `install` again after you update the harness. Aliases from commit subjects and class names gave many wrong terms on a real repository, so the harness does not generate them.

### Claude Code

Use `--agent claude` for Claude Code, or `--agent all` for Claude Code and Codex. The default of `install` is `codex`. The default of `uninstall` is `all`, because removal changes only the entries that the installer owns.

```sh
project-memory install --all-worktrees --agent all --profile guarded --catalog ~/memory/platform-domains.json
```

For Claude Code, the installer writes two files in each worktree:

- The prompt hook goes into `.claude/settings.local.json`, the personal settings file.
- The MCP server goes into `.mcp.json`.

The installer keeps the other entries in both files. It owns only the `project_memory` server entry that has its `PROJECT_MEMORY_INSTALL` marker. It refuses to replace a different `project_memory` entry, and `uninstall` keeps that entry. The server entry passes `MEMORY_STATE` to the server, and an empty value selects the default store. Both entries hold the path of the harness Python. If your team commits `.mcp.json`, keep the `project_memory` entry out of your commits.

Claude Code reloads the hook when the settings file changes. It asks you to approve the `project_memory` server from `.mcp.json` in the next interactive session. The installer does not approve the server for you. The hook takes the task ID from `session_id` and the turn from `prompt_id`. Claude Code sends the shell folder as `cwd`, so the hook selects the store from `CLAUDE_PROJECT_DIR`, the folder where the session started. `doctor` shows the Codex and the Claude Code state of each worktree. An agent counts as installed when a new install would change nothing. The `outcome` command reads token costs only from Codex transcripts. For a Claude Code task, give `--uncached-input-tokens`.

The prompt hook recalls records automatically. Codex can call the local MCP tools `recall`, `submit`, and `inspect`. A new chat starts a new task by default. Further prompts in the same chat reuse its task ID. A caller can set `MEMORY_TASK` to group prompts explicitly. The headless runner passes the same context directly through the local Codex CLI.

## Project notes

`project-memory notes` prints short notes about recent work in a Git repository. It reads the first-parent history before `HEAD`. It prefers the latest commits that change a file that the task names, and fills with the latest commits. It groups the commit titles by top-level folder, newest first, within 2,048 bytes. It writes nothing and needs no store.

```sh
project-memory notes --task "Fix the rounding in billing.py"
```

To use the notes in any repository, install the command once for your user. The command needs Python 3.11 or later. The notes and the skill do not need SQLite extensions.

```sh
uv tool install "git+ssh://git@github.com/okostiuk1992/memory-harness.git"
```

`pipx install` accepts the same address.

The package holds two skills for Codex and Claude Code:

- `project-notes` tells the agent to run `project-memory notes` at the start of a coding task.
- `project-commits` tells the agent to write commit messages that `@commitlint/config-conventional` accepts, such as `fix(billing): round invoice totals to cents`. The summary names the behavior, rule, or value. The body uses ASD-STE100 sentences. The rules of a repository, such as a commitlint configuration or `AGENTS.md`, come first.

Commit titles in this format make the notes useful, because the notes show the commit titles. Install the skills for your user, or for one repository.

```sh
project-memory skill install --global
project-memory skill install --project
```

| Option | Codex | Claude Code |
|---|---|---|
| `--global` | `$CODEX_HOME/skills/<skill>`, default `~/.codex` | `~/.claude/skills/<skill>` |
| `--project` | `<repository>/.agents/skills/<skill>` | `<repository>/.claude/skills/<skill>` |

`--project` is the default. Use `--agent codex` or `--agent claude` for one agent, and `--skill project-notes` or `--skill project-commits` for one skill. `project-memory skill uninstall` removes the skills. The installer does not replace or remove a skill file that differs from the packaged one. It checks all files before it writes, so a refusal changes nothing. Use `--force` to replace or remove a changed file.

Phase 9 of the [plan](docs/claude-code-plan.md) measures whether the notes help Codex. Until that phase ends, treat the skill as an experiment.

## Verify and correct knowledge

A candidate stays outside recall until a project verifier or user confirms its claim. Select the check that proves the specific claim. For example, these commands verify memory 4 and record the task outcome separately.

```sh
project-memory list
project-memory check 4 -- python -m unittest tests.test_refunds
project-memory outcome settlement pass 'All settlement acceptance checks passed.'
```

```sh
project-memory recheck
project-memory stats
```

The `check` command stores its command when the check passes. The `recheck` command runs the stored command again for each active record, or for the IDs that you supply. It runs in the repository root and writes command output to standard error. It prints one JSON result per record and exits with status 1 when a check fails. A failed recheck does not change the record. Forget or replace the record after you review the failure. Run `recheck` after a contract change or before a release. Each stored command runs with your permissions, so review it with `inspect` first.

The `stats` command shows the judged tasks that received each record before their verdict. It reports passed, failed, and unjudged tasks for each record. A record with a low pass rate can be out of date or out of scope. These counts show association only. They do not prove that a record caused an outcome.

The `report` command summarizes the use of the store from its first task. Run it during a pilot to monitor use and review quality:

```sh
project-memory report
```

| Section | Contents |
|---|---|
| `tasks` | Tasks, tasks and prompts from the hook, tasks without a domain, and tasks for each domain. |
| `retrieval` | Hook lookups, hook lookups that delivered a record, agent searches, tasks with more than one agent search, and active records that no lookup delivered. |
| `records` | Records for each status, accepted and rejected candidates, the acceptance rate, and active records with a stored check. |
| `outcomes` | Tasks with a recorded verdict, and the tasks that passed or failed. |
| `aliases` | Alias proposals for each status. |

An accepted record has a proof. A rejected record is a candidate that you forgot, for example with `r` in `review`. The store keeps no time of each event, so the counts are totals. Save each report and compare it with the previous report. Agents do not record verdicts. Without `outcome`, the `outcomes` section stays at zero.

Use `verify ID 'evidence'` for an explicit user verdict. Add `--replaces OLD_ID` to supersede an older record. Use `scope ID DOMAIN_ID` to correct its scope. The CLI also supports `pin`, `unpin`, `forget`, `restore`, and `trace`. Forgetting removes a record from retrieval and preserves its audit history. Completion of a Codex turn alone earns no reward.

Use `review` to decide on the candidates one by one:

```sh
project-memory review
```

For each candidate, `review` shows the claim, the evidence, the proposed example, and the proposed check. Press `c` to run the proposed check. If the check passes, the record becomes active and the harness keeps the check for `recheck`. Press `a` to accept the record with your own proof. Press `e` to change the example, `d` to change the domains, `r` to reject the record, `s` to skip it, or `q` to stop. A business rule becomes active only with an example that you accept.

An agent proposes a check with the `check` argument of the MCP tool `submit`, as an argument list. The CLI takes `submit --check-command`. The harness stores the command and runs it only when you press `c` in `review`. It runs without a shell, in the worktree root. The store refuses a check with a control character. `review` shows each other control character of the agent text as an escape sequence. If another process decides on a record while `review` waits, `review` changes nothing on that record.

Submit a verified failure cause with `--kind pitfall`. For example, a fresh checkout can leave a helper function unchanged that the task must also update. A pitfall needs verification before recall, the same as other records.

Submit business rules with `--kind rule`. An agent can propose an input and expected result with `--example`. A verifier must confirm the example before Codex can retrieve the rule. Review the proposed example with `inspect ID`. Supply the example that the verifier actually checked.

```sh
project-memory check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary
```

Search matches the verified claim and its confirmed example. An exact reference in a confirmed example takes priority over general wording and inferred scope. The reference must contain a letter and a digit and have at least four characters. Matching ignores letter case and preserves embedded hyphens and underscores. Repeated copies of the same evidence occupy one retrieval slot. Distinct confirmed examples remain eligible. Fixed retrieval returns up to two records. The harness indexes existing verified examples when it next opens the store. If you correct an example, the next search uses the correction.

If Codex retries a prompt event, the hook follows any verified replacement and omits forgotten records. The event history preserves the original delivery.

When you record a verdict, the CLI reads token counts for that task's completed turns from the local Codex transcript, when available. It stores only the usage total and turn references. For a headless run, pass its JSONL trace with `outcome TASK pass 'evidence' --usage-jsonl PATH`. Alternatively, supply the measured task total with `--uncached-input-tokens N`. Missing usage stays unknown. A corrected verdict retains the recorded usage unless you supply a replacement.

## Domain catalog

Create `.memory/domains.json` in the target repository, or point `MEMORY_CATALOG` at an existing file with this schema. Keep IDs stable when names change.

```json
{
  "version": 1,
  "domains": [
    {"id": "billing", "name": "Billing", "description": "Customer accounts and payments"},
    {"id": "refunds", "parent": "billing", "name": "Refunds", "aliases": ["refund"]},
    {"id": "shipping", "name": "Shipping", "aliases": ["delivery"]}
  ]
}
```

Use an explicit label such as `@domain(refunds)` in a prompt to override inferred scope. A record can carry multiple IDs. Use `project` for an explicitly project-wide claim or `unknown` for uncertain scope. Domain matches boost ranking. Other records remain eligible through full-text search.

The default mode is `domain`. Set `MEMORY_MODE` to `off`, `fixed`, `rules`, or `laya` for comparisons. The `laya` mode uses the task class without domain ranking. Set `MEMORY_STATE` to change the database directory or `MEMORY_SOCKET` to change the worker socket. Configure both the hook and MCP process with the same state directory. The default classifier timeout is eight seconds. Set `MEMORY_CLASSIFY_TIMEOUT` for slower hardware. The host hook also has a separate timeout.

### Classifier options

The keyword rules always run first. By default, `MEMORY_CLASSIFIER=rules` uses only the keyword rules, and every live comparison used them. With `MEMORY_CLASSIFIER=laya`, in `laya` and `domain` modes, the worker then asks Laya for the task kind. In `domain` mode, it also asks Laya for the domain. Each task label records its source in `kind_source` and `scope_source`. A `scope_source` of `catalog_alias` means that Laya returned `unknown` and a catalog name or alias supplied the scope. Use these fields to attribute accuracy to the model or to the keywords.

- `MEMORY_CLASSIFIER=rules` is the default. It uses the keyword rules in `laya` and `domain` modes. The labels then include `classifier_override`.
- Set `MEMORY_CLASSIFIER=laya` to ask the Laya worker. Without a running worker, the labels come from the keyword rules and include `fallback`.
- Set `MEMORY_CLASSIFIER=rules-modules` to use the keyword rules and add module names as weak evidence. When the keywords find no domain, a Python module whose name matches a domain ID, name, or alias supplies the scope. The label then has `scope_source` set to `module_name`. The fixture names modules after domain IDs, so check false matches on a real repository.
- Set `MEMORY_LAYA_DEVICE` before you start the worker to select the Laya device. The default is `cpu`, which the recorded results used. Laya also documents `mps` for Apple silicon. This harness has not measured `mps`.
- Set `MEMORY_LAYA_MIN_KIND_CONFIDENCE` to a value from 0 to 1 to prefer the keyword kind over a low-confidence Laya kind. This applies only when the keywords find a kind and the two kinds differ. The label then keeps the model kind in `model_kind`. Laya reports confidence as one minus normalized entropy, and its documentation says the shipped checkpoints are over-confident. Fit the threshold on labeled prompts from your project. By default, the harness does not apply a threshold.

### Hybrid retrieval

Set `MEMORY_RETRIEVAL=hybrid` to add an embedder fallback to the `domain` mode. The default is `lexical`. The fallback applies to the first lookup of a task, and only when the shipped ranking finds no record. It then delivers the nearest active record if its cosine similarity is at least 0.35. Set `MEMORY_VECTOR_MIN_SIMILARITY` to change this cutoff. The event history records the similarity of each fallback record in `vector_scores`.

Set `MEMORY_VECTOR_GUARD=on` to skip the fallback when an informative word of the request occurs in an active record. The shipped ranking rejects such a word when it is too common, and the task then usually needs no memory. Stop words, instruction words, file names, and one-letter words do not count. The default is `off`.

Set `MEMORY_LEARNED_WORDING=on` to let a record learn the wording of tasks. After a task passes, its first query teaches its informative words to one record. That record is the first new record of a follow-up search, or the single record of the vector fallback. The first lookup of a later task then matches these words like the words of the record. The events and the outcomes are the only source of the words, so a corrected verdict removes them. The default is `off`.

`make learned-wording` measures the rule in task order on the screen fixture. A simulated agent searches again with the topic and the domain name when the first lookup misses. The results are a simulation. With the guarded settings, a paraphrase that returns gets the right record first on 14 of 20 dev queries instead of 5. No other query type changes. The other paraphrase of the same topic changes from 7 to 5 of 20 on dev. The live runs have not measured the rule.

Install the optional extras, and run the worker in the hook and MCP environment.

```sh
make setup EXTRAS="laya vectors"
poetry run project-memory worker .model
```

The worker loads `sentence-transformers/all-MiniLM-L6-v2` at revision `1110a24` from the local Hugging Face cache on its first embedding request. The store keeps one vector for each active record in a sqlite-vec table in its own database. The vector of a record changes in the transaction that verifies, restores, forgets, or supersedes it. When a store opens with this setting, it indexes active records without a current vector. If the worker is unavailable, the store uses lexical retrieval and indexes the records later.

Phase 2 of `docs/claude-code-plan.md` selected this configuration. Check that the built settings deliver the same records as the screened arm.

```sh
make screen-built
```

Before a live comparison, replay the live suites without Codex. The command compares the first delivery of each preset on each case. Two presets that deliver the same records on every case cannot differ in a live comparison, except by Codex variance.

```sh
make live-deliveries
```

With `MEMORY_ADAPTIVE_INITIAL=fixed`, both adaptive modes begin with one matching record for single-domain tasks. When a prompt names several domains, they select a rule for each domain when available. A shared rule can cover several domains. Follow-up searches can retrieve more records. The policy favors verified success, then lower mean uncached input at equal success rates when all compared observations have usage. It tries the least-used action when no action has succeeded and when the number of judged trials in that state is a multiple of eight.

Set `MEMORY_ADAPTIVE_POLICY=greedy` to use only this success-then-cost rule. The default is `ucb`, the adaptive UCB policy, which every live comparison used. Only the `rules` mode uses the learned Q-values for UCB. The harness also updates Q-values for adaptive tasks, but adaptive modes do not read them. By default, `MEMORY_ADAPTIVE_INITIAL=learned` lets the policy choose the retrieval depth of the first lookup. The first lookup then skips only when the shipped ranking finds no record. Set `MEMORY_ADAPTIVE_INITIAL=fixed` to return one record when a single-domain lookup finds a match. Set `MEMORY_ADAPTIVE_INITIAL=three` to return up to three records with no policy choice. In a 1,200-task simulation, `three` passed 96.8% of tasks, and the learned lookup passed 95.3%. Set `MEMORY_INITIAL_SKIP=learned` to let the policy skip when the ranking finds a record. The default is `empty`. In a 100-task live run, `empty` passed 100 tasks and `learned` passed 99. A policy that learns needs many judged tasks in the same store. The MemCon paper reports convergence in about 30 episodes per state. Each recorded evaluation starts with an empty store and runs 4 to 7 tasks in it. Thus they measure the ranking rules, not a learned policy. Set `MEMORY_RECALL_TOKEN_BUDGET` to limit the record list per search. The default is 2,048. The harness uses serialized bytes as a conservative token limit and preserves complete rules and examples. Tool instructions and other Codex input are outside this limit.

Rule labels use the business terms in the prompt. A filename alone does not establish a domain. The Laya task-only mode skips the model's domain questions. The DDD mode also ranks records by their domain and subdomain.

The rules-only mode also honors explicit domain tags during retrieval. If a query names several domains, it selects verified records for those domains within the configured budget.

A follow-up search can name a different domain or search the whole project by a verified reference. Use `@domain(ID)` to request a specific catalog entry. If a search returns an unsuitable rule, Codex can repeat the query with `stuck=true` to request an unseen alternative.

In each memory mode, Codex receives each verified rule with its scope and confirmed example. A matching rule or example reference completes the lookup. Codex can still search for missing requirements, contract changes, or conflicting evidence.

The headless runner uses the same developer instructions across tasks and memory modes. It appends the task ID and verified records to the user request as JSON reference data. The prompt hook uses the same record format. Use `inspect` to retrieve a record's source revision. A self-contained request can proceed directly to implementation and tests.

Fixed retrieval and MemCon + Laya can resolve an example reference before the first model call. For example, a request can say `Read contract.txt` or name a `reference in notes.md`. The lookup checks one named file in the working directory, up to 8 KiB. It uses the identifier only when the document contains one distinct reference and an active verified example matches it exactly. The harness supplies the verified memory. Codex can still open the named document when the task requires it.

For fixed retrieval, a rule request can also name a document that contains no identifier. The harness checks the first 128 words for a phrase of three informative words. The last word can match a simple plural, such as `tag` and `tags`. Exactly one active rule with a confirmed example must match. The startup packet identifies the matching record with `document_rule_id`.

Fixed retrieval still returns up to two records. On the initial lookup, it can omit a second rule from an unrelated domain. This requires a single named scope that matches the first rule. Every informative query word in the second rule must also match the first, which must match at least one more. Follow-up searches can still retrieve either rule.

For an explicit edit request, the fixed headless runner can include the starting contents of one tracked source file in the user message. The file must be in the working directory, contain UTF-8 text, and fit within 2 KiB. Ambiguous targets, symlinks, and requests containing negation use normal file discovery.

When the initial lookup supplies a verified rule, both headless modes can provide the user's base guidance at startup. For example, `~/.codex/AGENTS.override.md` can start with ``Read `~/.codex/AGENTS.md` before work.`` The runner reads the current base file and supplies it before the task in the user message. It accepts regular UTF-8 files up to 32 KiB under the active Codex home. Other required files retain their normal lookup.

## Checks and evaluations

Run `make test` for lint, type checking, and automated tests. Use `make typecheck` to check the package on its own. Run `make lock` after changes to dependency requirements. Run `make build` to create distribution files.
Run `make eval-retrieval` for the host retrieval check with keyword classification. It writes `runs/retrieval-local.json`.
Run the following evaluations from this package directory with the environment active. Use new output directories for live runs. Live checks consume the account's Codex model quota.

```sh
python checks/readiness.py runs/readiness
python benchmarks/classification.py runs/classifier.json
python benchmarks/classification.py runs/classifier-comparison.json --compare
python benchmarks/classification.py runs/classifier-heldout.json --compare --suite heldout
python benchmarks/coding.py runs/coding --jobs 2
python benchmarks/cross_domain.py runs/coding --jobs 2
python benchmarks/heldout.py runs/print-domain --mode domain --suite print
python benchmarks/followup.py runs/library-domain --mode domain --suite library
python benchmarks/history.py --rules 2000 --tasks 240
```

The classification report compares each Laya label with the keyword rules on the same prompt. It reports `keyword_kind_accuracy`, `keyword_scope_accuracy`, `cases_model_fixed`, and `cases_model_broke`. The original eight prompts start with a kind verb and name a catalog domain. The keywords alone label all eight kinds and seven of eight scopes correctly. The `heldout` suite has ten prompts without these cues. The keywords alone label zero of ten kinds and two of ten scopes correctly. Use the `heldout` suite to decide whether Laya adds value for your project. The held-out labels reflect one author's judgment. Have a second person review them before you rely on the result.

### Git hooks

Run `make install-hooks` after `make setup` to enable the checks on each commit.
Run `make pre-commit` to check all tracked files and staged additions.
The first run downloads the shared hooks.
Run `make test` for the full test suite.

### Run checks in Docker

Use Docker with the Compose plugin to run the same locked Python environment on Linux.
Run these commands from this package directory.

```sh
make docker-test
make docker-eval
make docker-simulate
```

`docker-test` runs lint and the automated tests.
`docker-eval` writes the retrieval fixture results to `runs/retrieval.json`.
`docker-simulate` runs the policy simulation with 80 tasks per seed and writes `runs/simulation.json`.
Compose writes these reports as your user. Each command replaces its previous report.

The image build downloads dependencies. The container runs each check without network access.
The retrieval fixtures and simulation use the keyword classifier.
Run Laya classifier evaluations and live Codex benchmarks from the host environment.

### Compare memory policies

Run a paired comparison with local Codex.

```sh
make compare BASELINE=fixed CANDIDATE=learned SUITE=print ROUNDS=1 COMPARE_OUTPUT=runs/fixed-vs-learned
```

The presets are `off`, `fixed`, `learned`, and `learned-laya`. Both learned presets use domain ranking and UCB.
Start the local classifier worker before using `learned-laya`. Check the classifier labels in the report for fallback.
Each arm has its own store. The runner alternates arm order and writes `comparison.json` with trace checks and paired differences.
Use a new output directory for each comparison. A one-round comparison checks the workflow.

Use `benchmarks/live_longrun.py` to train a policy over successive tasks in one store.
Resume with the same model, CLI, fixture, source files, and policy settings.
The runner restores the store checkpoint before retrying an interrupted attempt.
Use `--mode off --oracle` in a separate run to test execution when Codex receives the known-correct rules.
The input limit counts completed attempts. An interrupted turn can incur usage before it writes a completed trace.

### Internal experiments

Run `make experiment` to compare SQLite FTS5 BM25 with an in-memory keyword scan on the same verified records.
The evaluator reports exact retrieval, missing and extra records, reciprocal rank, context bytes, and median lookup time.
It uses the final query from each scenario as a standalone input. It measures lookup time after the index is ready.

Each run publishes a static HTML page and raw JSON under `runs/experiments`.
Each page links to the preceding experiment in its series when one exists.
The report shows changes for matching protocols, arms, and trial counts.
`make compare` publishes a separate series for each live Codex suite.
Publish an existing internal report with `make experiment-report REPORT=path/to/report.json`.

Export the ranking queries and eligible records before testing another store, embedder, or ranker.

```sh
poetry run python benchmarks/rank_eval.py runs/ranking.json --export-queries runs/ranking-queries.json
poetry run python benchmarks/rank_eval.py runs/ranking-vector.json --predictions vector=runs/vector-predictions.json
make experiment-report REPORT=runs/ranking-vector.json
```

The prediction file needs the exported `fixture_sha256` and `limit`, a `configuration` string, and `ranked_ids`.
Set `ranked_ids` to a map from query ID to an ordered list of record IDs.
The evaluator checks ranking quality for imported results. It measures lookup time for the built-in rankers.

Use the held-out qualifier evaluator to compare task classes and domain labels from a classifier.

```sh
poetry run python benchmarks/qualifier_eval.py runs/qualifier.json --export-cases runs/qualifier-cases.json
poetry run python benchmarks/qualifier_eval.py runs/qualifier-candidate.json --predictions candidate=runs/candidate-labels.json
make experiment-report REPORT=runs/qualifier-candidate.json
```

The label file needs `fixture_sha256`, a `configuration` string, and a `labels` map keyed by case ID.
Give each case a `kind` and a list of `scopes`. Use null for an abstained task class and an empty list for abstained scopes.
Set `fallback` to a boolean when the classifier reports fallback provenance.

### Memory boundaries and experiment order

- Keep verification, supersession, and project ownership in the memory store. Project ownership limits access. Domain labels guide ranking within the project.
- Give rankers the eligible records or IDs. Let the harness enforce the prompt budget after ranking.
- Give classifiers the task text and the project's domain catalog. Score task class, domain or subdomain, abstention, and fallback separately.
- Change one component per experiment. Compare stores with the same records and ranking method. Compare embedders with the same index and ranker.
- Check qualifier candidates, including Jev or another implementation, against the keyword baseline on held-out task labels.
- Advance promising configurations to paired Codex runs. Compare verified fixes, uncached input per verified fix, and repeat searches.
- Freeze the selected internal configuration before comparing it with external memory systems.

### Component screens

The component screens use a larger labeled fixture, `benchmarks/memory_world.py`. It has three projects, 133 verified records, 352 retrieval queries, and 150 qualifier prompts. Each retrieval query has a type: reference ID, domain name, alias, paraphrase, module name, two domains, or no memory needed. Each arm returns the records that it would deliver, so abstention counts. Arms can tune thresholds on the dev split. The exports contain dev labels only, and the headline scores use the test split.

Run the screens that need no model with the project environment:

```sh
make screen
```

The command writes `runs/screen/retrieval-builtin.json` and `runs/screen/qualifier-builtin.json`. It also writes the exports for external predictors. The built-in retrieval arms are keyword overlap, SQLite FTS5 BM25, TF-IDF, and the shipped `fixed`, `rules`, and `domain` modes. Two further arms supply domain labels to the shipped `domain` mode: the true domains, and keywords with module names as weak evidence.

The model screens need packages that the harness does not use. They run in a separate environment. The default interpreter is the project interpreter. Chroma is skipped on Python 3.15, because `onnxruntime` has no macOS wheel for it.

```sh
make screen-env
make screen-indexes
make screen-models SCREEN_ARGS="--device mps --laya --llm-url http://127.0.0.1:8080/v1"
```

`screen-indexes` compares NumPy, sqlite-vec, FAISS, LanceDB, and Chroma as derived indexes. The SQLite store stays the source of truth. `screen-models` embeds the fixture with each local embedder in `--embedders`. For each embedder, it scores vector top-k, a dev-tuned cutoff, BM25 and vector fusion, and the shipped `domain` mode with an embedder check. Add `--reranker NAME` to score a cross-encoder. The qualifier arms are an embedding classifier for each embedder, Laya through the running worker, and a local model through an OpenAI-compatible endpoint. Start the Laya worker before you use `--laya`. Add a label file from another typed decision model with `--labels NAME=PATH`. Use the format that `screen_models.py` writes for `labels-laya.json`.

Download each model before an offline run. The `hash` embedder needs no model. It checks the pipeline and serves as a lexical control.

### External VibeMemBench comparison

Run this comparison after internal experiments select a configuration.

The [public smoke manifest](benchmarks/vibemembench-smoke.json) pins three Python cases, their base commits, and four earlier pull requests per case.
Both arms receive the same merged pull request titles and changed files.
The learned arm uses keyword classification, domain ranking, and UCB. Eight labeled retrieval examples per case train UCB on the preceding history.
Hindsight extracts facts from the same text and uses the verified merge dates. It searches as of the target issue date.
Run Hindsight on a loopback address.
See the [Hindsight installation guide](https://hindsight.vectorize.io/developer/installation).

The local run used Hindsight 1.2.3, pgvector on PostgreSQL 17, and Qwen2.5-7B-Instruct Q4_K_M.
Run the [Qwen model](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct-GGUF/tree/bb5d59e06d9551d752d08b292a50eb208b07ab1f) with [llama.cpp b12590](https://github.com/ggml-org/llama.cpp/releases/tag/b12590).
Bind the model to loopback and set its alias to `qwen2.5-7b-instruct`.
Install `hindsight-api==1.2.3` in a separate Python 3.13 environment.
Set `HINDSIGHT_API_DATABASE_URL` to the pgvector database URL.
Set `HINDSIGHT_API_LLM_PROVIDER=openai` and point `HINDSIGHT_API_LLM_BASE_URL` at the local model's `/v1` endpoint.
Set `HINDSIGHT_API_LLM_MODEL=qwen2.5-7b-instruct` and `HINDSIGHT_API_LLM_API_KEY=local`.
Start Hindsight with `hindsight-api --host 127.0.0.1 --port 8888`. Hindsight downloads its default local embedding and reranking models.

Download `test.parquet` from the [pinned dataset revision](https://huggingface.co/datasets/Tongyi-ConvAI/VibeMemBench/tree/11164976b4f920cdb0d0cd570ca572e49acea1e8).
Use an interpreter with PyArrow to prepare the fixtures. The runner uses the project's normal environment.

```sh
PYTHONPATH=src /path/to/pyarrow/bin/python benchmarks/vibemembench.py prepare /tmp/test.parquet /tmp/vmb/prepared
```

Create a clean checkout for each case at its pinned base commit. Name each directory with the case's `instance_id`.
Pull each prepared case's `spec.image_name` with `docker pull --platform linux/amd64`.
Check out [the upstream evaluator revision](https://github.com/AlibabaResearch/DAMO-ConvAI/tree/faf754671f5b850e1b4d1ff870db37a6a2480df6/VibeMemBench).

```sh
poetry run python benchmarks/vibemembench.py run runs/vibemembench-01 \
  --prepared /tmp/vmb/prepared --bases /tmp/vmb/bases \
  --upstream /tmp/DAMO-ConvAI/VibeMemBench \
  --hindsight-url http://127.0.0.1:8888 \
  --hindsight-version '1.2.3, local Qwen2.5-7B-Instruct'
```

Each arm gets one target lookup, up to 2,048 UTF-8 bytes of memory, and one fresh Sol 6.2 turn.
The turn has a 240-second timeout. The runner checks the 80,000 uncached input token limit after the turn.
Codex leaves test files unchanged so the verifier can apply its independent tests.
The verifier runs with Docker networking disabled. It scores the published reference patch before either solver attempt.
Read `comparison.json` for per-case test results, memory latency, and uncached input per verified success.
The report calculates uncached input per verified success when every attempt in the arm reports usage.
Codex token totals exclude Hindsight's extraction model. The report records its retain usage separately.
One trial per task measures the smoke suite only.

### External sde-bench comparison

sde-bench has 61 bug-fix tasks. Each task needs one project decision from the Git history or from a past developer conversation. The [agent-memory-benchmark](https://github.com/vectorize-io/agent-memory-benchmark) runner builds each task, runs Codex in Docker, and counts the corrections that the agent needs. See [the plan](docs/sde-bench-plan.md) for the arms and the fairness rules.
[The larger comparison plan](docs/larger-comparison-plan.md) gives the sample sizes, limits, and order for more precise results on both benchmarks.

The runner uses Python 3.12. Its `project-memory` provider runs `benchmarks/sdebench_store.py` with this project's interpreter. The helper loads each task corpus into a separate store with the frozen guarded configuration and runs one recall.

Clone the runner with its `datasets` submodule into `runs/sdebench`. Clone `vectorize-io/boltons` beside it and check out commit `979fa9b`. Then link and register the provider:

```sh
cd runs/sdebench/agent-memory-benchmark
ln -s "$OLDPWD/benchmarks/sdebench_provider.py" src/memory_bench/memory/project_memory.py
git apply "$OLDPWD/benchmarks/sdebench-provider.patch"
docker build -t sdebench-base -f sdebench/Dockerfile sdebench
docker build -t sdebench-agent-codex -f sdebench/Dockerfile.agent-codex sdebench
```

Run one arm from the runner checkout:

```sh
SDEBENCH_BOLTONS_HOST=../boltons SDE_AGENT=codex SDE_MODEL=gpt-6.2-sol SDE_CODEX_SUBSCRIPTION=1 \
GEMINI_API_KEY=placeholder-not-used-in-coding-mode OMB_ANSWER_LLM=gemini \
uv run amb run --dataset sdebench --split boltons --mode coding --memory project-memory \
  --output-dir ../pilot --name pilot-project-memory
```

`SDE_CODEX_SUBSCRIPTION=1` copies `~/.codex/auth.json` into each agent container. A ChatGPT login cannot use `gpt-5.4-mini`, the runner default. `amb run` checks for a Gemini key in every mode, but coding mode does not call Gemini. Set `SDE_TASK_FILTER` to a comma-separated list such as `=boltons-budget,=boltons-budget-history` to run a subset.

To screen retrieval without an agent, run `benchmarks/sdebench_retrieval.py` from the runner checkout. Each `--arm NAME=CHARS:BYTES` sets the record size and the recall budget, and `:three` sends up to three records on the first lookup.

```sh
uv run python ../../../benchmarks/sdebench_retrieval.py ../screen/retrieval.json \
  --arm frozen=2000:2048 --arm three=2000:2048:three --provider bm25
```

For the generic Hindsight arm, use `--memory hindsight-http` with `HINDSIGHT_HTTP_URL`. Set `AMB_RECALL_MAX_TOKENS=300` and `AMB_RECALL_MAX_CHUNK_TOKENS=0` to return about 2,048 bytes. Hindsight extracts each 241-document task corpus with its model. In the pilot, one task used about 1.1 million input tokens and 143,000 output tokens.

### Repeated runs

Codex usage varies between fresh sessions with identical inputs. In one recorded control, four identical sessions used from 10,457 to 26,591 uncached input tokens. A single run per condition cannot separate a real change from this variation. Run each condition several times, then compare the reports with `benchmarks/stats.py`.

```sh
python benchmarks/stats.py runs/stats.json --baseline fixed \
  --group fixed=runs/a/report.json,runs/b/report.json \
  --group laya=runs/c/report.json,runs/d/report.json
```

The script reads `report.json` files and coding `tasks.json` files. It reports the pass rate, uncached input per success, mean input, and mean output, each with a 95% bootstrap interval. It identifies a task by its suite and its task name, because suites reuse names such as `handoff`. It reads the suite from the report, or the stream from a `manifest.json` beside a `tasks.json` file. It stops with an error when it finds neither. When two groups ran the same tasks, it pairs them by task and averages repeats within each task. It sets `ci_excludes_zero` for each difference. A difference with an interval that includes zero is not evidence of a change. Use at least ten trials per group. The `--seed` option makes the intervals reproducible.

To compare two fixed-mode installations, supply a Python interpreter for each installation. Run this command for each of `library`, `dispatch`, and `print` with the same output root.

```sh
python benchmarks/fixed_rounds.py runs/fixed-comparison --suite library --before-python /path/to/before/bin/python --after-python /path/to/after/bin/python
```

The coordinator runs each task twice per version in fresh sessions. It pairs the versions within each suite and reverses their order in the second round. Each pair directory contains both reports, traces, and the actual execution order.

Run the evaluator separately for each round to compare uncached input, accuracy, and repeat searches.

```sh
python benchmarks/rule_reuse.py runs/fixed-comparison/round1.json runs/fixed-comparison/r1-fixed-*
python benchmarks/rule_reuse.py runs/fixed-comparison/round2.json runs/fixed-comparison/r2-fixed-*
```

Run the print suite in separate output directories for `fixed`, `rules`, `laya`, and `domain`. Aggregate their `report.json` files with `python benchmarks/metrics.py OUTPUT REPORT [REPORT ...]`. The report divides total uncached input, including failed attempts, by the number of verified successes. Use `--legacy` only with a harness installation that predates verified examples.

The library suite checks domain changes, example references, corrected rules, and tasks that need no memory. Each task uses a fresh Codex session. The evaluator checks 213 inputs per task. To compare versions, run the same fixture with each installation. Keep each run's database and traces beside its report. From the revised installation, run `python benchmarks/metrics.py OUTPUT REVISED_REPORTS... --baseline PREVIOUS_REPORTS...`.

To measure repeat calls, save each matched run under `PAIR/before` and `PAIR/after`. Use the same memory mode and suite in each pair. Run `python benchmarks/rule_reuse.py OUTPUT PAIR [PAIR ...]`. The evaluator counts calls that start after Codex receives every rule required by the fixture. It reports totals by suite and memory mode.

The report also compares cached input, uncached input, and recorded shell output. Run `python benchmarks/cache_probe.py RUN_DIRECTORY` for a read-only cache control. It sends the same question four times from the same directory and records the usage for each fresh session.

Add `--compare-guidance` to compare the same read-only question across eight fresh sessions. Four sessions receive the required base guidance at startup. Each group uses identical harness inputs.

The museum fixture checks eight retrieval scenarios without invoking Codex. Run the Laya worker for both adaptive modes. The history benchmark measures local recall and verdict times as the project accumulates verified outcomes. It uses synthetic records and excludes model inference.

The release check runs two fresh Sol 6.2 sessions against distinct worktrees. It tests whether a verified settlement rule transfers to a preview feature. Use `--mode` to select the memory mode for this check. The default is `domain`. The coding suite runs seven tasks per stream across five memory configurations and two streams. The cross-domain evaluation then checks whether Codex combines two different rounding rules in each stream. It uses the stores from the coding suite. The suite saves per-task model usage, retrieval IDs, elapsed time, and verifier results. Monetary cost depends on the account's pricing. Set `MEMORY_CODEX` to override the executable. The default on macOS prefers the CLI bundled with the ChatGPT app.

The paper runner uses a separate Python environment and a pinned MemCon checkout. It stages each cell in its own temporary clone. Keep model data and benchmark results outside that checkout.

```sh
git clone https://github.com/ericjiang18/MemCon.git /tmp/MemCon
git -C /tmp/MemCon checkout aa15afc9406aab8854b957ebfea08816997de882
python3.12 -m venv /tmp/memcon-paper-env
/tmp/memcon-paper-env/bin/pip install -r /tmp/MemCon/requirements.txt alfworld scikit-image
/tmp/memcon-paper-env/bin/python -m nltk.downloader -d /tmp/memcon-paper-env/share/nltk_data punkt punkt_tab
/tmp/memcon-paper-env/bin/alfworld-download
/tmp/memcon-paper-env/bin/python benchmarks/paper.py /tmp/MemCon runs/paper --phase smoke
/tmp/memcon-paper-env/bin/python benchmarks/paper.py /tmp/MemCon runs/paper --phase full
```

Start with a single workload if desired, for example `--workloads triviaqa --memories empty`. The full phase requires successful smoke checks for the selected cells. A full pass involves thousands of tasks and can make many more model requests. The paper's 100-task PDDL split differs from the 60 tasks enumerated by the pinned loader. The runner reports this discrepancy. The checkout also omits its PDDL annotation file. Set `MEMCON_PDDL_LABELS` to the [AgentBoard annotations](https://github.com/ECNU-ICALK/DiscernMem/blob/main/data/pddl/test.jsonl) to run a PDDL smoke check. Published QA scoring uses the bundled question and answer data. It does not reproduce browser navigation or missing GAIA attachments.

The implementation adapts the [MemCon policy](https://github.com/ericjiang18/MemCon/tree/aa15afc9406aab8854b957ebfea08816997de882/hmf/mcp_framework) and uses [Laya](https://github.com/NandhaKishorM/laya) with its [typed-decisions checkpoint](https://huggingface.co/convaiinnovations/laya-typed-decisions).

## Recorded results

- The fixed retrieval investigation compares two rounds of paired tasks and traces the earlier increase in uncached input. [Fixed retrieval consistency](results/fixed-consistency.md)
- The fixed retrieval and Laya comparison measures uncached input, verified rule delivery, and repeat searches over two rounds. [Fixed retrieval and Laya results](results/fixed-laya-cache.md)
- The four-mode comparison measures verified rule reuse, coding accuracy, and uncached input. [Four-mode benchmark](results/all-modes.md)
- The cache investigation compares print traces and measures uncached usage across three coding suites. [Cache results](results/cache-evaluation.md)
- The DDD comparison measures repeat searches, inspections, task accuracy, and token usage. [Rule reuse results](results/rule-reuse.md)
- The library evaluation measures follow-up retrieval, direct inspections, context size, and Codex token usage. [Follow-up results](results/followup-evaluation.md)
- The revised evaluation compares both adaptive modes with their previous implementations and fixed retrieval. [Release comparison](results/adaptive-comparison.md)

- Two fresh Codex sessions passed the refund transfer check. [Readiness evidence](results/readiness.json)
- The coding evaluation covers 70 single-task trials and ten cross-domain trials. [Coding results](results/coding/report.md)
- Local classification matched seven of eight task types and seven of eight domain labels. For five of the seven correct domain labels, Laya returned `unknown` and a catalog alias supplied the scope. The keyword rules alone match seven of eight domain labels and all eight task types. [Classifier results](results/classifier-local.json)
- In a bootstrap comparison of the coding trials, fixed retrieval raised the pass rate from 8 of 14 to 14 of 14. No memory mode differed from fixed retrieval in uncached input. Domain ranking used more total input per trial than fixed retrieval. [Coding statistics](results/coding/bootstrap.json)
- All 18 paper workload configurations completed a one-task smoke check. [Paper smoke scores](results/paper/smoke.md)
- The offline component screens compare retrieval arms, qualifiers, and vector indexes on the labeled fixture. No lexical arm completes a paraphrase query, and no arm abstains on a related task that needs no memory. Module names as weak domain evidence raise the shipped `domain` mode to the true-domain bound on this fixture. [Component screens](results/screen.md)
- A simulation of 400 tasks per store favors domain ranking with a learned first lookup under four sets of agent assumptions. [Policy simulation](results/policy-simulation.json)
