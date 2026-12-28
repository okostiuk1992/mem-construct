# MemConstruct

MemConstruct gives coding agents verified project memory across tasks.
Agents can submit a rule, an example, and the evidence behind it.
You or a passing test must confirm a memory before agents can recall it.
It works with Codex, Claude Code and Antigravity.

Each Git repository has a local SQLite store. Linked worktrees share that store.
Teammates can exchange selected memories through Git or JSONL and review them locally.

**If your store predates 0.4.0**, stop all agents, the UI and other processes that use MemConstruct.
Back up the entire state directory (`MEMORY_STATE` or `~/.local/state/mem-construct` by default).
The first access with 0.4.0 or later permanently deletes task verdicts, verdict proposals, verdict history and associated token costs.
A hook or `memc doctor` can trigger this migration.
MemConstruct keeps tasks, summaries, milestones, verified memories, proofs and memory reviews.
To recover the deleted data, stop MemConstruct and restore the backup with the previous version.

## What runs automatically

MemConstruct runs the first four steps by default. **Settings** in `memc ui` turns each of the first three off for one project or all projects.

- After an agent stops, MemConstruct runs the pytest, unittest, Jest or Vitest command that the agent named for a new fact or pitfall. A passing test approves the memory.
- After an agent push, MemConstruct can send task evidence and transcript excerpts to Codex or Claude. The reply becomes the task summary and can propose a memory. **Undo** restores the previous summary.
- An agent can add the name of a new module to the domain catalog and propose aliases.
- While `memc ui` or the menu bar app runs, the judge checks the domains of each memory that a catalog change affects. It gets the claim, the evidence and the example of the memory, and the catalog.
- While `memc ui` or the menu bar app runs, the judge suggests a domain for each committed module without one. It gets the path and the first 200 lines of the file, and the catalog. This check is on by default only in 0.7.0. In 0.7.1 and later, the UI asks one time before the first check.

The last two steps are the two checks. They wait until the catalog file has been unchanged for 5 minutes. They only suggest.
Turn each one off in **Project settings** of the project. They have no switch for all projects and no `MEMORY_*` variable. A check that is on can start when the UI first reads a project. To send no data from these two checks, turn them off in a file before you start the UI, as the [upgrade notes](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#upgrade-to-070) show.

Rules, revisions, imports and conflicts always wait for your decision.
A passing test does not prove that the test checks the claim, so turn automatic approval off if you do not trust the tests in the repository.

**If you upgrade from 0.7.1**, read the [notes for 0.8.0](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#upgrade-to-080) before you set a model for the review agent. Earlier versions refuse the settings file, and recall stops.
**If you upgrade from 0.6.1 or an earlier version**, read the [upgrade notes](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#upgrade-to-070) before you start the UI. The check of memories is on by default. In 0.7.0, the check of modules is also on by default.
**If you upgrade from 0.5.0 or an earlier version**, also read the [notes for 0.6.0](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#upgrade-to-060). Three defaults changed.

## Review memories

Run `memc ui`. **To review** holds new memories, and **Needs attention** holds memories whose sources or checks changed.
**Get a second opinion** asks Codex or Claude about a memory. You see the request before you send it.
**Settings** selects the agent, its model and its reasoning level.
**Tidy up** in **Domains** gathers the suggested changes of the domain catalog in one plan. Its button sends the catalog, counts, and the path and the first 200 lines of each module without a domain, and of each module that a suggested change would leave without one, to the agent. After you apply changes, the agent can also check the affected memories. It gets their claims, evidence and examples.
If the review needs verification, [give the test to your coding agent](https://github.com/okostiuk1992/mem-construct/blob/main/docs/usage.md#give-the-test-to-your-coding-agent).
Local notes can reach agents during recall. Team exports exclude notes. Keep secrets out of notes.

## Install

Use Git on macOS or Linux. Choose one command.

```sh
uv tool install mem-construct
```

```sh
pipx install mem-construct
```

Use Python 3.11 or later with SQLite FTS5 and extension loading.
On macOS, use a Python build from uv or Homebrew.

## Try a temporary project

Run `memc demo` to see a shipping rule pass a local check before a second task can recall it.
MemConstruct removes the temporary project and its memory store on exit.

## Start in a Git repository

```sh
memc init
memc ui
```

In a terminal, `memc init` detects coding agents and guides you through your first verified memory.
Press Enter to skip agent configuration. Use `memc init --non-interactive` for scripts.
The `memc ui` command opens the review dashboard.
To connect one agent, run `memc init --agent codex`, `memc init --agent claude`, or `memc init --agent antigravity`.
This updates the agent configuration on this computer and the Git exclusions. Review the project trust settings when you restart the agent.

## Install project skills

Run `memc skills install --all` in your repository for Codex or Antigravity.
For Claude Code, run `memc skills install --all --agent claude`.
The package includes Setup, Recall, Learn, Onboard, Maintain, and Architecture.
For a standalone architecture review, install only Architecture with `memc skills install architecture`.
Use `memc skills list` to check installation. Run `memc skills update` after upgrading MemConstruct.
See [project skills and MCP previews](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#manage-project-skills) for details.

## Search options

The base package uses full-text search without an embedding worker.
For vector search, install `mem-construct[embeddings]` and follow the [worker instructions](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md).

[Project site](https://okostiuk1992.github.io/mem-construct/) · [Usage guide](https://github.com/okostiuk1992/mem-construct/blob/main/docs/usage.md) · [Source code](https://github.com/okostiuk1992/mem-construct)
