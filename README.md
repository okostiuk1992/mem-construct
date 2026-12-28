# MemConstruct

**Verified project memory for coding agents.** MemConstruct keeps project rules, examples, and failure causes across tasks. An agent can propose a claim. Only a passing check or a person can confirm it for recall.

[![Get the free MemConstruct Starter Kit on Agensi](https://img.shields.io/badge/Agensi-Get_the_free_Starter_Kit-0b6e63?style=for-the-badge)](https://www.agensi.io/skills/memconstruct-starter-kit)
[![PyPI version](https://img.shields.io/pypi/v/mem-construct)](https://pypi.org/project/mem-construct/)

[Explore the examples](https://okostiuk1992.github.io/mem-construct/) · [Install guide](docs/install.md#quick-install) · [Share memories with a teammate](docs/usage.md#share-selected-memories-with-a-teammate)

## Quick install

**Upgrading from a version before 0.4.0?** [Back up your stores before the first access](docs/install.md#upgrade-to-040). The migration permanently deletes task verdict data.

Install the CLI on macOS or Linux with [uv](https://docs.astral.sh/uv/).

```sh
uv tool install mem-construct
```

You can also use `pipx install mem-construct`.

**Try it first.** Run `memc demo` from any directory. The demo checks a shipping rule in a temporary project.
A second task recalls the rule only after the check passes.

In your Git repository, run `memc init` in a terminal.
The wizard detects coding agents and guides you through your first verified memory.
Run `memc ui` to open the dashboard.

To connect an agent during setup, use `memc init --agent codex`, `memc init --agent claude`, or `memc init --agent antigravity`.
The [install guide](docs/install.md#quick-install) explains agent settings, Python requirements, and optional vector search.

## Six project skills

[Get all six skills in the free MemConstruct Starter Kit on Agensi](https://www.agensi.io/skills/memconstruct-starter-kit).

Run `memc skills install --all` for Codex or Antigravity. Use `memc skills install --all --agent claude` for Claude Code.
See [skill management and MCP previews](docs/install.md#manage-project-skills) for individual installation and updates.

Choose a skill to get instructions for your coding agent. Setup and Onboard can guide installation on macOS or Linux. Recall and Learn need the MemConstruct CLI or MCP server.

| Skill | Try this request |
| --- | --- |
| [Setup](https://agensi.io/skills/memconstruct-setup) | Check this repository and help me set up MemConstruct. |
| [Recall](https://agensi.io/skills/memconstruct-recall) | Find the verified refund rule and compare it with the current tests. |
| [Learn](https://agensi.io/skills/memconstruct-learn) | Submit the rounding rule with the boundary test result for review. |
| [Onboard](https://agensi.io/skills/memconstruct-onboard) | Import our team’s JSONL export and guide me through local review. |
| [Maintain](https://www.agensi.io/skills/memconstruct-maintain) | Review project memory health. |
| [Architecture](https://www.agensi.io/skills/memconstruct-architecture) | Check the refund workflow for dependencies across bounded contexts. |

## Review project architecture

The standalone [Architecture skill](skills/mem-construct-architecture/SKILL.md) reviews code with Domain-Driven Design principles.
It works without a MemConstruct installation. Try this request on MemConstruct itself.

> Trace an imported memory from JSONL to recall. Which context owns verification? Which tests prevent an unverified claim from reaching another task?

The review separates project rules from optional improvements. It requires explicit approval before any changes.
Architecture 1.1 includes a read-only checker for Python, Java, and TypeScript.
Use Python 3.11 or later to check MemConstruct from its repository root.

```sh
python3 -I -B skills/mem-construct-architecture/check_architecture.py src \
  --allow-db 'mem_construct/memory/application/store*.py' \
  --allow-db 'mem_construct/memory/infrastructure/database.py'
```

Add `--changed mem_construct/cli.py` for a quick review of the CLI and its direct dependencies and callers.
Add `--base /path/to/baseline/src` instead to see new findings against another snapshot.
Confirm each finding against project rules. The checker reports possible issues even when it exits successfully.

## How it works

MemConstruct classifies each task with keyword rules and module names. It retrieves records with SQLite full-text search, an embedder fallback, and a fixed lookup rule. MemConstruct runs one configuration, the [frozen configuration](#frozen-configuration). [Related work](https://github.com/okostiuk1992/memory-harness/blob/main/docs/related-work.md) describes which parts of the published methods the harness uses. Each Git repository has one store outside its worktree. Linked worktrees share the store.

MemConstruct 0.6.0 turns on [automatic approval, module placement and domain suggestions](docs/install.md#upgrade-to-060) by default. MemConstruct 0.7.0 turns on [two background domain checks of the UI server](docs/install.md#upgrade-to-070), which send memory text and the start of each committed module without a domain to the judge. In 0.7.1 and later, the module check waits until you turn it on. MemConstruct 0.8.0 changes no default, but [the button that prepares a tidy-up plan sends more data](docs/install.md#upgrade-to-080). For a short path, read the [install guide](docs/install.md) and the [usage guide](docs/usage.md). This README gives all options.
[How MemConstruct works](https://okostiuk1992.github.io/mem-construct/how-it-works.html) explains the whole system, with diagrams and the papers and tools that it uses. Two pages keep the history of the recall configuration: [the freeze of 2026-11-21](https://okostiuk1992.github.io/mem-construct/frozen-2026-11-21.html) and [its change of 2026-11-24](https://okostiuk1992.github.io/mem-construct/frozen-diff.html).

## Install

Use the [quick install](#quick-install) for the published CLI. The following instructions build MemConstruct from source.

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
The package installs the command `mem-construct` and its short name `memc`. Both names run the same program.
The import package is `mem_construct`. The settings use `MEMORY_*` names.
The stores and the worker socket are in `~/.local/state/mem-construct`.
The worker computes the embeddings of the frozen configuration. Install it and start it with these commands.

```sh
make setup EXTRAS=embeddings
poetry run mem-construct download-model
poetry run mem-construct worker
```

`download-model` puts the pinned embedder, `sentence-transformers/all-MiniLM-L6-v2`, in the local Hugging Face cache. The worker does not download files. Keep the worker running while Codex uses memory. The worker serves local requests through a private Unix socket. Model inference works offline after download. If the worker is unavailable, the store uses full-text search only.

Activate `.venv/bin/activate` from this package directory in another terminal. In the target Git repository, run the following commands.

```sh
mem-construct install
mem-construct doctor
```

Open a new Codex session. Use `/hooks` to review and trust the three project memory hooks: the prompt hook, the stop hook, and the push hook. Codex also requires project trust for project MCP configuration. The installer merges its entries into the project configuration. A second install replaces its entries where they are and keeps the order of the other entries. These files hold the path of the harness Python, so Git must not commit them. The installer adds them to `info/exclude` in the shared Git directory. This file applies to every worktree, and Git never commits it. Use `--no-git-exclude` to skip this step. `uninstall` removes the entries of the agents that it removes. The install result and `doctor` list in `not_ignored` each agent file that Git does not ignore. A tracked file stays in this list, because an exclude entry has no effect on it. Run `mem-construct uninstall` to remove the integration.

### Repository settings and worktrees

Linked worktrees share one store, but each worktree needs its own agent files. In a linked worktree, Codex runs the hooks of the main checkout, and only when the worktree also has a `.codex/` folder. Use `--all-worktrees` to install into every worktree of the repository, including the main checkout. When the main checkout has no hooks, `install` and `doctor` show a warning with the fix. In a worktree of a bare repository such as `repo.git`, Codex runs the hooks of the worktree.

```sh
mem-construct catalog-draft > ~/memory/platform-domains.json
mem-construct install --all-worktrees --profile guarded --catalog ~/memory/platform-domains.json
mem-construct doctor
```

`catalog-draft` prints one domain for each source file that Git tracks. A source file passes all of these checks:

1. Git tracks the file. Git ignores build output and dependencies, so they are not source files.
2. Git reads the file as text. A binary file is not a source file.
3. The file name has an extension, and it does not start with a dot.
4. The extension is not a format for documents, data, or configuration: md, rst, txt, adoc, json, yaml, yml, toml, ini, cfg, conf, env, properties, xml, csv, tsv, lock, or svg.
5. The file is not in a folder for tests, documents, migrations, or scripts. It is not a test file or a private file. A test file name starts with `test_`, or it contains `_test.`, `.test.`, or `.spec.`. A private file name starts with `_`.

No check names a programming language, so a file of a new language is a source file. The domain ID is the file name before its first dot. A file in a subpackage gets the subpackage as its parent domain. When two files give the same domain, the draft keeps the first file. The files of the most common extension come first, so the main language of the project keeps its domains. A domain whose ID is the name of a top-level folder with code in its subfolders, for example `extension`, gets `"background": true`. Most tasks in that folder name it. A flat feature folder, such as `billing/billing.go`, keeps a feature domain. Add descriptions and aliases in the words that your tasks use before you install the catalog. The `source` field is a note, and the classifier does not read it. A draft works when each module holds one business area. When a few large modules hold many areas, use the draft only as a list of module names. Write business domains yourself, and keep each module name as an alias of its domain.

Check the catalog after each change:

```sh
mem-construct catalog-check --prompt "Fix the refund rounding."
```

The report names each name or alias that also labels another domain. It also names each overlap that you kept on the **Alias overlaps** tab of the UI, so leave those entries. It compares an ID as a whole: an alias that shares only some words with an ID does not overlap that ID. The name and the aliases of that domain can still overlap. A child alias can contain the words of its parent. The rules then keep the parent only when the prompt names it with other words. A child alias that is part of a parent name takes the prompts of the parent, so the report names it. The report gives the domains of each `--prompt`. It also labels the first prompt of the recent tasks in the store, 50 by default, and lists the prompts that matched no domain. Those prompts show the words that your aliases miss.

Consider `"background": true` for technical layers or data model terms that often match unrelated tasks.
A background domain matches automatically only when no foreground domain matches.
For example, suppose `users`, `clusters`, and `api` are background domains.
“Add an endpoint for the quota of a cluster user” then gets only `quotas`.
With all four domains in the foreground, the first lookup must cover all four.
A task that names only background domains still gets them. A module name in the prompt then also counts.
An alias can include a background domain name because the classifier drops that background match when a foreground domain matches.

`broad_domains` lists each foreground domain that labels at least half of the labeled texts. The texts are the recent task prompts and the candidate and active records. The report needs at least 5 labeled texts. Such a domain usually names the project or a runtime surface, for example `extension`. A project with one main feature can also show its feature domain here. [Preview the effect](docs/usage.md#maintain-the-catalog) before deciding whether to change it.

`crowded_domains` lists each foreground domain that holds at least half of the active records. The report needs at least 5 active records. A task with such a label searches most of the store. Divide the domain by feature, or mark it background.

A record keeps its stored scopes after a catalog change. `background_scoped_records` lists each candidate or active record whose scopes put a background domain beside another domain. A task about the background domain alone then recalls the record. Review `suggested_scopes` against the claim before approving a scope change.

The report also checks the modules of the project. A module is a source file, as `catalog-draft` defines it. `uncovered_modules` lists the tracked modules that no domain ID, name, or alias names. Add the module name as an alias of its domain. A large module can hold the rules of many domains. List such a module or package in the top-level `shared_modules` array of the catalog, and the report leaves it out. A module is also covered when a domain names its package folder. The report compares names without case. It treats each alias in snake_case as a module name. `stale_module_aliases` lists each such alias that names no tracked code file or folder, for example after a rename. A code file passes checks 1 to 4 of `catalog-draft`, so a test or a script also counts. `stale_shared_modules` does the same for `shared_modules`. Run `catalog-check` after you add, rename, or remove a module.

A committed `.memory/domains.json` is the best home for a catalog, because the team reviews it and every worktree gets it. If `MEMORY_CATALOG` points to another file while the repository tracks `.memory/domains.json`, `install` and `doctor` report a warning. Run `install --profile PROFILE --no-catalog` to use the tracked file. The install result and `doctor` show the full command in `command`. Use it when the command is not on your `PATH`.

`--profile` writes `settings.json` in the store folder, next to `store.sqlite3`. The hook, the MCP server, and the CLI read this file in every worktree, including worktrees that you add later. A variable in the process environment overrides the file. The file overrides the [defaults for all projects](docs/usage.md#settings). The MCP server reads the file when it starts, so start a new Codex session after you change the settings. `doctor` shows each setting, its source, and each file value that an environment variable hides.

| Profile | Settings |
|---|---|
| `default` | `MEMORY_SUBMIT_REMINDER=on` and `MEMORY_TASK_SUMMARIES=on`. The frozen configuration applies. |
| `guarded` | `MEMORY_DOMAIN_PROPOSALS=on`, `MEMORY_SUBMIT_REMINDER=on`, and `MEMORY_TASK_SUMMARIES=on`. The frozen configuration applies. |

`MEMORY_DOMAIN_PROPOSALS` is `on` by default, so both profiles ask for domain suggestions. The `guarded` profile also saves the value, so a default for all projects cannot turn it off.

A settings file of an earlier version can also name the settings of the frozen configuration. They load when they have the frozen values. The retired settings `MEMORY_ADAPTIVE_INITIAL`, `MEMORY_ADAPTIVE_POLICY` and `MEMORY_INITIAL_SKIP` load with any value and have no effect. `doctor` warns about a retired setting.

`--catalog` saves the absolute path of the catalog as `MEMORY_CATALOG`. A relative path on the command line starts at the current folder. A later `install --profile` keeps the saved catalog path and formatter, `MEMORY_SOCKET`, `MEMORY_SUMMARY_ON_PUSH`, `MEMORY_AUTO_APPROVE`, `MEMORY_PLACE_MODULES` and the judge settings. The `default` profile also keeps `MEMORY_DOMAIN_PROPOSALS`. Other values that you added to the file, such as `MEMORY_RECALL_TOKEN_BUDGET`, are removed. Use `--no-catalog` to remove the saved catalog path. Before it writes, the installer checks the catalog. It also checks that sqlite-vec loads and that the worker answers an embed request. If a check fails, or one worktree has a conflict, the installer changes no file. If a write fails, the installer restores the files that it changed. `uninstall` removes the hook and MCP entries and keeps the settings file. It creates no file in a worktree without the integration. It removes a file that holds nothing after the removal. A new worktree has no integration until you run `install` in it. `doctor` lists the worktrees without one. It also reports a settings file that it cannot read. It runs the same checks as the installer and lists each problem.

### Command link and reminders

```sh
mem-construct install --link-command
```

`--link-command` adds the links `~/.local/bin/mem-construct` and `~/.local/bin/memc` to the command of this installation. Most shells have this folder on the `PATH`. The result reports `on_path`. The installer refuses to replace a file, or a link to another installation. `uninstall --link-command` removes only the links to this installation. Later, `doctor` reports `command_on_path`: whether `mem-construct` and `memc` on your `PATH` run the same installation as the hooks. If it does not, `command_hint` tells you what to do. For example, it names another installation that takes the name, or a missing `PATH` folder.

`install` also adds `post-merge`, `post-checkout`, and `pre-push` hooks to the shared Git hooks folder, so every worktree gets them. Use `--no-git-hooks` to skip them. After a pull or a branch change, and before a push, a hook runs `mem-construct remind`. That command prints one line only when something waits for you:

```text
mem-construct: 3 candidates to review (mem-construct review); 1 alias proposals (mem-construct aliases list)
```

The line can also name catalog work, open source reviews and changes in a local `.memory/team.jsonl`. `remind` reads the store and the catalog. It never runs a check, because a check can be slow or need services. It creates no store when the repository has none. A hook never makes the Git command fail. The `pre-push` hook does not block the push, because the store stays on your machine.

The installer refuses to replace a hook that it did not write. It also refuses when `core.hooksPath` points outside the Git folder of the repository. Such a folder holds team files or hooks of other repositories. A refusal stops the install before the first write. Add the `remind` line to that hook yourself, and install with `--no-git-hooks`. `uninstall` removes the hooks that install wrote. Use `uninstall --no-git-hooks` to keep them.

Each agent runs the `PostToolUse` hook after shell commands. The hook checks for `git push` in the current repository.
It skips dry runs and pushes that the agent reports as failed. Codex and Claude Code show any pending reminder in `systemMessage`. Antigravity shows no line.
The hook uses the existing store and works independently of the Git hooks.

### Maintain the catalog

Ask [MemConstruct Maintain](skills/mem-construct-maintain/SKILL.md) to “review project memory health” for a report.
The skill asks for explicit approval before each catalog, alias, or memory change.
Separately, agents add the names of their new modules to the catalog file by default. Set [`MEMORY_PLACE_MODULES`](docs/usage.md#settings) to `off` to stop these additions.
Run [`memc domain-health`](docs/usage.md#review-domains-in-the-cli) to inspect all domains and preview priority changes locally.
In the UI, open **Domains** and select [**Tidy up**](docs/usage.md#review-domains-in-the-ui). One plan gathers the catalog changes that the judge suggests, with the effect of each change. You select the changes and apply them. If you keep the memory check selected, the judge then checks the affected memories, and MemConstruct saves the domains that it suggests, with **Undo**. The button that prepares a plan sends the catalog, counts, and the path and the first 200 lines of each module without a domain, and of each module that a suggested change would leave without one, to the judge. The memory check sends the claim, evidence and example of each affected memory.

For a manual review, use the following steps when you change modules or receive a reminder.

1. For candidates to review, run `mem-construct review`.
2. For alias proposals, run `mem-construct aliases list`. Accept or reject each proposal.
3. For modules without a domain, or catalog entries for removed modules, run `mem-construct catalog-check`. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`. You can also place modules and remove the names of removed modules on the **Modules** tab of **Domains** in the UI.
4. For domains that label most tasks, or records that keep a background scope, run `mem-construct catalog-check`. Investigate `broad_domains` and `background_scoped_records` before making changes.
5. After you edit the catalog, run `mem-construct catalog-check --prompt "..."` with the words of a typical task. Read `overlaps` and the domains of each prompt.
6. Commit the catalog changes through a pull request.

### Domain aliases from tasks

The keyword rules label a task with a domain when the prompt contains all words of the domain name or of one of its aliases. A draft catalog has no aliases. The prompt hook adds a request when no domain matched. It adds none when the prompt has fewer than four different words. File names and messages from the agent host, such as a task notification, do not count. To stop these requests, set `MEMORY_DOMAIN_PROPOSALS` to `off`. The request lists the domain IDs. It asks the agent to call the MCP tool `propose_aliases` with 1 to 3 phrases from the prompt, if the prompt names a domain in other business words. The names of functions, files and modules do not qualify. A proposal changes no retrieval until you accept it. An agent `recall` of a task without a domain can also return this request in its `guidance`. This happens after the issue lookup, when the issue text names no domain either. The agent then proposes phrases from the issue text.

```sh
mem-construct aliases list
mem-construct aliases accept 3 5
mem-construct aliases reject 4
mem-construct aliases withdraw 3
```

`accept` keeps the alias in the local store, where recall uses it at once. Run `mem-construct aliases promote --all` to write accepted aliases to the catalog file, or add `--pr` to open a draft pull request. `doctor` shows the number of pending proposals in `pending_aliases`. The store keeps the lowercase words of each phrase. It skips a phrase of generic words and a phrase that the domain already has. It also skips a phrase that overlaps the name or an alias of another domain. Such a phrase would make the keyword rules label two domains. Set `MEMORY_DOMAIN_PROPOSALS` on a settings page, not only in the shell. The MCP server reads the settings files when it starts. It adds the `propose_aliases` tool only when the setting is on. A new setting changes the Codex MCP entry, so run `install` again after you update the harness. Aliases from commit subjects and class names gave many wrong terms on a real repository, so the harness does not generate them.

A prompt that names an issue key, such as `APS-504`, often names no domain. The issue text has the domain words. The project key before the number can be any name of capital letters and digits. The name of a standard, such as `UTF-8` or `SHA-256`, is not an issue key. When such a prompt matches no domain, the prompt hook asks the agent to read the issue. The agent then calls the `recall` tool once with the issue summary and acceptance criteria. The hook sends this request in place of the request for alias proposals. A task without a domain takes the domains of the first agent `recall` that names them. A later prompt does not relabel the task, because a long session can change the topic. Its labels then show `"scope_source": "recall"`. A task with domains keeps the domains of its first prompt.

The issue request also lists the catalog domain IDs. The issue text can have no catalog word. The agent can then add `@domain(ID)` to the recall query to name the domain. The labels of the task then show `"scope_source": "recall_tag"`. A tag with an ID that is not in the catalog gives the error `Unknown domain ID.` An empty catalog gives a request without IDs.

The files that a task changed give its final label. The stop hook labels a task when the task changed or committed files. `submit` labels the task before it records a record without scopes. The files are the changes from the start HEAD of the task to the worktree, and the untracked files that Git does not ignore. A task without a start HEAD uses only the worktree changes. This also applies when the start is not an ancestor of HEAD. The keyword rules read the folder names and the file name without its extension of each path. A domain must be named by at least half of the paths that name a domain. The label keeps at most 3 domains. A task with more than 50 changed files gets no label from them.

- A task without a domain takes these domains, and its labels show `"scope_source": "changed_files"`.
- An agent recall label is provisional. The changed files replace it, and `provisional_scopes` and `provisional_source` keep the replaced label.
- A task with domains from its first prompt keeps them. `changed_scopes` holds the domains of the changed files.

### Submit reminders

The `Stop` hook records task activity and labels the task from changed files.
With `MEMORY_SUBMIT_REMINDER=on`, each prompt asks the agent to submit only knowledge that later tasks need. A routine task needs no decision.
Each task also gets at most one request. After a passing milestone, the stop hook asks for a submission or a reason to skip. If a later prompt comes first, it reminds the agent to submit instead.
The [daily workflow](docs/usage.md#daily-work) explains skip reasons and project counts.
Automatic push drafts can also propose a memory from validation results, change counts, Python declaration names and related claims.
Each submission remains a candidate until you or a check verifies it. [Automatic approval](docs/usage.md#automatic-approval) is on by default for facts and pitfalls that a standard test command confirms.

### Task summaries and memory reviews

With `MEMORY_TASK_SUMMARIES=on`, the hooks track committed changes for the task review.
A commit alone starts no summary draft. You can still update a summary manually.

The judge agent reads the task summary, commits, and transcript excerpts. Your provider receives these excerpts, which can contain sensitive data. Codex runs read-only in a temporary folder, without a shell and without your connected apps. Set `MEMORY_JUDGE_CODEX` to change the default command, `codex`.

To use Claude as the judge, set `MEMORY_JUDGE_PROVIDER` to `claude`. The default is `codex`. The setting applies to each judge, summary, and domain suggestion run. Claude runs `claude --print` in an empty temporary folder with no tools, no settings files, no MCP server, and no saved session. For a review of changed sources or of a failed check, either judge also gets two tools that search and read source files of the latest commit. The provider then receives what the judge reads. `MEMORY_JUDGE_CLAUDE` names the Claude command. The default is `claude` on `PATH`. To choose the model and the reasoning level of the judge, set `MEMORY_JUDGE_CODEX_MODEL`, `MEMORY_JUDGE_CLAUDE_MODEL` and `MEMORY_JUDGE_EFFORT`, or use the settings page. Prefer a judge from another model family than the agent that did the task.

Select **Get a second opinion** to ask Codex or Claude about a candidate or active memory.
The judge can recommend acceptance, request verification or recommend rejection. A recommendation alone never activates a memory.
Review the exact request before sending it. It can contain transcript excerpts, related claims, checks and evidence.
You can include your local note or excerpts from the latest local commit.
If the assessment says **Needs verification** without repository evidence, select **Verify against repository**.
If an assessment says **Needs verification**, you can [give the test to your coding agent](docs/usage.md#give-the-test-to-your-coding-agent).
The agent finds or writes the test. You review it and run the returned `memc check` command to confirm the memory.

MemConstruct accepts the old name `MEMORY_AGENT_VERDICTS` in settings files and environment variables.
Within each source, `MEMORY_TASK_SUMMARIES` takes precedence. Version 1 settings files use the old name for compatibility.
Both profiles enable change tracking and submission reminders by default.

When Codex, Claude Code, or Antigravity pushes, the push hook immediately starts a background draft for the latest task review.
The judge receives task evidence and transcript excerpts without a confirmation prompt. It drafts the summary without changing task domains.
The draft then becomes the task summary, unless the task changed meanwhile. You can undo it on the task. Set `MEMORY_SUMMARY_ON_PUSH` to `off` to disable automatic drafts.
Use **Settings** in `memc ui` to change such a choice for all projects.
While the UI server runs, the judge also checks the domains of memories after a catalog change. This check is on by default. After you turn it on, the judge also suggests a domain for each committed module without one. **Project settings** turns each check on or off for one project. See [what leaves this computer](docs/usage.md#what-leaves-this-computer).
See [task context](docs/usage.md#maintain-context-for-a-long-task).

### Claude Code

Use `--agent claude` for Claude Code, or `--agent all` for Codex, Claude Code, and Antigravity. The default of `install` is `codex`. The default of `uninstall` is `all`, because removal changes only the entries that the installer owns.

```sh
mem-construct install --all-worktrees --agent all --profile guarded --catalog ~/memory/platform-domains.json
```

For Claude Code, the installer writes two files in each worktree:

- The prompt hook, the stop hook, and the push hook go into `.claude/settings.local.json`, the personal settings file.
- The MCP server goes into `.mcp.json`.

The installer keeps the other entries in both files. It owns only the `mem-construct` server entry that has its `MEM_CONSTRUCT_INSTALL` marker. It refuses to replace a different `mem-construct` entry, and `uninstall` keeps that entry. The server entry passes `MEMORY_STATE` to the server, and an empty value selects the default store. Both entries hold the path of the harness Python. If your team commits `.mcp.json`, keep the `mem-construct` entry out of your commits.

Claude Code reloads the hook when the settings file changes. It asks you to approve the `mem-construct` server from `.mcp.json` in the next interactive session. The installer does not approve the server for you. Permission rules for the tools use the new name, for example `mcp__mem-construct__recall`. The hook takes the task ID from `session_id` and the turn from `prompt_id`. Claude Code sends the shell folder as `cwd`. The hook uses its worktree when it belongs to the repository of `CLAUDE_PROJECT_DIR`. Otherwise, the hook uses `CLAUDE_PROJECT_DIR`. `doctor` shows the Codex and the Claude Code state of each worktree. An agent counts as installed when a new install would change nothing.

### Antigravity

Use `--agent antigravity` for Antigravity. `--agent all` also installs it. The installer writes the `mem-construct` hook into `.agents/hooks.json` in each worktree. It keeps the other named hooks of the file, and it refuses to replace a `mem-construct` hook that it did not write.

The `PreInvocation` hook gives the records to the first model call of each turn. The `Stop` hook records task activity. After a normal stop, it can ask the agent once for a missing memory decision or for the domain of a new module. It asks nothing when the user cancels the turn or the turn fails. The push hook starts a summary draft. It shows no line, because a `PostToolUse` hook cannot show one to the user. The hook takes the task ID from `conversationId` and the turn from `initialNumSteps`.

Antigravity has no MCP file in a worktree, so the installer writes a workspace plugin in `.agents/plugins/mem-construct/`. Its `mcp_config.json` starts the `mem-construct` server with `--project` and the worktree path. Its `plugin.json` marks the folder as a plugin. The installer owns only the server entry that has its `MEM_CONSTRUCT_INSTALL` marker, and it refuses a `plugin.json` of another plugin. Antigravity loads the workspace hooks and the plugin only after you trust the folder.

The prompt hook recalls records automatically. The agent can call the local MCP tools of the `mem-construct` server, such as `recall`, `submit`, and `inspect`. A new chat starts a new task by default. Further prompts in the same chat reuse its task ID. A caller can set `MEMORY_TASK` to group prompts explicitly. Use one worktree at a time for such a task, because the task follows the worktree of its latest prompt. The headless runner passes the same context directly through the local Codex CLI.

For long chats, agents can maintain a revisioned task summary and record intermediate milestone assessments. The Tasks page shows this context. Each milestone identifies its summary revision and repository snapshot. See [task context](docs/usage.md#maintain-context-for-a-long-task) for the tools and CLI commands. Summaries and milestones do not become verified memory records.

## Verify and correct knowledge

A candidate stays outside recall until a project verifier or user confirms its claim. Select the check that proves the specific claim. For example, these commands verify memory 4.

```sh
mem-construct list
mem-construct check 4 -- python -m unittest tests.test_refunds
```

```sh
mem-construct recheck
mem-construct stats
```

The `check` command stores its command when the check passes. The `recheck` command runs the stored command again for each active record, or for the IDs that you supply. It runs in the repository root and writes command output to standard error. It prints one JSON result per record and exits with status 1 when a check fails. It saves a result only when tracked files have no uncommitted changes. A recheck of an ID also updates the other active records that share the command. A failed recheck does not change the record. Forget or replace the record after you review the failure. Run `recheck` after a contract change or before a release. Each stored command runs with your permissions, so review it with `inspect` first.

The `stats` command counts the distinct tasks that received each memory. Multiple deliveries to one task count once.

The `report` command summarizes the use of the store from its first task. Run it during a pilot to monitor use and review quality:

```sh
mem-construct report
```

| Section | Contents |
|---|---|
| `tasks` | Tasks, tasks and prompts from the hook, tasks without a domain, and tasks for each domain. `no_domain_with_issue_key` counts tasks without a domain whose first prompt names an issue key. `domains_from_recall` counts tasks that took their domains from an agent recall, with words or a tag. `by_scope_source` counts the tasks for each source of their domains. A task from an older store without a source counts as `none`. `issue_requests_sent` counts the tasks whose first query names an issue key and whose first prompt named no domain. `issue_requests_followed` counts those tasks that then made an agent search. `worked_with_issue_key` counts the tasks that changed or committed files and whose first query names an issue key. Dismissed tasks do not count. `worked_with_issue_key_no_domain` counts those tasks without a domain. `provisional_confirmed` and `provisional_replaced` count the provisional labels that the changed files confirmed or replaced, for each provisional source. A changed-files label confirms a provisional label when they share a domain family. `prompt_label_disagreed` counts the tasks whose changed files name no domain family of the first prompt. |
| `retrieval` | Hook lookups, hook lookups that delivered a record, agent searches, tasks with more than one agent search, and active records that no lookup delivered. `hook_lookups_counted` counts hook lookups with a stored in-scope count. Lookups of an older store have no count. `hook_lookups_with_in_scope_records` counts the lookups that had an active record in scope. A lookup with domains has the records of their domain families in scope. A lookup without a domain has each active record in scope. `hook_misses` counts those lookups that delivered no record. |
| `records` | Records for each status, accepted and rejected candidates, the acceptance rate, and active records with a stored check. `without_domain` counts the candidate and active records with the scope `unknown`. |
| `reminders` | The prompt and stop hooks count reminders once per task. Only explicit submissions count as responses. |
| `aliases` | Alias proposals for each status. |

An accepted record has a proof. A rejected record is a candidate that you forgot, for example with `r` in `review`. The store keeps no time of each event, so the counts are totals. Save each report and compare it with the previous report.

Use `verify ID 'evidence'` for an explicit user verdict. Add `--replaces OLD_ID` to supersede an older record. Use `scope ID DOMAIN_ID` to correct its scope. The CLI also supports `pin`, `unpin`, `forget`, `restore`, and `trace`. Forgetting removes a record from retrieval and preserves its audit history.

Use `review` to decide on the candidates one by one:

```sh
mem-construct review
```

For each candidate, `review` shows the claim, the evidence, the proposed example, and the proposed check. Press `c` to run an available executable check. For manual steps, verify the claim yourself and press `a` to enter proof. If the check passes, the record becomes active and the harness keeps the check for `recheck`. Press `a` to accept the record with your own proof. Press `e` to change the example, `d` to change the domains, `r` to reject the record, `s` to skip it, or `q` to stop. A business rule becomes active only with an example that you accept.

An agent proposes a check with the `check` argument of the MCP tool `submit`, as an argument list. The CLI takes `submit --check-command`. The harness stores the command. It runs when you press `c` in `review`. By default, MemConstruct also runs an allowed test command of a new fact or pitfall after an agent stops. See [automatic approval](docs/usage.md#automatic-approval). The command runs without a shell, in the worktree root. The store refuses a check with a control character. `review` shows each other control character of the agent text as an escape sequence. If another process decides on a record while `review` waits, `review` changes nothing on that record.

Use `--line PATH TEXT` to name a source line that the claim depends on. The review flags the memory when a commit removes the line.
Use `--replaces ID REASON` to name a memory that the claim replaces. The approval of the new memory retires it. The MCP argument is `replaces`.
`submit` refuses a claim whose text says that it replaces a memory, such as “This replaces memory 46”, when `--replaces` does not list that memory. List the memory with a reason, and remove the ID from the text.
Use `--applies-when` and `--exceptions` to include conditions and exceptions in the claim.
Use `--rationale` for a reason that the evidence supports.
The MCP tool `submit` accepts `applies_when`, `exceptions`, and `rationale`.
Reviewers see the complete claim. The rationale stays with the evidence for inspection.
If the task has no domain, MemConstruct checks the claim and then the example for catalog terms.
An explicit scope takes priority. For existing unclassified memories, select **Edit** to review the suggested domains.

Review compares each candidate with active memories. Similar wording can indicate a duplicate, a conflict, or a complementary rule.
Compare conditions and examples before accepting a candidate. MemConstruct never merges these suggestions automatically.
Use `memc inspect ID` to read the evidence, review history, saved check, source information, and possible relationships.
The **No saved check** filter lists active memories without a reusable verification command.

### Notes for agents

To add a note, select **Edit** on a candidate or an active memory. For a candidate, expand **Advanced**.
Enter up to 240 characters. Save an empty note to remove it.
A note belongs to one local memory. Team exports exclude notes. A replacement has its own note.
Agents can receive notes during recall and inspection. Omit secrets.
Notes provide unverified context. They cannot verify a claim or affect search ranking.
The prompt hook sends notes by memory ID in `user_notes`. MCP and CLI recall use `user_note` on each record.
Complete claims and examples have priority. If a note does not fit, use `inspect` for the IDs in `omitted_note_ids`.

### Rules and failure causes

Submit a verified failure cause with `--kind pitfall`. For example, a fresh checkout can leave a helper function unchanged that the task must also update. A pitfall needs verification before recall, the same as other records.

Submit business rules with `--kind rule`. An agent can propose an input and expected result with `--example`. A verifier must confirm the example before Codex can retrieve the rule. Review the proposed example with `inspect ID`. Supply the example that the verifier actually checked.

```sh
mem-construct check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary
```

Search matches the verified claim and its confirmed example. An exact reference in a confirmed example takes priority over general wording and inferred scope. The reference must contain a letter and a digit and have at least four characters. Matching ignores letter case and preserves embedded hyphens and underscores. Repeated copies of the same evidence occupy one retrieval slot. Distinct confirmed examples remain eligible. The harness indexes existing verified examples when it next opens the store. If you correct an example, the next search uses the correction.

If Codex retries a prompt event, the hook follows any verified replacement and omits forgotten records. The event history preserves the original delivery.

If your store predates 0.4.0, [stop agents and back up the state directory](docs/install.md#upgrade-to-040).
The first access with 0.4.0 or later permanently deletes task verdicts, verdict proposals, verdict history and associated token costs.
The migration preserves tasks, summaries, milestones, memory proofs and memory review history.
The CLI no longer accepts `outcome` or `verdicts`.

## Web UI

`memc ui` starts a local web server and opens a page in your browser. The page manages the stores of all repositories on this machine.

```sh
memc ui
memc ui --no-browser --port 8765
memc ui --benchmark-report ~/memory-harness/runs/report/index.html
```

| Page | Contents |
|---|---|
| Overview | Review pending memories, alias proposals and recent tasks across visible projects or in one repository. |
| Memories | Open **To review** to compare candidates, inspect evidence and verify, reject or postpone a memory. Open **Needs attention** to decide on active memories with a problem, and to [review source changes by commit](docs/usage.md#review-changes-by-commit). Select an active memory to inspect its proof, add a local note or propose a revision. |
| [Domains](docs/usage.md#maintain-the-catalog) | Decide on alias proposals, promote accepted aliases, and apply one plan of catalog changes in **Tidy up**. Read the terms and the activity of each domain. Choose the domains of modules, and keep or fix alias overlaps by hand. |
| Team sharing | Preview team memories from Git or a JSONL file. Choose the memories to export. |
| Tasks | Open **Summary**, **Proposed memories** or **History** to review work, verify candidates or inspect milestones and commits. |
| Recall explorer | Try a prompt on a temporary copy of the store, and see which memories it would deliver. |
| Health center | See the background signals: failed checks, changed sources, catalog changes, domain checks of candidates, and memories without a recall or a check. Check the evidence files. |
| Metrics | An overview, the tasks that received each record, and **Metric details**. The `stats` command counts tasks per memory. |
| Activity | The events of the store, with filters. |
| Project settings | The automation of one project, its agent setup and its diagnostics. |

Open the project list in the header and select **All projects** to return to the workspace. Use **Settings** to change the [defaults for all projects](docs/usage.md#settings). See the [usage guide](docs/usage.md) for navigation and review shortcuts.

### Agent Sessions

[Agent Sessions](https://github.com/okostiuk1992/agent-sessions) is a local page for recent Claude Code, Codex and Antigravity chats on a Mac.
Connect it to review a chat and its memories. See [Review a chat with Agent Sessions](docs/usage.md#review-a-chat-with-agent-sessions).

### Menu bar app

On macOS, `make tray` builds `MemConstruct.app` in `/Applications` and starts it now and at each login. The app needs the Xcode Command Line Tools. It runs `memc ui --no-browser --stop-with-stdin` in the background and shows an icon in the menu bar. The server stops when the app stops, also after a crash. If you set `MEMC` for `install.sh`, that `memc` must support `ui --stop-with-stdin`. Next to the icon, a colored count shows each kind of work that waits: **To review**, **Needs attention** and **Aliases**. The **Needs attention** count can lag a commit or a catalog edit by up to a minute. The menu lists the projects with work. It also lists projects with updates to make in the domain catalog under **Modules**, and projects with changes of a tidy-up plan under **Tidy-up changes**. The icon shows no count for these two. Select a project to open its page. Run `macos/install.sh remove` to remove the app and its login item. The app writes errors to `~/Library/Logs/MemConstruct.log`.

Each store records its repository in the file `project.json` when a task starts and when `install` runs. The record names the main worktree, so all worktrees write the same record. A store from an earlier version shows its digest until its next task. The UI cannot open that store, because its repository is unknown. The UI applies the repository settings of each store while it reads or changes that store.

The server listens on `127.0.0.1` only. The address that `memc ui` prints contains a random token for the session. The server refuses each request without the token. It also refuses a request whose `Host` or `Origin` header names another server. Keep the address private. Press Ctrl+C to stop the server.

The UI does not run checks. For an active memory, it shows a `memc check` or `memc recheck` command that you copy and run in a terminal in the project. The command runs with your permissions, so read it first.

The **Metrics** page shows only the data of the store. The benchmark results are in [memory-harness](https://github.com/okostiuk1992/memory-harness). To link its report, run `make final-report` in memory-harness. Then start the UI with `--benchmark-report` and the path of `runs/report/index.html`. The report opens in a sandbox, so it cannot use the API of the UI.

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

A catalog can also have two optional top-level arrays beside `version` and `domains`:

```json
{
  "shared_modules": ["utils"],
  "kept_overlaps": [
    {"domain": "jobs", "alias": "sync_nextiva", "also_labels": "telephony"}
  ]
}
```

`shared_modules` lists the modules that hold the rules of many domains, so `catalog-check` does not ask for their domain.
`kept_overlaps` lists the alias overlaps that the team decided to keep. Each entry has the `domain`, its `alias`, and the other domain that the alias `also_labels`. **Share in the catalog file** on the **Alias overlaps** tab of the UI writes these entries.
MemConstruct refuses a catalog in which one of these arrays has another form.

Use an explicit label such as `@domain(refunds)` in a prompt to override inferred scope. A record can carry multiple IDs. Use `project` for an explicitly project-wide claim or `unknown` for uncertain scope. Domain matches boost ranking. Other records remain eligible through full-text search.

Set `MEMORY_STATE` to change the database directory or `MEMORY_SOCKET` to change the worker socket. Configure both the hook and MCP process with the same state directory. The default worker timeout is eight seconds. Set `MEMORY_CLASSIFY_TIMEOUT` for slower hardware. The host hook also has a separate timeout.

## Frozen configuration

MemConstruct runs only the configuration in `src/mem_construct/frozen-config.json`, `harness-filenames+minilm-l6-guarded`. The file is the only source of these values. Phase 2 of the [plan](https://github.com/okostiuk1992/memory-harness/blob/main/docs/claude-code-plan.md) selected the configuration, and [memory-harness](https://github.com/okostiuk1992/memory-harness) has its evidence.

| Setting | Value |
|---|---|
| `MEMORY_MODE` | `domain` |
| `MEMORY_CLASSIFIER` | `rules-modules` |
| `MEMORY_RETRIEVAL` | `hybrid` |
| `MEMORY_VECTOR_GUARD` | `on` |
| `MEMORY_FIRST_LOOKUP_MARGIN` | `1.25` |
| `MEMORY_LEARNED_WORDING` | `off` |

You do not need to set these settings. The store refuses another value in the environment or in the settings file, and it names the frozen value.

The keyword rules label each task with a kind and domains. Each task label records its source in `kind_source` and `scope_source`, and `classifier_override` names `rules-modules`. When the keywords find no domain, or only background domains, a Python module whose name matches a domain ID, name, or alias supplies the scope. The label then has `scope_source` set to `module_name`. A filename alone does not establish a domain when the keywords find one.

A lookup uses the domains of the task. Domain matches raise the rank of a record. When a prompt names several domains, the lookup selects a rule for each domain when available. A shared rule can cover several domains. Each lookup returns the best ranked record, or one record for each domain. It adds up to two more records within the score margin. A later record stays when it matches at least as many references as the first record, and its score times 1.25 reaches the first score. It skips only when the shipped ranking finds no record. A follow-up search uses the same rule. Follow-up searches can name a different domain or search the whole project by a verified reference. Use `@domain(ID)` to request a specific catalog entry. If a search returns an unsuitable rule, Codex can repeat the query with `stuck=true`. For a lookup that names several domains, MemConstruct tries to cover each domain within the byte limit. For other lookups with `stuck=true`, MemConstruct selects up to two ranked records before it adds source parts. A retry of the same query prefers records that the task has not seen.

When the shipped ranking finds no record on the first lookup, an embedder fallback delivers the nearest active record if its cosine similarity is at least 0.35. Set `MEMORY_VECTOR_MIN_SIMILARITY` to change this cutoff. The guard skips the fallback when an informative word of the request occurs in an active record. The shipped ranking rejects such a word when it is too common, and the task then usually needs no memory. Stop words, instruction words, file names, and one-letter words do not count. The event history records the similarity of each fallback record in `vector_scores`.

The store keeps one vector for each active record in a sqlite-vec table in its own database. The vector of a record changes in the transaction that verifies, restores, forgets, or supersedes it. When a store opens, it indexes active records without a current vector. If the worker is unavailable, the store indexes the records later.

Set `MEMORY_RECALL_TOKEN_BUDGET` to limit the record list per search. The default is 2,048. The harness uses serialized bytes as a conservative token limit and preserves complete rules and examples. Tool instructions and other Codex input are outside this limit.

A record can name a source document and its part number, for example one part of a past conversation. When a search delivers a record with a source, it also delivers the other active parts of that source, in part order. Then it adds the source that the first source links to, for example a later conversation that amends it. The link rule ranks the other sources with BM25 and needs a score of at least 1.5 times the next score. A delivery with sources holds at most 8,192 serialized bytes. Records without a source keep the 2,048-byte limit.

Until 2026-12-13, a UCB policy adapted from MemCon chose the action of a follow-up search from task verdicts. In interactive use almost every verdict is a pass, so the policy had no signal and rotated through its actions.

Codex receives each verified rule with its scope and confirmed example. A matching rule or example reference completes the lookup. Codex can still search for missing requirements, contract changes, or conflicting evidence. The headless runner appends the task ID and verified records to the user request as JSON reference data. The prompt hook uses the same record format. Use `inspect` to retrieve a record's source revision.

A store from an earlier version can hold tasks of other modes. Their memory records stay. A lookup for such a task fails with a message, so start a new task.

## Checks

Run `make test` for lint, type checking, and automated tests. Run `make typecheck` to check the package types.
`make test` also runs the browser tests of the landing page and the UI when Node.js can load `playwright-core`. Without it, the run names the skip. `make test-landing` runs only these tests and needs Chrome. A GitHub workflow runs them on each push to `main` and on each pull request.
`make test` runs the tests in one process for each processor core, and shows the output of a failed part only. Run `make test JOBS=1` to run them in one process with the name of each test.
Run `make lock` after changes to dependency requirements. Run `make build` to create distribution files.
Run `make install-hooks` after `make setup` to enable the checks on each commit.
Run `make pre-commit` to check all tracked files and staged additions. The first run downloads the shared hooks.
Run `make docker-test` to run lint and the automated tests in the locked Linux environment. Docker needs the Compose plugin.
The image build downloads dependencies. The container runs the tests without network access.

## Results

[memory-harness](https://github.com/okostiuk1992/memory-harness) holds the benchmarks, the evaluations, and the recorded results of this package.

`src/mem_construct/frozen-config.json` records the frozen configuration: the settings, the model revisions, and the runtime that the comparisons use. It is the only behavior of the package. The memory-harness benchmarks read the file from the installed package.
All freeze tags and the paths in the top-level `evidence` section refer to memory-harness.
In the 2026-11-21 and 2026-11-24 entries, `code_commit` refers to memory-harness.
From 2026-11-27 onward, including the current freeze, it refers to MemConstruct. The `post_freeze` entry distinguishes subsequent MemConstruct changes from the memory-harness audit.
