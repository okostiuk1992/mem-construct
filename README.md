# pebbletrail

pebbletrail: verified project memory for coding agents.

The harness stores verified project knowledge across tasks. It classifies each task with keyword rules and module names. It retrieves records with SQLite full-text search, an embedder fallback, and a policy adapted from MemCon. pebbletrail runs one configuration, the [frozen configuration](#frozen-configuration). [Related work](https://github.com/okostiuk1992/memory-harness/blob/main/docs/related-work.md) describes which parts of the published methods the harness uses. Each Git repository has one store outside its worktree. Linked worktrees share the store.

For a short path, read the [install guide](docs/install.md) and the [usage guide](docs/usage.md). This README gives all options.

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
The package installs the command `pebbletrail` and its short name `pbt`. Both names run the same program. The old name `project-memory` is gone.
The import package `project_memory`, the `MEMORY_*` settings, and the install markers keep the old name. Existing stores and installs continue to work.
The stores and the worker socket are in `~/.local/state/pebbletrail`. Versions up to 0.1.0 used `~/.local/state/project-memory`. When pebbletrail first finds that folder and no new folder, it moves the folder to the new path. It leaves a link at the old path, so a running worker and earlier installs reach the same stores. If the move fails, pebbletrail continues to use the old folder. `MEMORY_STATE` turns off the move. If both folders exist, pebbletrail uses the new folder, and `doctor` reports the old one in `warnings`.
The worker computes the embeddings of the frozen configuration. Install it and start it with these commands.

```sh
make setup EXTRAS=embeddings
poetry run pebbletrail download-model
poetry run pebbletrail worker
```

`download-model` puts the pinned embedder, `sentence-transformers/all-MiniLM-L6-v2`, in the local Hugging Face cache. The worker does not download files. Keep the worker running while Codex uses memory. The worker serves local requests through a private Unix socket. Model inference works offline after download. If the worker is unavailable, the store uses full-text search only.

Activate `.venv/bin/activate` from this package directory in another terminal. In the target Git repository, run the following commands.

```sh
pebbletrail install
pebbletrail doctor
```

Open a new Codex session. Use `/hooks` to review and trust the project memory hook. Codex also requires project trust for project MCP configuration. The installer merges its entries into the project configuration. A second install replaces its entries where they are and keeps the order of the other entries. These files hold the path of the harness Python, so Git must not commit them. The installer adds them to `info/exclude` in the shared Git directory. This file applies to every worktree, and Git never commits it. Use `--no-git-exclude` to skip this step. `uninstall` removes the entries of the agents that it removes. The install result and `doctor` list in `not_ignored` each agent file that Git does not ignore. A tracked file stays in this list, because an exclude entry has no effect on it. Run `pebbletrail uninstall` to remove the integration.

### Repository settings and worktrees

Linked worktrees share one store, but Codex reads `.codex/` in each worktree. Use `--all-worktrees` to install into every worktree of the repository.

```sh
pebbletrail catalog-draft > ~/memory/platform-domains.json
pebbletrail install --all-worktrees --profile guarded --catalog ~/memory/platform-domains.json
pebbletrail doctor
```

`catalog-draft` prints one domain for each Python module that Git tracks. A module in a subpackage gets the subpackage as its parent domain. The draft leaves out tests, migrations, and private modules. Add descriptions and aliases in the words that your tasks use before you install the catalog. The `source` field is a note, and the classifier does not read it. A draft works when each module holds one business area. When a few large modules hold many areas, use the draft only as a list of module names. Write business domains yourself, and keep each module name as an alias of its domain.

Check the catalog after each change:

```sh
pebbletrail catalog-check --prompt "Fix the refund rounding."
```

The report names each ID, name, or alias that also labels another domain. A child alias can contain the words of its parent. The rules then keep the parent only when the prompt names it with other words. A child alias that is part of a parent name takes the prompts of the parent, so the report names it. The report gives the domains of each `--prompt`. It also labels the first prompt of the recent tasks in the store, 50 by default, and lists the prompts that matched no domain. Those prompts show the words that your aliases miss.

Mark a domain with `"background": true` when it is a data-model noun or a technical layer that most tasks mention, for example users, orgs, api, or database. A background domain labels a task only when no other domain matches. For example, "Add an endpoint for the quota of a cluster user" gets only `quotas`. Without background domains, it gets users, clusters, quotas, and api, and the first lookup must cover four domains. A task that names only background domains still gets them. A module name in the prompt then also counts. An alias of a domain can contain the name of a background domain, because the rules then drop the background domain.

The report also checks the modules of the project. `uncovered_modules` lists the tracked modules that no domain ID, name, or alias names. Add the module name as an alias of its domain. A large module can hold the rules of many domains. List such a module or package in the top-level `shared_modules` array of the catalog, and the report leaves it out. A module is also covered when a domain names its package folder. The report compares names without case. It treats each alias in snake_case as a module name. `stale_module_aliases` lists each such alias that names no tracked module or folder, for example after a rename. `stale_shared_modules` does the same for `shared_modules`. Run `catalog-check` after you add, rename, or remove a module.

A committed `.memory/domains.json` is the best home for a catalog, because the team reviews it and every worktree gets it. If `MEMORY_CATALOG` points to another file while the repository tracks `.memory/domains.json`, `install` and `doctor` report a warning. Run `install --profile PROFILE --no-catalog` to use the tracked file. The install result and `doctor` show the full command in `command`. Use it when the command is not on your `PATH`.

`--profile` writes `settings.json` in the store folder, next to `store.sqlite3`. The hook, the MCP server, and the CLI read this file in every worktree, including worktrees that you add later. A variable in the process environment overrides the file. The MCP server reads the file when it starts, so start a new Codex session after you change the settings. `doctor` shows each setting, its source, and each file value that an environment variable hides.

| Profile | Settings |
|---|---|
| `default` | None. The frozen configuration applies. |
| `guarded` | `MEMORY_DOMAIN_PROPOSALS=on`. The frozen configuration applies. |

A settings file of an earlier version can also name the settings of the frozen configuration. They load when they have the frozen values.

`--catalog` saves the absolute path of the catalog as `MEMORY_CATALOG`. A relative path on the command line starts at the current folder. A later `install --profile` keeps the saved catalog path and `MEMORY_SOCKET`. Use `--no-catalog` to remove the saved catalog path. Before it writes, the installer checks the catalog. It also checks that sqlite-vec loads and that the worker answers an embed request. If a check fails, or one worktree has a conflict, the installer changes no file. If a write fails, the installer restores the files that it changed. `uninstall` removes the hook and MCP entries and keeps the settings file. It creates no file in a worktree without the integration. It removes a file that holds nothing after the removal. A new worktree has no integration until you run `install` in it. `doctor` lists the worktrees without one. It also reports a settings file that it cannot read. It runs the same checks as the installer and lists each problem.

### Command link and reminders

```sh
pebbletrail install --link-command --git-hooks
```

`--link-command` adds the links `~/.local/bin/pebbletrail` and `~/.local/bin/pbt` to the command of this installation. It also removes a `~/.local/bin/project-memory` link of an earlier version when that link points into this installation. Most shells have this folder on the `PATH`. The result reports `on_path`. The installer refuses to replace a file, or a link to another installation. `uninstall --link-command` removes only the links to this installation. Later, `doctor` reports `command_on_path`: whether `pebbletrail` and `pbt` on your `PATH` run the same installation as the hooks. If it does not, `command_hint` tells you what to do. For example, it names another installation that takes the name, or a missing `PATH` folder.

`--git-hooks` adds `post-merge` and `post-checkout` hooks to the shared Git hooks folder, so every worktree gets them. After a pull or a branch change, a hook runs `pebbletrail remind`. That command prints one line only when something waits for you:

```text
pebbletrail: 3 candidates to review (pebbletrail review); 1 alias proposals (pebbletrail aliases list)
```

The line can also name modules without a domain, catalog entries for removed modules, and saved checks that ran 20 or more commits ago. `remind` reads the store and the catalog. It never runs a check, because a check can be slow or need services. It creates no store when the repository has none. A hook never makes the Git command fail. The installer refuses to replace a hook that it did not write. It also refuses when `core.hooksPath` points outside the Git folder of the repository. Such a folder holds team files or hooks of other repositories. `uninstall --git-hooks` removes the hooks.

### Maintain the catalog

Do these steps when a reminder names them, or when you change modules:

1. For candidates to review, run `pebbletrail review`.
2. For alias proposals, run `pebbletrail aliases list`. Accept or reject each proposal.
3. For modules without a domain, or catalog entries for removed modules, run `pebbletrail catalog-check`. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
4. After you edit the catalog, run `pebbletrail catalog-check --prompt "..."` with the words of a typical task. Read `overlaps` and the domains of each prompt.
5. Commit the catalog changes through a pull request.

### Domain aliases from tasks

The keyword rules label a task with a domain when the prompt contains all words of the domain name or of one of its aliases. A draft catalog has no aliases. With `MEMORY_DOMAIN_PROPOSALS=on`, the prompt hook adds a request when no domain matched. The request lists the domain IDs. It asks the agent to call the MCP tool `propose_aliases` with 1 to 3 phrases from the prompt, if the work belongs to a domain. A proposal changes no retrieval until you accept it.

```sh
pebbletrail aliases list
pebbletrail aliases accept 3 5
pebbletrail aliases reject 4
```

`accept` adds the alias to the catalog that is in effect. A catalog in the repository changes in the current worktree only, so commit it to share the alias. `doctor` shows the number of pending proposals in `pending_aliases`. The store keeps the lowercase words of each phrase. It skips a phrase of generic words and a phrase that the domain already has. It also skips a phrase that overlaps the name or an alias of another domain. Such a phrase would make the keyword rules label two domains. Set `MEMORY_DOMAIN_PROPOSALS` through the profile, not only in the shell. The MCP server reads the settings file when it starts, and it adds the `propose_aliases` tool only when the setting is on. A new setting changes the Codex MCP entry, so run `install` again after you update the harness. Aliases from commit subjects and class names gave many wrong terms on a real repository, so the harness does not generate them.

### Claude Code

Use `--agent claude` for Claude Code, or `--agent all` for Claude Code and Codex. The default of `install` is `codex`. The default of `uninstall` is `all`, because removal changes only the entries that the installer owns.

```sh
pebbletrail install --all-worktrees --agent all --profile guarded --catalog ~/memory/platform-domains.json
```

For Claude Code, the installer writes two files in each worktree:

- The prompt hook goes into `.claude/settings.local.json`, the personal settings file.
- The MCP server goes into `.mcp.json`.

The installer keeps the other entries in both files. It owns only the `project_memory` server entry that has its `PROJECT_MEMORY_INSTALL` marker. It refuses to replace a different `project_memory` entry, and `uninstall` keeps that entry. The server entry passes `MEMORY_STATE` to the server, and an empty value selects the default store. Both entries hold the path of the harness Python. If your team commits `.mcp.json`, keep the `project_memory` entry out of your commits.

Claude Code reloads the hook when the settings file changes. It asks you to approve the `project_memory` server from `.mcp.json` in the next interactive session. The installer does not approve the server for you. The hook takes the task ID from `session_id` and the turn from `prompt_id`. Claude Code sends the shell folder as `cwd`, so the hook selects the store from `CLAUDE_PROJECT_DIR`, the folder where the session started. `doctor` shows the Codex and the Claude Code state of each worktree. An agent counts as installed when a new install would change nothing. The `outcome` command reads token costs only from Codex transcripts. For a Claude Code task, give `--uncached-input-tokens`.

The prompt hook recalls records automatically. Codex can call the local MCP tools `recall`, `submit`, and `inspect`. A new chat starts a new task by default. Further prompts in the same chat reuse its task ID. A caller can set `MEMORY_TASK` to group prompts explicitly. The headless runner passes the same context directly through the local Codex CLI.

## Project notes

`pebbletrail notes` prints short notes about recent work in a Git repository. It reads the first-parent history before `HEAD`. It prefers the latest commits that change a file that the task names, and fills with the latest commits. It groups the commit titles by top-level folder, newest first, within 2,048 bytes. It writes nothing and needs no store.

```sh
pebbletrail notes --task "Fix the rounding in billing.py"
```

To use the notes in any repository, install the command once for your user. The command needs Python 3.11 or later. The notes and the skill do not need SQLite extensions.

```sh
uv tool install "git+ssh://git@github.com/okostiuk1992/pebbletrail.git"
```

`pipx install` accepts the same address.

The package holds two skills for Codex and Claude Code:

- `project-notes` tells the agent to run `pebbletrail notes` at the start of a coding task.
- `project-commits` tells the agent to write commit messages that `@commitlint/config-conventional` accepts, such as `fix(billing): round invoice totals to cents`. The summary names the behavior, rule, or value. The body uses ASD-STE100 sentences. The rules of a repository, such as a commitlint configuration or `AGENTS.md`, come first.

Commit titles in this format make the notes useful, because the notes show the commit titles. Install the skills for your user, or for one repository.

```sh
pebbletrail skill install --global
pebbletrail skill install --project
```

| Option | Codex | Claude Code |
|---|---|---|
| `--global` | `$CODEX_HOME/skills/<skill>`, default `~/.codex` | `~/.claude/skills/<skill>` |
| `--project` | `<repository>/.agents/skills/<skill>` | `<repository>/.claude/skills/<skill>` |

`--project` is the default. Use `--agent codex` or `--agent claude` for one agent, and `--skill project-notes` or `--skill project-commits` for one skill. `pebbletrail skill uninstall` removes the skills. The installer does not replace or remove a skill file that differs from the packaged one. It treats an unchanged copy from an earlier version as its own. It checks all files before it writes, so a refusal changes nothing. Use `--force` to replace or remove a changed file.

Phase 9 of the [plan](https://github.com/okostiuk1992/memory-harness/blob/main/docs/claude-code-plan.md) measures whether the notes help Codex. Until that phase ends, treat the skill as an experiment.

## Verify and correct knowledge

A candidate stays outside recall until a project verifier or user confirms its claim. Select the check that proves the specific claim. For example, these commands verify memory 4 and record the task outcome separately.

```sh
pebbletrail list
pebbletrail check 4 -- python -m unittest tests.test_refunds
pebbletrail outcome settlement pass 'All settlement acceptance checks passed.'
```

```sh
pebbletrail recheck
pebbletrail stats
```

The `check` command stores its command when the check passes. The `recheck` command runs the stored command again for each active record, or for the IDs that you supply. It runs in the repository root and writes command output to standard error. It prints one JSON result per record and exits with status 1 when a check fails. A failed recheck does not change the record. Forget or replace the record after you review the failure. Run `recheck` after a contract change or before a release. Each stored command runs with your permissions, so review it with `inspect` first.

The `stats` command shows the judged tasks that received each record before their verdict. It reports passed, failed, and unjudged tasks for each record. A record with a low pass rate can be out of date or out of scope. These counts show association only. They do not prove that a record caused an outcome.

The `report` command summarizes the use of the store from its first task. Run it during a pilot to monitor use and review quality:

```sh
pebbletrail report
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
pebbletrail review
```

For each candidate, `review` shows the claim, the evidence, the proposed example, and the proposed check. Press `c` to run the proposed check. If the check passes, the record becomes active and the harness keeps the check for `recheck`. Press `a` to accept the record with your own proof. Press `e` to change the example, `d` to change the domains, `r` to reject the record, `s` to skip it, or `q` to stop. A business rule becomes active only with an example that you accept.

An agent proposes a check with the `check` argument of the MCP tool `submit`, as an argument list. The CLI takes `submit --check-command`. The harness stores the command and runs it only when you press `c` in `review`. It runs without a shell, in the worktree root. The store refuses a check with a control character. `review` shows each other control character of the agent text as an escape sequence. If another process decides on a record while `review` waits, `review` changes nothing on that record.

Submit a verified failure cause with `--kind pitfall`. For example, a fresh checkout can leave a helper function unchanged that the task must also update. A pitfall needs verification before recall, the same as other records.

Submit business rules with `--kind rule`. An agent can propose an input and expected result with `--example`. A verifier must confirm the example before Codex can retrieve the rule. Review the proposed example with `inspect ID`. Supply the example that the verifier actually checked.

```sh
pebbletrail check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary
```

Search matches the verified claim and its confirmed example. An exact reference in a confirmed example takes priority over general wording and inferred scope. The reference must contain a letter and a digit and have at least four characters. Matching ignores letter case and preserves embedded hyphens and underscores. Repeated copies of the same evidence occupy one retrieval slot. Distinct confirmed examples remain eligible. The harness indexes existing verified examples when it next opens the store. If you correct an example, the next search uses the correction.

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

Set `MEMORY_STATE` to change the database directory or `MEMORY_SOCKET` to change the worker socket. Configure both the hook and MCP process with the same state directory. The default worker timeout is eight seconds. Set `MEMORY_CLASSIFY_TIMEOUT` for slower hardware. The host hook also has a separate timeout.

## Frozen configuration

pebbletrail runs only the configuration in `src/project_memory/frozen-config.json`, `harness-filenames+minilm-l6-guarded`. The file is the only source of these values. Phase 2 of the [plan](https://github.com/okostiuk1992/memory-harness/blob/main/docs/claude-code-plan.md) selected the configuration, and [memory-harness](https://github.com/okostiuk1992/memory-harness) has its evidence.

| Setting | Value |
|---|---|
| `MEMORY_MODE` | `domain` |
| `MEMORY_CLASSIFIER` | `rules-modules` |
| `MEMORY_RETRIEVAL` | `hybrid` |
| `MEMORY_VECTOR_GUARD` | `on` |
| `MEMORY_ADAPTIVE_INITIAL` | `learned` |
| `MEMORY_ADAPTIVE_POLICY` | `ucb` |
| `MEMORY_INITIAL_SKIP` | `empty` |
| `MEMORY_LEARNED_WORDING` | `off` |

You do not need to set these settings. The store refuses another value in the environment or in the settings file, and it names the frozen value.

The keyword rules label each task with a kind and domains. Each task label records its source in `kind_source` and `scope_source`, and `classifier_override` names `rules-modules`. When the keywords find no domain, or only background domains, a Python module whose name matches a domain ID, name, or alias supplies the scope. The label then has `scope_source` set to `module_name`. A filename alone does not establish a domain when the keywords find one.

The first lookup of a task uses the domains of the task. Domain matches raise the rank of a record. When a prompt names several domains, the lookup selects a rule for each domain when available. A shared rule can cover several domains. The UCB policy chooses how many records the first lookup returns. The first lookup skips only when the shipped ranking finds no record. Follow-up searches can name a different domain or search the whole project by a verified reference. Use `@domain(ID)` to request a specific catalog entry. If a search returns an unsuitable rule, Codex can repeat the query with `stuck=true` to request an unseen alternative.

When the shipped ranking finds no record on the first lookup, an embedder fallback delivers the nearest active record if its cosine similarity is at least 0.35. Set `MEMORY_VECTOR_MIN_SIMILARITY` to change this cutoff. The guard skips the fallback when an informative word of the request occurs in an active record. The shipped ranking rejects such a word when it is too common, and the task then usually needs no memory. Stop words, instruction words, file names, and one-letter words do not count. The event history records the similarity of each fallback record in `vector_scores`.

The store keeps one vector for each active record in a sqlite-vec table in its own database. The vector of a record changes in the transaction that verifies, restores, forgets, or supersedes it. When a store opens, it indexes active records without a current vector. If the worker is unavailable, the store indexes the records later.

Set `MEMORY_RECALL_TOKEN_BUDGET` to limit the record list per search. The default is 2,048. The harness uses serialized bytes as a conservative token limit and preserves complete rules and examples. Tool instructions and other Codex input are outside this limit.

A policy that learns needs many judged tasks in the same store. The MemCon paper reports convergence in about 30 episodes per state. Each recorded evaluation starts with an empty store and runs 4 to 7 tasks in it. Thus they measure the ranking rules, not a learned policy.

Codex receives each verified rule with its scope and confirmed example. A matching rule or example reference completes the lookup. Codex can still search for missing requirements, contract changes, or conflicting evidence. The headless runner appends the task ID and verified records to the user request as JSON reference data. The prompt hook uses the same record format. Use `inspect` to retrieve a record's source revision.

A store from an earlier version can hold tasks of other modes. Their records and outcomes stay. A lookup for such a task fails with a message, so start a new task.

## Checks

Run `make test` for lint, type checking, and automated tests. Run `make typecheck` to check the package types.
Run `make lock` after changes to dependency requirements. Run `make build` to create distribution files.
Run `make install-hooks` after `make setup` to enable the checks on each commit.
Run `make pre-commit` to check all tracked files and staged additions. The first run downloads the shared hooks.
Run `make docker-test` to run lint and the automated tests in the locked Linux environment. Docker needs the Compose plugin.
The image build downloads dependencies. The container runs the tests without network access.

## Results

[memory-harness](https://github.com/okostiuk1992/memory-harness) holds the benchmarks, the evaluations, and the recorded results of this package.

`src/project_memory/frozen-config.json` records the frozen configuration: the settings, the model revisions, and the runtime that the comparisons use. It is the only behavior of the package. The memory-harness benchmarks read the file from the installed package. Its commits, tags, and evidence paths refer to the memory-harness repository.
