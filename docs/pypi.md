# MemConstruct

MemConstruct gives coding agents verified project memory across tasks.
Agents can submit a rule, an example, and the evidence behind it.
A reviewer or a passing check must confirm a candidate before agents can recall it.

Each Git repository has a local SQLite store. Linked worktrees share that store.
Teammates can exchange selected memories through Git or JSONL and review them locally.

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

## Review memories in 0.5.0

Open **Overview** to find pending reviews. Compare related rules, their conditions and their exceptions.
Local notes can reach agents during recall. Team exports exclude notes. Keep secrets out of notes.
Use **Ask Codex** or **Ask Claude** to preview a review request with optional committed repository excerpts.
Check the request before sending it. Review [generated tests](https://github.com/okostiuk1992/mem-construct/blob/main/docs/usage.md#create-a-verification-test) before execution.
Tests run with your permissions and can access files and the network. A passing result supplies evidence without activating the memory.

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
This updates local agent configuration and Git exclusions. Review the project trust settings when you restart the agent.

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
