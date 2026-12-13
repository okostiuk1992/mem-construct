# MemConstruct

**Verified project memory for coding agents.** MemConstruct keeps project rules, examples, and failure causes across tasks. An agent can propose a claim. Only a passing check or a person can confirm it for recall.

[![Get the free MemConstruct Starter Kit on Agensi](https://img.shields.io/badge/Agensi-Get_the_free_Starter_Kit-0b6e63?style=for-the-badge)](https://www.agensi.io/skills/memconstruct-starter-kit)
[![PyPI version](https://img.shields.io/pypi/v/mem-construct)](https://pypi.org/project/mem-construct/)

[Explore the examples](https://okostiuk1992.github.io/mem-construct/) · [Install guide](docs/install.md#quick-install) · [Share memories with a teammate](docs/usage.md#share-selected-memories-with-a-teammate)

## Quick install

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

For a short path, read the [install guide](docs/install.md) and the [usage guide](docs/usage.md). This README gives all options.
[How MemConstruct works](https://okostiuk1992.github.io/mem-construct/how-it-works.html) explains the whole system, with diagrams and the papers and tools that it uses. [The freeze of 2026-11-21](https://okostiuk1992.github.io/mem-construct/frozen-2026-11-21.html) records the previous frozen configuration, and [the freeze comparison](https://okostiuk1992.github.io/mem-construct/frozen-diff.html) shows what changed.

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

Linked worktrees share one store, but Codex reads `.codex/` in each worktree. Use `--all-worktrees` to install into every worktree of the repository.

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

The report names each ID, name, or alias that also labels another domain. A child alias can contain the words of its parent. The rules then keep the parent only when the prompt names it with other words. A child alias that is part of a parent name takes the prompts of the parent, so the report names it. The report gives the domains of each `--prompt`. It also labels the first prompt of the recent tasks in the store, 50 by default, and lists the prompts that matched no domain. Those prompts show the words that your aliases miss.

Consider `"background": true` for technical layers or data model terms that often match unrelated tasks.
A background domain matches automatically only when no foreground domain matches.
For example, suppose `users`, `clusters`, and `api` are background domains.
“Add an endpoint for the quota of a cluster user” then gets only `quotas`.
With all four domains in the foreground, the first lookup must cover all four.
A task that names only background domains still gets them. A module name in the prompt then also counts.
An alias can include a background domain name because the classifier drops that background match when a foreground domain matches.

`broad_domains` lists each foreground domain that labels at least half of the labeled texts. The texts are the recent task prompts and the candidate and active records. The report needs at least 5 labeled texts. Such a domain usually names the project or a runtime surface, for example `extension`. A project with one main feature can also show its feature domain here. [Preview the effect](docs/usage.md#maintain-the-catalog) before deciding whether to change it.

A record keeps its stored scopes after a catalog change. `background_scoped_records` lists each candidate or active record whose scopes put a background domain beside another domain. A task about the background domain alone then recalls the record. Review `suggested_scopes` against the claim before approving a scope change.

The report also checks the modules of the project. A module is a source file, as `catalog-draft` defines it. `uncovered_modules` lists the tracked modules that no domain ID, name, or alias names. Add the module name as an alias of its domain. A large module can hold the rules of many domains. List such a module or package in the top-level `shared_modules` array of the catalog, and the report leaves it out. A module is also covered when a domain names its package folder. The report compares names without case. It treats each alias in snake_case as a module name. `stale_module_aliases` lists each such alias that names no tracked code file or folder, for example after a rename. A code file passes checks 1 to 4 of `catalog-draft`, so a test or a script also counts. `stale_shared_modules` does the same for `shared_modules`. Run `catalog-check` after you add, rename, or remove a module.

A committed `.memory/domains.json` is the best home for a catalog, because the team reviews it and every worktree gets it. If `MEMORY_CATALOG` points to another file while the repository tracks `.memory/domains.json`, `install` and `doctor` report a warning. Run `install --profile PROFILE --no-catalog` to use the tracked file. The install result and `doctor` show the full command in `command`. Use it when the command is not on your `PATH`.

`--profile` writes `settings.json` in the store folder, next to `store.sqlite3`. The hook, the MCP server, and the CLI read this file in every worktree, including worktrees that you add later. A variable in the process environment overrides the file. The MCP server reads the file when it starts, so start a new Codex session after you change the settings. `doctor` shows each setting, its source, and each file value that an environment variable hides.

| Profile | Settings |
|---|---|
| `default` | `MEMORY_SUBMIT_REMINDER=on` and `MEMORY_AGENT_VERDICTS=on`. The frozen configuration applies. |
| `guarded` | `MEMORY_DOMAIN_PROPOSALS=on`, `MEMORY_SUBMIT_REMINDER=on`, and `MEMORY_AGENT_VERDICTS=on`. The frozen configuration applies. |

A settings file of an earlier version can also name the settings of the frozen configuration. They load when they have the frozen values or the retired value `MEMORY_ADAPTIVE_POLICY=ucb`. `doctor` warns about a retired value.

`--catalog` saves the absolute path of the catalog as `MEMORY_CATALOG`. A relative path on the command line starts at the current folder. A later `install --profile` keeps the saved catalog path and `MEMORY_SOCKET`. Use `--no-catalog` to remove the saved catalog path. Before it writes, the installer checks the catalog. It also checks that sqlite-vec loads and that the worker answers an embed request. If a check fails, or one worktree has a conflict, the installer changes no file. If a write fails, the installer restores the files that it changed. `uninstall` removes the hook and MCP entries and keeps the settings file. It creates no file in a worktree without the integration. It removes a file that holds nothing after the removal. A new worktree has no integration until you run `install` in it. `doctor` lists the worktrees without one. It also reports a settings file that it cannot read. It runs the same checks as the installer and lists each problem.

### Command link and reminders

```sh
mem-construct install --link-command
```

`--link-command` adds the links `~/.local/bin/mem-construct` and `~/.local/bin/memc` to the command of this installation. Most shells have this folder on the `PATH`. The result reports `on_path`. The installer refuses to replace a file, or a link to another installation. `uninstall --link-command` removes only the links to this installation. Later, `doctor` reports `command_on_path`: whether `mem-construct` and `memc` on your `PATH` run the same installation as the hooks. If it does not, `command_hint` tells you what to do. For example, it names another installation that takes the name, or a missing `PATH` folder.

`install` also adds `post-merge`, `post-checkout`, and `pre-push` hooks to the shared Git hooks folder, so every worktree gets them. Use `--no-git-hooks` to skip them. After a pull or a branch change, and before a push, a hook runs `mem-construct remind`. That command prints one line only when something waits for you:

```text
mem-construct: 3 candidates to review (mem-construct review); 1 alias proposals (mem-construct aliases list)
```

The line can also name modules without a domain, catalog entries for removed modules, and saved checks that ran 20 or more commits ago. `remind` reads the store and the catalog. It never runs a check, because a check can be slow or need services. It creates no store when the repository has none. A hook never makes the Git command fail. The `pre-push` hook does not block the push, because the store stays on your machine.

The installer refuses to replace a hook that it did not write. It also refuses when `core.hooksPath` points outside the Git folder of the repository. Such a folder holds team files or hooks of other repositories. A refusal stops the install before the first write. Add the `remind` line to that hook yourself, and install with `--no-git-hooks`. `uninstall` removes the hooks that install wrote. Use `uninstall --no-git-hooks` to keep them.

When an agent pushes, the agent sees the `pre-push` output, but you do not. For that case, `install` adds a push hook to the agent configuration. It is a `PostToolUse` hook on the `Bash` tool. After a command that runs `git push`, also after `&&`, `;`, or on a later line of the same input, it returns the reminder line as `systemMessage`, and the agent shows that message to you. Claude Code runs the hook only for `Bash(git push *)`. Codex has no such filter, so the hook runs after each shell command and returns at once for other commands. The push hook creates no store. It does not need the Git hooks.

### Maintain the catalog

Ask [MemConstruct Maintain](skills/mem-construct-maintain/SKILL.md) to “review project memory health” for a report.
The agent needs explicit approval for each catalog, alias, or memory change.
Run [`memc domain-health`](docs/usage.md#review-domains-in-the-cli) to inspect all domains and preview priority changes locally.

For a manual review, use the following steps when you change modules or receive a reminder.

1. For candidates to review, run `mem-construct review`.
2. For alias proposals, run `mem-construct aliases list`. Accept or reject each proposal.
3. For modules without a domain, or catalog entries for removed modules, run `mem-construct catalog-check`. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
4. For domains that label most tasks, or records that keep a background scope, run `mem-construct catalog-check`. Investigate `broad_domains` and `background_scoped_records` before making changes.
5. After you edit the catalog, run `mem-construct catalog-check --prompt "..."` with the words of a typical task. Read `overlaps` and the domains of each prompt.
6. Commit the catalog changes through a pull request.

### Domain aliases from tasks

The keyword rules label a task with a domain when the prompt contains all words of the domain name or of one of its aliases. A draft catalog has no aliases. With `MEMORY_DOMAIN_PROPOSALS=on`, the prompt hook adds a request when no domain matched. The request lists the domain IDs. It asks the agent to call the MCP tool `propose_aliases` with 1 to 3 phrases from the prompt, if the work belongs to a domain. A proposal changes no retrieval until you accept it. An agent `recall` of a task without a domain can also return this request in its `guidance`. This happens after the issue lookup, when the issue text names no domain either. The agent then proposes phrases from the issue text.

```sh
mem-construct aliases list
mem-construct aliases accept 3 5
mem-construct aliases reject 4
```

`accept` adds the alias to the catalog that is in effect. A catalog in the repository changes in the current worktree only, so commit it to share the alias. `doctor` shows the number of pending proposals in `pending_aliases`. The store keeps the lowercase words of each phrase. It skips a phrase of generic words and a phrase that the domain already has. It also skips a phrase that overlaps the name or an alias of another domain. Such a phrase would make the keyword rules label two domains. Set `MEMORY_DOMAIN_PROPOSALS` through the profile, not only in the shell. The MCP server reads the settings file when it starts, and it adds the `propose_aliases` tool only when the setting is on. A new setting changes the Codex MCP entry, so run `install` again after you update the harness. Aliases from commit subjects and class names gave many wrong terms on a real repository, so the harness does not generate them.

A prompt that names an issue key, such as `APS-504`, often names no domain. The issue text has the domain words. The project key before the number can be any name of capital letters and digits. The name of a standard, such as `UTF-8` or `SHA-256`, is not an issue key. When such a prompt matches no domain, the prompt hook asks the agent to read the issue. The agent then calls the `recall` tool once with the issue summary and acceptance criteria. The hook sends this request in place of the request for alias proposals. A task without a domain takes the domains of the first agent `recall` that names them. A later prompt does not relabel the task, because a long session can change the topic. Its labels then show `"scope_source": "recall"`. A task with domains keeps the domains of its first prompt.

The issue request also lists the catalog domain IDs. The issue text can have no catalog word. The agent can then add `@domain(ID)` to the recall query to name the domain. The labels of the task then show `"scope_source": "recall_tag"`. A tag with an ID that is not in the catalog gives the error `Unknown domain ID.` An empty catalog gives a request without IDs.

The files that a task changed give its final label. The stop hook labels a task when the task changed or committed files. `submit` labels the task before it records a record without scopes. The files are the changes from the start HEAD of the task to the worktree, and the untracked files that Git does not ignore. A task without a start HEAD uses only the worktree changes. This also applies when the start is not an ancestor of HEAD. The keyword rules read the folder names and the file name without its extension of each path. A domain must be named by at least half of the paths that name a domain. The label keeps at most 3 domains. A task with more than 50 changed files gets no label from them.

- A task without a domain takes these domains, and its labels show `"scope_source": "changed_files"`.
- An agent recall label is provisional. The changed files replace it, and `provisional_scopes` and `provisional_source` keep the replaced label.
- A task with domains from its first prompt keeps them. `changed_scopes` holds the domains of the changed files.

### Submit reminders

The installer adds a stop hook next to the prompt hook. The agent runs it when it is about to end a turn. With `MEMORY_SUBMIT_REMINDER=on`, the hook keeps the agent working once with a short request. The request asks the agent to submit a new convention, business rule, or failure cause that a test or command proved in this task. It asks for the test command as the check. If the agent has nothing to submit, it stops.

The hook sends the request at most once for each task. It sends it only when all of these conditions are true:

- The prompt hook started the task in the store.
- The task submitted no record.
- The task changed the worktree, or the task committed. Edits that existed before its first prompt do not count when the store recorded that prompt's contents. The agent files of the installer do not count, because Git ignores them. An edit of the domain catalog does not count, because MemConstruct writes it when an alias is accepted.
  A task committed when HEAD has new commits on top of the HEAD where the task started. A pull or a checkout that moves HEAD forward from the start also counts. A checkout of a branch without the start HEAD does not count.
- The agent did not continue because of an earlier stop hook.

A submission is a candidate, so it waits for `review` like other candidates. The setting is `on` by default, and both profiles write it to the settings file. Set it to `off` in the settings file to stop the request. The store keeps each sent request in the `submit_reminders` table, and the start HEAD of each task in the `task_heads` table. Codex 0.171 and Claude Code use the same `Stop` hook contract. An earlier install has no stop hook, so `doctor` shows the agent as not installed until you run `install` again.

### Task verdicts

A verdict adds the task to the pass rate of each memory that the task received, so an agent cannot record or propose one. The agent that did the task does not judge its own work. The judge agent proposes a verdict only when you ask for it.

With `MEMORY_AGENT_VERDICTS=on`, the hooks capture change reviews. The stop hook asks for a review summary at the end of a prompt that commits changed contents. The agent gives the tests or commands that it ran and their results. A prompt that edits files without a commit requests nothing. Its changes wait for the prompt that commits them. A commit of contents that preceded the task, or of contents that a review already covers, requests no summary. A change that you commit outside the conversation also requests none.

A later commit to a pending change requests an updated summary. A turn in which the agent saved the summary of the review after its last commit gets no request. Each turn records the summary revision when it starts. Each summary records the HEAD of the task worktree. A commit after the summary keeps the request. A conversation keeps one review until you decide its verdict. After that decision, a prompt that commits new changes opens a separate review in the same conversation. Each review keeps its own evidence and decision. The agent puts the review summary under the review ID in the stop reply.

Summary requests work independently of `MEMORY_SUBMIT_REMINDER`. When both settings are on, one stop reply can contain both requests.

A proposed verdict changes no pass rate until you decide. Review it on the **Task verdicts** page of the UI, or with the `verdicts` command:

```sh
mem-construct verdicts list
mem-construct verdicts request TASK
mem-construct verdicts confirm TASK
mem-construct verdicts change TASK 'What you checked.'
mem-construct verdicts reject TASK
```

`request` asks the judge agent to judge a task that has no verdict and no pending proposal. The judge reads the first query, the commits since the task started, and an excerpt of the task transcripts. The excerpt holds up to 80,000 characters. It keeps the user requests and the agent answers first, each clipped to 2,000 characters. The latest tool lines fill the rest of the space. With Codex, it runs `codex exec` read-only in an empty temporary folder, with `--ephemeral`, `--ignore-user-config`, and `--ignore-rules`. So it loads no project hook and no MCP server. Its answer becomes a pending proposal. The answer gives a reason, one sentence that names the requirement or check that decides the verdict. The **Task verdicts** page shows the reason above the evidence, and the decision history keeps it. A proposal from an earlier version has no reason. Your Codex provider receives the excerpt, and a transcript can hold sensitive data. `MEMORY_JUDGE_CODEX` names the Codex command. The default is `codex` on `PATH`.

To use Claude as the judge, set `MEMORY_JUDGE_PROVIDER` to `claude`. The default is `codex`. The setting applies to each judge, summary, and domain suggestion run. Claude runs `claude --print` in an empty temporary folder with no tools, no settings files, no MCP server, and no saved session. Your Claude provider then receives the excerpt. `MEMORY_JUDGE_CLAUDE` names the Claude command. The default is `claude` on `PATH`. Prefer a judge from another model family than the agent that did the task.

The **Task verdicts** page has the same action. It shows the command first, and it runs only after you confirm.

The **To review** tab of the **Memories** page has a similar action for a candidate record. The judge agent reads the claim, the evidence of the submitter, the proposed example and check, the commits, and the same transcript excerpt of the task. It proposes accept or reject with a reason, one sentence that names what decides it, and its evidence. The page and the review history show the reason above the evidence. The judge does not read the repository. The proposal is advice and changes no record. The candidate stays out of recall until you accept it or its check passes. The store keeps the proposal in the `proposed_reviews` table.

`confirm` records the proposed verdict. Your evidence replaces the evidence of the judge when you give it. `change` records the opposite verdict and needs your evidence. `reject` records no verdict. A new judge run replaces the proposal until you decide. The store does not run the proposed check. Run it yourself before you confirm. The `verdict_proposals` section of `report` shows the agreement rate, which is confirmed verdicts divided by decided proposals.

The setting keeps its earlier name, so settings files from earlier versions still load. It is `on` by default, and both profiles write it to the settings file. To turn it off, set `"MEMORY_AGENT_VERDICTS": "off"` in the `settings` object of the settings file. Then start a new agent session. When both stop hook settings are `off`, the hook sends nothing. It still records the stop and labels the task from its changed files.

After an agent push, the judge agent drafts a summary of the latest review and suggests its catalog domains when the turn ends. You apply or discard the summary and confirm the domains. The judge then receives task transcripts without a prompt. To turn this off, set `"MEMORY_SUMMARY_ON_PUSH": "off"` in the `settings` object of the settings file. See [task context](docs/usage.md#maintain-context-for-a-long-task).

### Claude Code

Use `--agent claude` for Claude Code, or `--agent all` for Codex, Claude Code, and Antigravity. The default of `install` is `codex`. The default of `uninstall` is `all`, because removal changes only the entries that the installer owns.

```sh
mem-construct install --all-worktrees --agent all --profile guarded --catalog ~/memory/platform-domains.json
```

For Claude Code, the installer writes two files in each worktree:

- The prompt hook, the stop hook, and the push hook go into `.claude/settings.local.json`, the personal settings file.
- The MCP server goes into `.mcp.json`.

The installer keeps the other entries in both files. It owns only the `mem-construct` server entry that has its `MEM_CONSTRUCT_INSTALL` marker. It refuses to replace a different `mem-construct` entry, and `uninstall` keeps that entry. The server entry passes `MEMORY_STATE` to the server, and an empty value selects the default store. Both entries hold the path of the harness Python. If your team commits `.mcp.json`, keep the `mem-construct` entry out of your commits.

Claude Code reloads the hook when the settings file changes. It asks you to approve the `mem-construct` server from `.mcp.json` in the next interactive session. The installer does not approve the server for you. Permission rules for the tools use the new name, for example `mcp__mem-construct__recall`. The hook takes the task ID from `session_id` and the turn from `prompt_id`. Claude Code sends the shell folder as `cwd`, so the hook selects the store from `CLAUDE_PROJECT_DIR`, the folder where the session started. `doctor` shows the Codex and the Claude Code state of each worktree. An agent counts as installed when a new install would change nothing. A verdict reads the token cost of a Claude Code task from its transcript in `~/.claude/projects`. Set `CLAUDE_CONFIG_DIR` when Claude Code uses another folder.

### Antigravity

Use `--agent antigravity` for Antigravity. `--agent all` also installs it. The installer writes the `mem-construct` hook into `.agents/hooks.json` in each worktree. It keeps the other named hooks of the file, and it refuses to replace a `mem-construct` hook that it did not write.

The `PreInvocation` hook gives the records to the first model call of each turn. The `Stop` hook asks for the submit reminder and the summary requests. It sends nothing when the user cancels the turn or the turn fails. Antigravity has no push hook, because a `PostToolUse` hook cannot show a line to the user. The hook takes the task ID from `conversationId` and the turn from `initialNumSteps`.

Antigravity has no MCP file in a worktree, so the installer writes a workspace plugin in `.agents/plugins/mem-construct/`. Its `mcp_config.json` starts the `mem-construct` server with `--project` and the worktree path. Its `plugin.json` marks the folder as a plugin. The installer owns only the server entry that has its `MEM_CONSTRUCT_INSTALL` marker, and it refuses a `plugin.json` of another plugin. Antigravity loads the workspace hooks and the plugin only after you trust the folder.

The prompt hook recalls records automatically. Codex can call the local MCP tools `recall`, `submit`, and `inspect` of the `mem-construct` server. A new chat starts a new task by default. Further prompts in the same chat reuse its task ID. A caller can set `MEMORY_TASK` to group prompts explicitly. The headless runner passes the same context directly through the local Codex CLI.

For long chats, agents can maintain a revisioned task summary and record intermediate milestone assessments. The Task verdicts page shows this context. New verdict proposals identify the summary revision and repository snapshot that they assess. Later changes can make a proposal stale. See [task context](docs/usage.md#maintain-context-for-a-long-task) for the tools and CLI commands. Summaries and milestones do not become verified memory records.

## Verify and correct knowledge

A candidate stays outside recall until a project verifier or user confirms its claim. Select the check that proves the specific claim. For example, these commands verify memory 4 and record the task outcome separately.

```sh
mem-construct list
mem-construct check 4 -- python -m unittest tests.test_refunds
mem-construct outcome settlement pass 'All settlement acceptance checks passed.'
```

```sh
mem-construct recheck
mem-construct stats
```

The `check` command stores its command when the check passes. The `recheck` command runs the stored command again for each active record, or for the IDs that you supply. It runs in the repository root and writes command output to standard error. It prints one JSON result per record and exits with status 1 when a check fails. A failed recheck does not change the record. Forget or replace the record after you review the failure. Run `recheck` after a contract change or before a release. Each stored command runs with your permissions, so review it with `inspect` first.

The `stats` command shows the judged tasks that received each record before their verdict. It reports passed, failed, and unjudged tasks for each record. A record with a low pass rate can be out of date or out of scope. These counts show association only. They do not prove that a record caused an outcome.

The `report` command summarizes the use of the store from its first task. Run it during a pilot to monitor use and review quality:

```sh
mem-construct report
```

| Section | Contents |
|---|---|
| `tasks` | Tasks, tasks and prompts from the hook, tasks without a domain, and tasks for each domain. `no_domain_with_issue_key` counts tasks without a domain whose first prompt names an issue key. `domains_from_recall` counts tasks that took their domains from an agent recall, with words or a tag. `by_scope_source` counts the tasks for each source of their domains. A task from an older store without a source counts as `none`. `issue_requests_sent` counts the tasks whose first query names an issue key and whose first prompt named no domain. `issue_requests_followed` counts those tasks that then made an agent search. `worked_with_issue_key` counts the tasks that changed or committed files and whose first query names an issue key. Dismissed tasks do not count. `worked_with_issue_key_no_domain` counts those tasks without a domain. `provisional_confirmed` and `provisional_replaced` count the provisional labels that the changed files confirmed or replaced, for each provisional source. A changed-files label confirms a provisional label when they share a domain family. `prompt_label_disagreed` counts the tasks whose changed files name no domain family of the first prompt. |
| `retrieval` | Hook lookups, hook lookups that delivered a record, agent searches, tasks with more than one agent search, and active records that no lookup delivered. `hook_lookups_counted` counts hook lookups with a stored in-scope count. Lookups of an older store have no count. `hook_lookups_with_in_scope_records` counts the lookups that had an active record in scope. A lookup with domains has the records of their domain families in scope. A lookup without a domain has each active record in scope. `hook_misses` counts those lookups that delivered no record. |
| `records` | Records for each status, accepted and rejected candidates, the acceptance rate, and active records with a stored check. `without_domain` counts the candidate and active records with the scope `unknown`. |
| `reminders` | Submit reminders that the stop hook sent, and the reminded tasks that then submitted a record. |
| `verdict_proposals` | Proposed verdicts for each status, and the agreement rate of the decided proposals. |
| `outcomes` | Tasks with a recorded verdict, and the tasks that passed or failed. |
| `aliases` | Alias proposals for each status. |

An accepted record has a proof. A rejected record is a candidate that you forgot, for example with `r` in `review`. The store keeps no time of each event, so the counts are totals. Save each report and compare it with the previous report. Agents do not record verdicts. Without `outcome` or the **Task verdicts** page of the UI, the `outcomes` section stays at zero.

Use `verify ID 'evidence'` for an explicit user verdict. Add `--replaces OLD_ID` to supersede an older record. Use `scope ID DOMAIN_ID` to correct its scope. The CLI also supports `pin`, `unpin`, `forget`, `restore`, and `trace`. Forgetting removes a record from retrieval and preserves its audit history. Completion of a Codex turn alone records no verdict.

Use `review` to decide on the candidates one by one:

```sh
mem-construct review
```

For each candidate, `review` shows the claim, the evidence, the proposed example, and the proposed check. Press `c` to run the proposed check. If the check passes, the record becomes active and the harness keeps the check for `recheck`. Press `a` to accept the record with your own proof. Press `e` to change the example, `d` to change the domains, `r` to reject the record, `s` to skip it, or `q` to stop. A business rule becomes active only with an example that you accept.

An agent proposes a check with the `check` argument of the MCP tool `submit`, as an argument list. The CLI takes `submit --check-command`. The harness stores the command and runs it only when you press `c` in `review`. It runs without a shell, in the worktree root. The store refuses a check with a control character. `review` shows each other control character of the agent text as an escape sequence. If another process decides on a record while `review` waits, `review` changes nothing on that record.

Submit a verified failure cause with `--kind pitfall`. For example, a fresh checkout can leave a helper function unchanged that the task must also update. A pitfall needs verification before recall, the same as other records.

Submit business rules with `--kind rule`. An agent can propose an input and expected result with `--example`. A verifier must confirm the example before Codex can retrieve the rule. Review the proposed example with `inspect ID`. Supply the example that the verifier actually checked.

```sh
mem-construct check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary
```

Search matches the verified claim and its confirmed example. An exact reference in a confirmed example takes priority over general wording and inferred scope. The reference must contain a letter and a digit and have at least four characters. Matching ignores letter case and preserves embedded hyphens and underscores. Repeated copies of the same evidence occupy one retrieval slot. Distinct confirmed examples remain eligible. The harness indexes existing verified examples when it next opens the store. If you correct an example, the next search uses the correction.

If Codex retries a prompt event, the hook follows any verified replacement and omits forgotten records. The event history preserves the original delivery.

When you record or confirm a verdict, the CLI or the UI reads the token counts of the completed task turns. It reads them from the local Codex or Claude Code transcript. It stores only the uncached input total. For Claude Code, the total includes cache writes, but not subagent turns. A rejected proposal records no cost. If one turn was interrupted or its transcript is missing, the cost stays unknown. For a headless run, pass its JSONL trace with `outcome TASK pass 'evidence' --usage-jsonl PATH`. Alternatively, supply the measured task total with `--uncached-input-tokens N`. Missing usage stays unknown. A corrected verdict replaces the stored cost with the new total. When the new total is unknown, the stored cost stays.

## Web UI

`memc ui` starts a local web server and opens a page in your browser. The page manages the stores of all repositories on this machine.

```sh
memc ui
memc ui --no-browser --port 8765
memc ui --benchmark-report ~/memory-harness/runs/report/index.html
```

| Page | Contents |
|---|---|
| Projects | A table of the stores, the most recently changed first. Each row shows the repository, its active records, and one count for each kind of work. Amber counts candidates to review, pink counts tasks that need a verdict, and blue counts alias proposals. Select a project to open its Memories page. Select a colored count to open its queue. |
| Memories | The records of the store. The UI calls a record a memory. **To review** shows the candidates, one at a time. Accept a candidate with a proof, with the recommendation of the judge, or with its proposed check. You can also edit the example or the domains, reject the candidate, or skip it. **Active**, **Archived**, and **All** show a table with filters and a text search. Select a row to see the `inspect` details. Then verify, pin, unpin, change the domains, archive, restore, or recheck the memory. The page remembers your tab and filters for each project. By default, it opens **To review** if candidates wait, or **Active** otherwise. |
| Aliases | The pending alias proposals. Accept or reject one or more proposals at a time. |
| Task verdicts | **Needs a verdict** shows current tasks with a missing verdict or a pending proposal. **Current** shows all tasks except dismissed tasks. **Dismissed** shows tasks that you can restore. MemConstruct dismisses chat-only tasks by default. Open a task to record a verdict or decide on a proposal. The recorded verdict adds the task to the pass rate of each memory that the task received. |
| [Domain Health](docs/usage.md#maintain-the-catalog) | Review domain activity and alias overlaps. Preview priority changes before you apply them. |
| Metrics | An overview, task outcomes by delivered record, and **Metric details**. A pass rate shows association only. |

The project list in the header shows the five most recently changed projects. Select **More projects** to show all of them. The tables update every 3 seconds when a store changes. An update waits while you type, run an action, or have a dialog open. It also waits while a field or a selection holds a change that you did not save.

### Agent Sessions

[Agent Sessions](https://github.com/okostiuk1992/agent-sessions) is a local page for recent Claude Code, Codex and Antigravity chats on a Mac.
Connect it to review a chat together with its memories and task verdicts. See [Review a chat with Agent Sessions](docs/usage.md#review-a-chat-with-agent-sessions).

### Menu bar app

On macOS, `make tray` builds `MemConstruct.app` in `/Applications` and starts it now and at each login. The app needs the Xcode Command Line Tools. It runs `memc ui --no-browser --stop-with-stdin` in the background and shows an icon in the menu bar. The server stops when the app stops, also after a crash. If you set `MEMC` for `install.sh`, that `memc` must support `ui --stop-with-stdin`. Next to the icon, a colored count shows each kind of work that waits, in the colors of the Projects page. The menu lists the projects with work. Select a project to open its page. Run `macos/install.sh remove` to remove the app and its login item. The app writes errors to `~/Library/Logs/MemConstruct.log`.

Each store records its repository in the file `project.json` when a task starts and when `install` runs. The record names the main worktree, so all worktrees write the same record. A store from an earlier version shows its digest until its next task. The UI cannot open that store, because its repository is unknown. The UI applies the repository settings of each store while it reads or changes that store.

The server listens on `127.0.0.1` only. The address that `memc ui` prints contains a random token for the session. The server refuses each request without the token. It also refuses a request whose `Host` or `Origin` header names another server. Keep the address private. Press Ctrl+C to stop the server.

A check runs a command with your permissions. Before a check runs, the page shows the folder and each argument of the command. The command runs only after you select **Run the command**, and each confirmation is good for one run. A proposed check that passes makes the candidate active, and the store keeps the check. A saved check that you run from **Memories** changes no record. Like `recheck`, it shows the exit code and the output.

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
| `MEMORY_ADAPTIVE_INITIAL` | `fixed` |
| `MEMORY_ADAPTIVE_POLICY` | `fixed` |
| `MEMORY_INITIAL_SKIP` | `empty` |
| `MEMORY_FIRST_LOOKUP_MARGIN` | `1.25` |
| `MEMORY_LEARNED_WORDING` | `off` |

You do not need to set these settings. The store refuses another value in the environment or in the settings file, and it names the frozen value. The retired value `MEMORY_ADAPTIVE_POLICY=ucb` is the one exception.

The keyword rules label each task with a kind and domains. Each task label records its source in `kind_source` and `scope_source`, and `classifier_override` names `rules-modules`. When the keywords find no domain, or only background domains, a Python module whose name matches a domain ID, name, or alias supplies the scope. The label then has `scope_source` set to `module_name`. A filename alone does not establish a domain when the keywords find one.

A lookup uses the domains of the task. Domain matches raise the rank of a record. When a prompt names several domains, the lookup selects a rule for each domain when available. A shared rule can cover several domains. Each lookup returns the best ranked record, or one record for each domain. It adds up to two more records within the score margin. A later record stays when it matches at least as many references as the first record, and its score times 1.25 reaches the first score. It skips only when the shipped ranking finds no record. A follow-up search uses the same rule. No policy learns from verdicts. The retired value `MEMORY_ADAPTIVE_POLICY=ucb` still loads and selects this rule. Follow-up searches can name a different domain or search the whole project by a verified reference. Use `@domain(ID)` to request a specific catalog entry. If a search returns an unsuitable rule, Codex can repeat the query with `stuck=true`. For a lookup that names several domains, MemConstruct tries to cover each domain within the byte limit. For other lookups with `stuck=true`, MemConstruct selects up to two ranked records before it adds source parts. A retry of the same query prefers records that the task has not seen.

When the shipped ranking finds no record on the first lookup, an embedder fallback delivers the nearest active record if its cosine similarity is at least 0.35. Set `MEMORY_VECTOR_MIN_SIMILARITY` to change this cutoff. The guard skips the fallback when an informative word of the request occurs in an active record. The shipped ranking rejects such a word when it is too common, and the task then usually needs no memory. Stop words, instruction words, file names, and one-letter words do not count. The event history records the similarity of each fallback record in `vector_scores`.

The store keeps one vector for each active record in a sqlite-vec table in its own database. The vector of a record changes in the transaction that verifies, restores, forgets, or supersedes it. When a store opens, it indexes active records without a current vector. If the worker is unavailable, the store indexes the records later.

Set `MEMORY_RECALL_TOKEN_BUDGET` to limit the record list per search. The default is 2,048. The harness uses serialized bytes as a conservative token limit and preserves complete rules and examples. Tool instructions and other Codex input are outside this limit.

A record can name a source document and its part number, for example one part of a past conversation. When a search delivers a record with a source, it also delivers the other active parts of that source, in part order. Then it adds the source that the first source links to, for example a later conversation that amends it. The link rule ranks the other sources with BM25 and needs a score of at least 1.5 times the next score. A delivery with sources holds at most 8,192 serialized bytes. Records without a source keep the 2,048-byte limit.

Until 2026-12-13, a UCB policy adapted from MemCon chose the action of a follow-up search from task verdicts. In interactive use almost every verdict is a pass, so the policy had no signal and rotated through its actions.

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

`src/mem_construct/frozen-config.json` records the frozen configuration: the settings, the model revisions, and the runtime that the comparisons use. It is the only behavior of the package. The memory-harness benchmarks read the file from the installed package. Its commits, tags, and evidence paths refer to the memory-harness repository.
