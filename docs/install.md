# Install MemConstruct

This guide installs the memory system for one Git repository. It gives the steps in order. The [README](../README.md) gives all options.
The [usage guide](usage.md) tells you how to use the system after you install it.

## Upgrade to 0.4.0

**If your store predates 0.4.0**, stop all agents, the UI and other processes that use MemConstruct.
Back up the entire state directory (`MEMORY_STATE` or `~/.local/state/mem-construct` by default).
The first access with 0.4.0 or later permanently deletes task verdicts, verdict proposals, verdict history and associated token costs.
A hook or `memc doctor` can trigger this migration.
MemConstruct keeps tasks, summaries, milestones, verified memories, proofs and memory reviews.
To recover the deleted data, stop MemConstruct and restore the backup with the previous version.

By default, Codex and Claude Code push hooks can send task evidence and transcript excerpts to the judge for summary drafts without confirmation.
To disable automatic drafts, open the repository store’s `settings.json` before the first agent push.
Look for `REPOSITORY-ID/settings.json` under the state directory.
Set `"MEMORY_SUMMARY_ON_PUSH": "off"` inside the `settings` object.
The agent’s environment overrides this file. You can also export `MEMORY_SUMMARY_ON_PUSH=off` before starting the agent.

The CLI no longer supports `outcome` or `verdicts`.
Use `MEMORY_TASK_SUMMARIES` for task summaries. MemConstruct still accepts the old name `MEMORY_AGENT_VERDICTS`.
It ignores `MEMORY_ADAPTIVE_INITIAL`, `MEMORY_ADAPTIVE_POLICY` and `MEMORY_INITIAL_SKIP`.

## Quick install

Use Git on macOS or Linux. Use Python 3.11 or later with SQLite FTS5 and extension loading.
Install the [PyPI package](https://pypi.org/project/mem-construct/) with [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/).

```sh
uv tool install mem-construct
```

For pipx, use `pipx install mem-construct`. Both tools provide `memc` and `mem-construct`.
If your Python cannot load SQLite extensions, use `uv tool install --managed-python --python 3.14 mem-construct`.

Run these commands in your Git repository.

```sh
memc --version
memc init
memc ui
```

`memc init` prepares the local store and registers the project in the dashboard.
By default, it keeps your current agent settings and Git hooks.
`memc ui` opens the dashboard.

### Try the demo and setup wizard

The demo and wizard require MemConstruct 0.2.0 or later. Run `memc --version` to check your installation.
Run `memc demo` from any directory. It creates a temporary Git repository and a separate memory store.
The first lookup cannot recall the proposed shipping rule.
A local Python check tests orders below and at the free shipping threshold.
A new task then recalls the verified rule. The demo removes its files on exit.

Run `memc init` in a terminal in your own repository.

1. Choose a detected agent or enter its name. Press Enter to keep your current agent settings.
   Detection checks executable and application locations without starting agents. You can also select an agent that detection missed.
2. Enter a project fact and its evidence. For example, identify the test command and the file that defines it.
   Leave out secrets. Press Enter at the fact prompt to skip this step.
3. Check the evidence. Answer `y` only if it confirms the fact. Describe what you checked.
   Without confirmation and proof, the candidate stays out of recall. Run `memc review` to verify it later.
4. If you selected an agent, answer `y` to install all six bundled skills. Press Enter to skip installation.

If the project already has a verified memory, the wizard skips steps 2 and 3.
Enter `q` at the agent prompt to quit before setup. An interruption after setup preserves completed steps.
Enter the same fact and evidence to resume a pending setup memory.

For scripts, use `memc init --non-interactive` to get JSON.
The CLI also defaults to JSON with redirected input or output, or with an explicit `--agent`.
Use `--interactive` to request prompts explicitly.

### Manage project skills

MemConstruct 0.5.0 includes Setup, Recall, Learn, Onboard, Maintain, and Architecture.
Use `memc skills list` in the target Git worktree to see each installation status.
These commands use the files in the installed package. They do not download skills or configure hooks.

| Command | Effect |
| --- | --- |
| `memc skills install --all` | Install all six skills. |
| `memc skills install architecture` | Install Architecture and its checker only. |
| `memc skills update` | Refresh installed copies after a package upgrade. |
| `memc skills remove architecture` | Remove the managed Architecture copy. |

Codex and Antigravity share `.agents/skills` in this worktree. The default agent is Codex.
For Claude Code, append `--agent claude` to each command. For example, run `memc skills install --all --agent claude`.
Claude Code uses `.claude/skills`. Git can track these directories.
Review the changes before committing them. Restart the agent to load the skills.

The installer refuses to overwrite modified or unmanaged directories.
Extra files, including `.DS_Store` on macOS, make a skill appear modified.
Move your custom copy outside the destination before reinstalling.
Use `memc skills list` after an interrupted operation. If the installer reports a backup, inspect it before restoring the directory to the displayed destination.
Check for hidden `.mem-construct-*` directories inside the skills folder after an interruption.
Keep these temporary directories out of Git. Recover any needed files before removing them.
Repeat the command to finish any remaining skills.

### Preview memory changes through MCP

Use these tools on an initialized project. They leave the catalog, memories, and sharing history unchanged.

| Tool | Purpose |
| --- | --- |
| `memory_health()` | Review record counts and retrieval statistics. |
| `analyze_domains()` | Find broad domains, overlapping aliases, missing modules, and saved scope issues. |
| `simulate_domains(domain, prompt, background=True)` | Compare automatic matches on one sanitized prompt with the proposed priority. |
| `review_stale()` | Identify active records with failed checks, removed source lines, or outdated catalog references. |
| `preview_import(jsonl)` | Check supplied JSONL text for conflicts without opening a file. |
| `preview_export(memories)` | Review selected memory IDs and their redacted content before sharing. |

Only pass content that the agent may read. Automatic redaction can miss sensitive information.
Use the UI to confirm changes. Use `memc recheck` to run saved checks. A preview never grants approval.

### Connect an agent

You can initialize the store and connect one agent in a single command.
Choose the command for your agent.

| Agent | Command |
| --- | --- |
| Codex | `memc init --agent codex` |
| Claude Code | `memc init --agent claude` |
| Antigravity | `memc init --agent antigravity` |

This command updates the agent configuration in the current worktree and the local Git exclusions.
It skips Git reminder hooks. Restart the agent. Review its project trust settings.

### Apolo role refresh

The installer checks `AGENTS.override.md` before `AGENTS.md`. The first nonempty guide must contain the Apolo harness start marker.
The installer skips symbolic links to guides. To skip the refresh in one worktree, create `.apolo-agent-harness-ignore` in its root.

In a connected Apolo repository, Codex and Claude installations refresh managed roles after the configuration changes.
This includes `memc init --agent`, `memc install`, and `memc uninstall`.
The installer uses the absolute `APOLO_HARNESS_PATH` or `~/apolo-agent-harness`. It never searches the target repository for executable code.
The harness checks each selected worktree separately. It preserves project roles and explicit memory policies.
Automatic access permits only explorer reads for the registered client. Reviewer memory stays off.
Antigravity requires separate installation.

If the refresh fails, the agent configuration remains installed or removed. Check the warning in the command output.
Run the project harness setup and `ah doctor` before using the roles.
Review generated role changes separately from local client settings.

### Optional vector search

The base package uses full-text search without a model download.
`memc doctor` reports an unavailable worker in this configuration.
For vector search, include the `embeddings` extra when you install the CLI.
For example, use `uv tool install 'mem-construct[embeddings]'` for a new installation.

```sh
memc download-model
memc worker
```

Keep the worker running while you use vector search. Start the worker before you install a profile with `memc install --profile guarded`.

### Update or remove the PyPI package

Read the [upgrade warning](#upgrade-to-040) before you update an existing installation.

Use `uv tool upgrade mem-construct` or `pipx upgrade mem-construct` with the tool that installed the CLI.
After upgrading, refresh installed skills in each worktree. Run `memc skills update` for Codex or Antigravity.
For Claude Code, run `memc skills update --agent claude`. Restart the UI and connected agents.
Version 0.5.0 adds local notes and a [test task for your coding agent](usage.md#give-the-test-to-your-coding-agent).

Before removal, disconnect each agent you configured in each worktree.
For example, run `memc uninstall --agent codex --no-git-hooks` for Codex.
Then run `uv tool uninstall mem-construct` or `pipx uninstall mem-construct`. The local stores remain on disk.

## Components

| Component | What it does |
|---|---|
| `mem-construct` command (short name `memc`) | The CLI. It installs the integration, reviews records, runs checks, and prints reports. |
| Store | One SQLite database for each Git repository, in `~/.local/state/mem-construct/`. Linked worktrees share it. It holds tasks, records, checks, and the event history. |
| Full-text index | An SQLite FTS5 index in the store. It finds records by their words. |
| Vector index | A sqlite-vec table in the store. It holds one embedding for each active record. |
| Worker | A local process that computes embeddings with `sentence-transformers/all-MiniLM-L6-v2`. It serves requests through a private Unix socket. Without it, the store uses full-text search only. |
| Domain catalog | A JSON file that lists the business domains of the repository, with names and aliases. The classifier uses it to give each task a scope. |
| Prompt hook | It labels the task and gives the agent verified records. It can remind the agent once per task to submit evidence from earlier work. |
| Stop hook | It records task activity and changed files. After validation, it can request a missing memory decision. It also asks for the domain of each new module, unless `MEMORY_PLACE_MODULES` and `MEMORY_DOMAIN_PROPOSALS` are `off`. |
| Push hook | After an agent runs `git push`, this `PostToolUse` hook shows pending reminders. It starts a background summary draft unless `MEMORY_SUMMARY_ON_PUSH` is `off`. |
| MCP server `mem-construct` | Gives the agent the tools `recall`, `submit`, `skip_memory`, `inspect`, `suggest_module_domain`, and `propose_aliases`. With `MEMORY_DOMAIN_PROPOSALS=off`, it does not give `propose_aliases`. |
| Settings file | `settings.json` in the store folder. It holds the profile, the catalog path, and the worker socket for every worktree. |
| Git reminder hooks | `post-merge`, `post-checkout`, and `pre-push` hooks. Install adds them unless you give `--no-git-hooks`. They print one line when records or catalog work wait for you. |

```mermaid
flowchart LR
    subgraph repo["Git repository (each worktree)"]
        codex[".codex/ hooks and MCP config"]
        claude[".claude/settings.local.json and .mcp.json"]
        antigravity[".agents/hooks.json and plugins/mem-construct/"]
        catalog[".memory/domains.json (or a private catalog)"]
        githooks[".git/hooks: post-merge, post-checkout, pre-push"]
    end
    subgraph state["~/.local/state/mem-construct/REPOSITORY-ID/"]
        db[("store.sqlite3: records, FTS5, sqlite-vec")]
        settings["settings.json"]
    end
    subgraph venv["mem-construct .venv"]
        cli["mem-construct / memc"]
        worker["worker (embedder)"]
    end
    codex --> cli
    claude --> cli
    antigravity --> cli
    githooks --> cli
    cli --> db
    cli --> settings
    settings --> catalog
    cli <-->|"Unix socket"| worker
```

## Requirements

The remaining steps apply to installation from source.

- macOS or Linux with Git.
- Python 3.15.2. The interpreter must support SQLite FTS5 and load SQLite extensions. On macOS, use Homebrew Python.
- Poetry 2.5.1. If Poetry is absent, install it with `pipx install 'poetry==2.5.1'`.
- Codex, Claude Code, or Antigravity.

## Steps

```mermaid
flowchart TD
    A["Step 1: Install the package"] --> B["Step 2: Install the embedder and start the worker"]
    B --> C["Step 3: Put the command on your PATH"]
    C --> D["Step 4: Write the domain catalog"]
    D --> E["Step 5: Install into the repository"]
    E --> F["Step 6: Check the install"]
    F --> G["Step 7: Approve the hook and the MCP server in each agent"]
```

### 1. Install the package

Run these commands in the MemConstruct checkout.

```sh
brew install python@3.15
make setup EXTRAS=embeddings
make test
```

`make setup` creates `.venv` from `poetry.lock`. The `embeddings` extra adds the packages that the worker needs.

### 2. Install the embedder and start the worker

```sh
poetry run mem-construct download-model
poetry run mem-construct worker
```

`download-model` puts the pinned embedder in the local Hugging Face cache. Do this one time. The worker does not download files.
Keep the worker running while agents use memory. On macOS, a launchd agent with `KeepAlive` can start it at login.

### 3. Put the command on your PATH

Run this command in the target repository with the MemConstruct `.venv` active.

```sh
mem-construct install --link-command
```

This command adds the links `~/.local/bin/mem-construct` and `~/.local/bin/memc`. Make sure that `~/.local/bin` is on your `PATH`.

### 4. Write the domain catalog

```sh
memc catalog-draft > ~/memory/my-repo-domains.json
```

The draft has one domain for each tracked source file of each programming language. Edit it:

1. Add a description and aliases to each domain, in the words that your tasks use.
2. Mark a domain that most tasks mention with `"background": true`, for example `users` or `api`.
3. Put large shared modules in the top-level `shared_modules` array.

Check the catalog:

```sh
memc catalog-check --prompt "Fix the refund rounding."
```

Fix each entry in `overlaps`, `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
Keep an overlap between a file name and a shorter alias of another domain, such as `sync_nextiva` and `nextiva`.
Mark each domain in `broad_domains` as background.
A committed `.memory/domains.json` is the best place for the catalog, because the team reviews it. Keep a private catalog outside the repository.

### 5. Install into the repository

Run this command in the target repository.

```sh
memc install --all-worktrees --agent all --profile guarded \
  --catalog ~/memory/my-repo-domains.json
```

| Option | Effect |
|---|---|
| `--all-worktrees` | Installs into every worktree of the repository. |
| `--agent all` | Installs for Codex, Claude Code, and Antigravity. Use `codex`, `claude`, or `antigravity` for one agent. |
| `--profile guarded` | Saves `on` for the domain suggestions and the submit reminders of the repository. Both are also `on` by default. |
| `--catalog PATH` | Saves the catalog path in `settings.json`. Leave it out to use `.memory/domains.json`. |
| `--no-git-hooks` | Skips the Git reminder hooks. Install adds them by default. Use it when the repository has its own `post-merge`, `post-checkout`, or `pre-push` hook, or a `core.hooksPath` outside `.git`. |

The installer checks the catalog, sqlite-vec, and the worker before it writes. If a check fails, it changes no file. It adds its agent files to `info/exclude`, so Git does not commit them.

For Codex, the installer uses `.codex/config.toml` when it already defines hooks. Otherwise, it uses `.codex/hooks.json`.
If both files define hooks in a worktree, the installer stops before it writes.
Consolidate the hook definitions into one file before you retry.
The installer registers a local stdio server. The submission and alias tools write to the local project store.
The installer sets Codex tool approval to `approve` for `update_task_summary`.

#### Use the repository formatter

To enable Prettier in a repository that already has it installed, run:

```sh
memc install --profile guarded \
  --catalog-formatter './node_modules/.bin/prettier --stdin-filepath'
```

The command runs from the worktree root. memc passes the catalog on standard input and appends its path to the arguments.
The formatter must write the formatted JSON to standard output. memc checks that the JSON values stay the same.

The installer formats an existing catalog when you set the command. memc also uses it for catalog drafts and `memc aliases promote`.
Use `memc catalog-draft --write` to create or replace the catalog in effect. A formatter error preserves the existing file and leaves local accepted aliases unchanged.
Use `memc install --profile guarded --no-catalog-formatter` to clear the command. Select the profile that your repository uses.

### 6. Check the install

```sh
memc doctor
```

Check that `problems` and `not_ignored` are empty. An agent shows `true` when its project hooks and MCP configuration match the installer.
If you configured MCP globally, the agent can show `false` even when its project hooks are current.
If `hook_updates` lists an agent, run the listed command in that worktree.
For example, `memc init --agent claude` refreshes Claude Code hooks and MCP configuration without installing Git reminder hooks.
Run `memc doctor` again. Check that the agent no longer appears in `hook_updates`.
If `warnings` reports outdated managed skills, run `memc skills update --agent <agent>` in that worktree.

By default, a push from Codex, Claude Code, or Antigravity sends task evidence and transcript excerpts to the judge provider without confirmation.
Set `MEMORY_SUMMARY_ON_PUSH` to `off` in the repository settings to disable automatic drafts.

By default, a passing standard test command can approve a new fact or pitfall after an agent stops. The command runs without a question.
Set `MEMORY_AUTO_APPROVE` to `off` to disable [automatic approval](usage.md#automatic-approval).
To change these choices for all projects, run `memc ui` and select **Settings**.

### 7. Approve the hook and the MCP server in each agent

- **Codex:** Open a new session. Use `/hooks` to review and trust the prompt hook, the stop hook, and the push hook. Trust the project, so that Codex loads its MCP configuration.
- **Claude Code:** Open a new interactive session. Approve the `mem-construct` server from `.mcp.json`.
- **Antigravity:** Trust the folder, so that Antigravity loads `.agents/hooks.json` and the `mem-construct` plugin. Use `/hooks` to check the prompt hook, the stop hook, and the push hook. Make sure that the plugin is on in the plugin settings.

The installer does not approve these items for you.

## Update or remove

For a PyPI installation, see [Update or remove the PyPI package](#update-or-remove-the-pypi-package).

- To update, pull MemConstruct, run `make setup EXTRAS=embeddings`, and run the step 5 command again. Restart the worker.
- To remove the integration, run `memc uninstall --link-command`. It also removes the Git reminder hooks. The store and its settings file stay.

## Package skills for Agensi

Run `make agensi-skills` in the MemConstruct checkout.
The target creates six independent ZIP files in `dist/`.
Each archive contains one `SKILL.md` at its root.
The Architecture archive also includes `check_architecture.py`. Keep both files together after extraction.
For separate submissions, follow the [Agensi creator guide](https://www.agensi.io/learn/how-to-sell-skills-on-agensi).

| Archive | Purpose | Requirements |
|---|---|---|
| `mem-construct-setup.zip` | Install or diagnose project memory. | Local shell access, Git, and the [quick install](#quick-install) requirements for a new installation. |
| `mem-construct-recall.zip` | Retrieve verified project knowledge. | The local CLI or the project's MCP server with a current task ID. |
| `mem-construct-learn.zip` | Submit a candidate for review. | The local CLI or the project's MCP server with a current task ID. |
| `mem-construct-architecture.zip` | Review a project, changed files, or a pull request. | Read access to the project. The optional [checker](../README.md#review-project-architecture) requires Python 3.11 or later. |
| `mem-construct-onboard.zip` | Clone or reuse a team project, install the CLI, and review shared memories. | A local shell, Git, a team repository, and a [JSONL export](usage.md#share-selected-memories-with-a-teammate). For a new CLI installation, see [Quick install](#quick-install). |
| `mem-construct-maintain.zip` | Review domain coverage, recall quality, and stale memories. | Git and the local CLI. [Priority previews](usage.md#review-domains-in-the-cli) run locally. Model recommendations require a configured judge. |

Installing a skill does not install MemConstruct or enable automatic hooks.
