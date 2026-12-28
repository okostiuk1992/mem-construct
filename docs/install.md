# Install MemConstruct

This guide installs the memory system for one Git repository. It gives the steps in order. The [README](../README.md) gives all options.
The [usage guide](usage.md) tells you how to use the system after you install it.

## Return to 0.8.0 or an earlier version

Versions after 0.8.0 can sort **Memories** by **Newest first**. Version 0.8.0 and earlier versions reject this choice, and their UI cannot read or save the view preferences of that project.

Before you install the earlier version, select another choice in **Sort by** in each project that uses **Newest first**. If you already installed it, stop the UI and the menu bar app, remove the key `memorySort` from `REPOSITORY-ID/ui-preferences.json` in the state directory, and start them again.

## Tidy up after 0.8.0

**Domains** now has four tabs: **Tidy up**, **All domains**, **Modules** and **Alias overlaps**. The **Proposals** and **To promote** tabs are now lists at the top of **Tidy up**. Earlier links still open them.

Versions after 0.8.0 settle the modules and the memories in one run of [**Tidy up**](usage.md#review-domains-in-the-ui). This sends more data for two buttons:

- **Prepare a plan** sends the path and the first 200 lines of each committed module without a domain, not only of 10. It sends the same data of each module that a suggested change would leave without a domain. It also sends the data of each pair of overlapping domains that waits, not only of 5.
- **Apply** can start a check of the memories. The judge gets the claim, the evidence and the example of each affected memory, and MemConstruct saves the domains that it suggests. Clear the box below the changes to leave this check out. The button says when it also checks the memories. With **Domain check after a catalog change** on, the judge still reads the affected memories 5 minutes after the last change. The box starts clear in a project where **Domain check after a catalog change** is off.

The plan in the background sends the same data as before.

**To return to 0.8.0**, stop the UI and the menu bar app first. Version 0.8.0 cannot show a plan with the new kinds of change, and **Domains** then does not open. Remove the plan from each store: run `sqlite3 REPOSITORY-ID/store.sqlite3 "DELETE FROM tidy_plans"` in the state directory. This deletes only the suggestions of the latest plan.

## Upgrade to 0.8.0

The upgrade changes no store, no hook, no MCP tool and no default. It adds three optional settings and sends more data for one button.

- **Prepare a plan** in **Domains** > **Tidy up** now also sends the path and the first 200 lines of up to 10 committed modules without a domain. The button sends them at once. The plan in the background sends no source code. See [what leaves this computer](usage.md#what-leaves-this-computer).
- **Settings** has a model for Codex, a model for Claude, and a reasoning level for the review agent. The default of each one keeps the choice of the command-line tool. See [the settings](usage.md#settings).
- A plan can suggest other terms for an overlap that you kept. MemConstruct never saves that change by itself.
- A plan and `memc domain-health --analyze` leave out a priority change that the counts do not support.

1. Stop all agents, the UI and the menu bar app.
2. Upgrade the package with `uv tool upgrade mem-construct` or `pipx upgrade mem-construct`. Check that `memc --version` shows 0.8.0 or later.
   If you installed an exact version, uv keeps it. Then run `uv tool install --upgrade mem-construct`.
   If you use the embedding worker, run `uv tool install --upgrade "mem-construct[embeddings]"` with the `--python` option of your first installation.
3. Run `memc skills update` in each worktree. For Claude Code, add `--agent claude`.
4. Start the agents and the UI again. If you use the menu bar app from a source checkout, run `make tray` to build it again.

**Read this before you set a model or a reasoning level.** Version 0.7.1 and earlier versions refuse a settings file that holds one of these settings, and recall stops. An agent session that started before the upgrade still runs the earlier version, so start each session again first. The hooks of a worktree can also name another installation, for example a source checkout. Run `memc doctor` in the repository, and check `command_hint` and `worktrees`. Upgrade each installation that uses the store.

**To return to 0.7.1**, stop all agents, the UI and the menu bar app. Then remove `MEMORY_JUDGE_CODEX_MODEL`, `MEMORY_JUDGE_CLAUDE_MODEL` and `MEMORY_JUDGE_EFFORT` from `settings.json` in the state directory and from `REPOSITORY-ID/settings.json` in each store. Then install 0.7.1 with `uv tool install mem-construct==0.7.1` or `pipx install --force mem-construct==0.7.1`, run `memc skills update` in each worktree, and start the agents and the UI again.

From 0.7.0 or 0.7.1, follow these steps. From 0.6.1 or an earlier version, first read [Upgrade to 0.7.0](#upgrade-to-070).

## Upgrade to 0.7.0

These steps install the latest version, so also read [Upgrade to 0.8.0](#upgrade-to-080).

The upgrade keeps all data. Two background checks of the UI server are now on by default. Each one sends project data to the judge without a question.
In 0.7.1 and later, the module check is not on by default. **Domains** > **Modules** asks one time, and the check waits for the answer.
In **Domains**, the **Tidy up** tab replaces the **Recommendations** tab.

| Choice in **Project settings** | 0.6.1 | 0.7.0 | 0.7.1 |
|---|---|---|---|
| **Domain check after a catalog change** | Off. One run checked at most 10 memories. | On. One run checks each affected memory. | On |
| **Domain check of new modules** | Not available | On | Off until you answer the question |
| **Save the suggested domains** | Not available | Off | Off |
| **Tidy-up plan in the background** | Not available | Off | Off |
| **Apply the safe tidy-up changes** | Not available | Off | Off |

These choices apply to one project. They have no switch for all projects and no `MEMORY_*` variable.

**Read this before you start the UI or the menu bar app with 0.7.0.**
Only the UI server runs the two checks. `memc ui` and the menu bar app start this server. The hooks, the MCP server and the CLI commands do not run them.
The judge is your Codex or Claude command, and its provider receives each request.

- **Domain check after a catalog change** sends the claim, the evidence and the example of each affected memory, and the domain catalog.
  It starts when an active memory has domains from an earlier catalog. A change affects a memory when one of its domains changed, or when a new or changed domain is near the memory.
  A memory without a vector, or with an unknown earlier catalog, also counts as affected. In a store without vectors, the check sends each active memory whose domains come from an earlier catalog. The base package has no embedding worker, so its stores have no vectors.
- **Domain check of new modules** sends the path and the first 200 lines of each committed module without a domain, and the domain catalog. These are the modules that the project has now, not only modules that you add later.
  It starts when such a module has no suggestion. It does not start when more than 50 modules have no domain.
  In 0.7.1 and later, it also does not start before you select **Turn on** in **Domains** > **Modules** or turn the choice on in **Project settings**. A project that turned the choice on or off in 0.7.0 keeps its choice.

Each check waits until the catalog file has been unchanged for 5 minutes. A project without a catalog file gets no check.
If the file is already unchanged for 5 minutes, a check starts when the UI server first reads the project after the upgrade. An open page or the menu bar app causes this read.
With the three other choices off, the checks only suggest. MemConstruct then changes no domain of a memory and no catalog file.

1. Stop all agents, the UI and the menu bar app.
2. Upgrade the package with `uv tool upgrade mem-construct` or `pipx upgrade mem-construct`. Check that `memc --version` shows 0.7.0 or later.
   If you installed an exact version, uv keeps it. Then run `uv tool install --upgrade mem-construct`.
   If you use the embedding worker, run `uv tool install --upgrade "mem-construct[embeddings]"` with the `--python` option of your first installation.
3. To send no data from the two checks, turn them off before you start the UI again. The file `REPOSITORY-ID/ui-preferences.json` in the state directory (`MEMORY_STATE` or `~/.local/state/mem-construct` by default) holds the choices of one project.
   Add these two keys to the JSON object of the file in each store. If a store has no such file, create it with these contents:

   ```json
   {"autoDomainCheck": "off", "autoModuleCheck": "off"}
   ```

   Do not start 0.6.1 with this file. It rejects `autoModuleCheck`.
   In 0.7.0, a project that you add later starts with both checks on. In 0.7.1 and later, it starts with only the domain check of memories on. Turn them off in its file before the UI server reads the project. A running menu bar app reads it without an open page.
   You can also turn the checks off in **Project settings** > **Automation** after the upgrade. A check that already runs has then sent data. Select **Stop** on **Memories** to end a domain check of memories after the current memory. The module check ends after the current file when you turn its setting off.
4. Run `memc skills update` in each worktree. For Claude Code, add `--agent claude`.
5. Start the agents again. Open a new session, because the descriptions of the MCP tools changed.
6. Start the UI again. If you use the menu bar app from a source checkout, run `make tray` to build it again. Its menu then lists **Tidy-up changes**.

**The store.** The first access with 0.7.0 adds five tables. It keeps all data and deletes nothing. A 0.6.1 process can still read and write the store.

**Without a working judge.** A check stops after three judge failures in a row. **Overview** then shows “The background domain check stopped” or “The background module check stopped” with the reason. This note does not count as work that waits. The check starts again after one hour, or after the next catalog change.

**Removed from the UI.** The **Recommendations** tab, **Analyze with** and **Preview changes** are not in the UI. Use [**Tidy up**](usage.md#review-domains-in-the-ui): select **Prepare a plan with Codex** or **Prepare a plan with Claude**, select the changes, and apply them. `memc domain-health --analyze` and the priority preview of `memc domain-health` do not change.

**The catalog file.** **Share in the catalog file** on the **Alias overlaps** tab writes a top-level `kept_overlaps` array to the catalog file. Version 0.6.1 ignores this array. MemConstruct writes it only when you select the button.

**New refusal.** `submit` refuses a claim whose text says that it replaces a memory, for example “This replaces memory 46”, when `replaces` does not list that memory. List the memory in `replaces` (`--replaces ID REASON` in the CLI) with a reason, and remove the ID from the text.

**To return to 0.6.1**, stop all agents, the UI and the menu bar app. Then remove the keys `autoDomainApply`, `autoModuleCheck`, `autoTidyPlan` and `autoTidyApply` from `REPOSITORY-ID/ui-preferences.json` in each store.
Version 0.6.1 rejects a file that contains one of them, and its UI cannot read the view preferences of that project. The file has such a key only after you changed the choice or added the key. Keep `autoDomainCheck`. Version 0.6.1 reads it. Then install 0.6.1, run `memc skills update` in each worktree, and start the agents and the UI again.

From 0.6.0, follow the same steps. Then read the note about Codex in [Upgrade to 0.6.1](#upgrade-to-061).
From 0.4.0 or 0.5.0, follow the steps for [0.6.0](#upgrade-to-060) first. They install the latest version, so also read this section before you start the UI.
From an earlier version, first [back up the state directory](#upgrade-to-040). Then follow the steps for 0.6.0.

## Upgrade to 0.6.1

Version 0.6.1 changed no store and no setting. The [steps for 0.7.0](#upgrade-to-070) install the latest version.
If you use Codex in linked worktrees, run `memc doctor` once after the upgrade. From 0.6.1, it shows a warning when a linked worktree has the Codex hooks and the main checkout does not.

## Upgrade to 0.6.0

The upgrade keeps memories, proofs, tasks and summaries. Three defaults change, and more steps run without a question.
These steps install the latest version. Read [Upgrade to 0.7.0](#upgrade-to-070) before you start the UI.

| Behavior | Setting | 0.5.0 | 0.6.0 |
|---|---|---|---|
| A passing test approves a new fact or pitfall | `MEMORY_AUTO_APPROVE` | Not available | On |
| The agent adds the name of a new module to `.memory/domains.json` | `MEMORY_PLACE_MODULES` | Not available | On |
| The agent proposes aliases and domains | `MEMORY_DOMAIN_PROPOSALS` | Off | On |
| The draft after a push becomes the task summary | `MEMORY_SUMMARY_ON_PUSH` | On, with your approval | On, with **Undo** |

**Read this before you keep automatic approval on.**
MemConstruct runs the test that the agent named, on your computer, with your permissions, after the agent stops.
It accepts only pytest, unittest, Jest and Vitest commands, and only in a worktree without uncommitted code. Uncommitted catalog changes and new data or binary files do not stop it.
A test file that the command names must be in Git. A command without a file, such as `pytest`, also runs tests that Git ignores.
A passing test does not prove that the test checks the claim. Rules, revisions, imports and conflicts always wait for you.
Turn the setting off if you do not trust the tests that an agent can write or check out.

1. Stop all agents, the UI and the embedding worker. Do not use 0.5.0 with the same store after the upgrade.
2. Back up the state directory (`MEMORY_STATE` or `~/.local/state/mem-construct` by default).
3. To keep the 0.5.0 value of the three new or changed defaults, export these variables in the shell that starts the agents:

   ```sh
   export MEMORY_AUTO_APPROVE=off MEMORY_PLACE_MODULES=off MEMORY_DOMAIN_PROPOSALS=off
   ```

   Push summaries have no setting that asks for your approval first. To stop the drafts, also export `MEMORY_SUMMARY_ON_PUSH=off`.
   For Codex, also turn off **Add new modules to the catalog** in **Settings** of `memc ui` after the upgrade and before you start an agent.
   Codex does not pass `MEMORY_PLACE_MODULES` to the MCP server. For the other agents, **Settings** can replace the variables.
4. Upgrade the package with `uv tool upgrade mem-construct` or `pipx upgrade mem-construct`. Check the result with `memc --version`. If uv keeps an exact version, run the [install command for 0.7.0](#upgrade-to-070). The store migrates at the first access.
5. Run `memc aliases list`. An alias that you accepted in 0.5.0 and that is no longer in the catalog file waits for a new decision.
6. Run `memc skills update` in each worktree. For Claude Code, add `--agent claude`.
7. For Antigravity, run `memc init --agent antigravity` in each worktree that uses it. It adds the push hook and leaves your Git hooks as they are.
8. Start the agents, the UI and the worker again. A summary draft that waited in 0.5.0 becomes the task summary when you open **Tasks**, **Activity** or **Metrics**.
   If the task has newer prompts or a newer summary, MemConstruct deletes the draft. Approve or copy a draft that you want to keep before you upgrade.

An alias that you accept now stays in your store, also after someone removes it from the catalog file. Run `memc aliases withdraw ID` to take it back. Run `memc aliases promote --all` to write the accepted aliases to the catalog file.

**To return to 0.5.0**, first remove `MEMORY_AUTO_APPROVE` and `MEMORY_PLACE_MODULES` from `REPOSITORY-ID/settings.json` in the state directory.
Version 0.5.0 rejects a settings file that contains them, and recall stops.

## Upgrade to 0.4.0

**If your store predates 0.4.0**, stop all agents, the UI and other processes that use MemConstruct.
Back up the entire state directory (`MEMORY_STATE` or `~/.local/state/mem-construct` by default).
The first access with 0.4.0 or later permanently deletes task verdicts, verdict proposals, verdict history and associated token costs.
A hook or `memc doctor` can trigger this migration.
MemConstruct keeps tasks, summaries, milestones, verified memories, proofs and memory reviews.
To recover the deleted data, stop MemConstruct and restore the backup with the previous version.

By default, an agent push can send task evidence and transcript excerpts to the judge for a summary draft without confirmation.
To disable the drafts before the first push, run `memc ui`, select **Settings**, and turn off **Task summary after a push**.
You can also export `MEMORY_SUMMARY_ON_PUSH=off` before you start the agent.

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

MemConstruct 0.5.0 and later include Setup, Recall, Learn, Onboard, Maintain, and Architecture.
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
A copy from an Agensi ZIP file is also unmanaged. Install its new version from Agensi, or replace it with the bundled copy.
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
| `analyze_domains()` | Find broad and crowded domains, overlapping aliases, missing modules, and saved scope issues. The overlaps include the overlaps that you kept. |
| `simulate_domains(domain, prompt, background=True)` | Compare automatic matches on one sanitized prompt with the proposed priority. |
| `review_stale()` | Identify active records with failed checks, removed source lines, missing files, or outdated catalog references. |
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

These choices are on by default after you connect an agent:

- A push by the agent sends task evidence and transcript excerpts to the judge for a summary draft, without a confirmation.
- A passing standard test command can approve a new fact or pitfall after the agent stops. The command runs without a question and with your permissions.
- The agent adds the names of its new modules to the domain catalog file. MemConstruct makes no commit.

To change them, run `memc ui` and select **Settings**.

These two checks run while `memc ui` or the menu bar app runs. Each one waits until the catalog file has been unchanged for 5 minutes. The first is on by default and sends data to the judge without a confirmation. The second is on by default only in 0.7.0. In 0.7.1 and later, it starts after you select **Turn on** in **Domains** > **Modules**.

- After a catalog change, the judge checks the domains of each affected memory. It gets the claim, the evidence and the example of the memory, and the catalog.
- The judge suggests a domain for each committed module without one. It gets the path and the first 200 lines of the file, and the catalog.

Change these two in **Project settings**. They apply to one project, and they have no `MEMORY_*` variable. A check that is on can start when the UI first reads the project. To send no data from these two checks, turn them off in `ui-preferences.json` before you start the UI, as [Upgrade to 0.7.0](#upgrade-to-070) shows. See [what leaves this computer](usage.md#what-leaves-this-computer).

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

Read the [upgrade notes](#upgrade-to-070) before you update an existing installation.

Use `uv tool upgrade mem-construct` or `pipx upgrade mem-construct` with the tool that installed the CLI.
After upgrading, refresh installed skills in each worktree. Run `memc skills update` for Codex or Antigravity.
For Claude Code, run `memc skills update --agent claude`. Restart the UI and connected agents.

Before removal, disconnect each agent you configured in each worktree.
For example, run `memc uninstall --agent codex --no-git-hooks` for Codex.
Codex runs the hooks of the main checkout in each linked worktree that has a `.codex/` folder. These hooks stop when you remove Codex from the main checkout.
If you added the hooks to a `.codex/` folder beside a bare `.git` folder, remove them there yourself.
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
| Stop hook | It records task activity and changed files. It starts the allowed checks of new candidates in the background, unless `MEMORY_AUTO_APPROVE` is `off`. After validation, it can request a missing memory decision. It also asks for the domain of each new module, unless `MEMORY_PLACE_MODULES` and `MEMORY_DOMAIN_PROPOSALS` are `off`. |
| Push hook | After an agent runs `git push`, this `PostToolUse` hook shows pending reminders. It starts a background summary draft unless `MEMORY_SUMMARY_ON_PUSH` is `off`. |
| MCP server `mem-construct` | Gives the agent the tools `recall`, `submit`, `skip_memory`, `inspect`, `propose_sources`, `suggest_module_domain`, and `propose_aliases`, the task summary and milestone tools, and the [read-only previews](#preview-memory-changes-through-mcp). With `MEMORY_DOMAIN_PROPOSALS=off`, it does not give `propose_aliases`. |
| Settings file | `settings.json` in the store folder. It holds the profile, the catalog path, and the worker socket for every worktree. |
| Git reminder hooks | `post-merge`, `post-checkout`, and `pre-push` hooks. Install adds them unless you give `--no-git-hooks`. They print one line when candidates, catalog work, source reviews, or team changes wait for you. |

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
`overlaps` also lists each overlap that you kept on the **Alias overlaps** tab of the UI. Leave these entries.
Mark each domain in `broad_domains` as background. Divide each domain in `crowded_domains` by feature, or mark it background.
A committed `.memory/domains.json` is the best place for the catalog, because the team reviews it. Keep a private catalog outside the repository.

### 5. Install into the repository

Run this command in the target repository.

```sh
memc install --all-worktrees --agent all --profile guarded \
  --catalog ~/memory/my-repo-domains.json
```

| Option | Effect |
|---|---|
| `--all-worktrees` | Installs into every worktree of the repository. Codex needs the hooks in the main checkout too, because it runs those hooks in a linked worktree. |
| `--agent all` | Installs for Codex, Claude Code, and Antigravity. Use `codex`, `claude`, or `antigravity` for one agent. |
| `--profile guarded` | Saves `on` for the domain suggestions, the submit reminders and the task summaries of the repository. They are also `on` by default. |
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
If `warnings` reports that Codex runs no memory hooks in a linked worktree, follow the fix in the warning. Codex runs the hooks of the main checkout there.
If `warnings` reports outdated managed skills, run `memc skills update --agent <agent>` in that worktree.

The [default automation](#connect-an-agent) also applies to this installation.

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
The target creates six independent ZIP files and `mem-construct-starter-kit.zip` in `dist/`.
Each skill archive contains one `SKILL.md` at its root. The Starter Kit contains one folder for each skill.
The Architecture archive also includes `check_architecture.py`. Keep both files together after extraction.
For separate submissions, follow the [Agensi creator guide](https://www.agensi.io/learn/how-to-sell-skills-on-agensi).

| Archive | Purpose | Requirements |
|---|---|---|
| `mem-construct-setup.zip` | Install or diagnose project memory. | Local shell access, Git, and the [quick install](#quick-install) requirements for a new installation. |
| `mem-construct-recall.zip` | Retrieve verified project knowledge. | The local CLI or the project's MCP server with a current task ID. |
| `mem-construct-learn.zip` | Submit a candidate for review. | The local CLI or the project's MCP server with a current task ID. |
| `mem-construct-architecture.zip` | Review a project, changed files, or a pull request. | Read access to the project. The optional [checker](../README.md#review-project-architecture) requires Python 3.11 or later. |
| `mem-construct-onboard.zip` | Clone or reuse a team project, install the CLI, and review shared memories. | A local shell, Git, a team repository, and a [JSONL export](usage.md#share-selected-memories-with-a-teammate). For a new CLI installation, see [Quick install](#quick-install). |
| `mem-construct-maintain.zip` | Review domain coverage, recall quality, and stale memories. | Git and the local CLI. [Priority previews](usage.md#review-domains-in-the-cli) run locally. Model recommendations require a configured judge. In the UI, [**Tidy up**](usage.md#review-domains-in-the-ui) does the same work. |

Installing a skill does not install MemConstruct or enable automatic hooks.
