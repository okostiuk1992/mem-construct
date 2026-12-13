# MemConstruct

MemConstruct gives coding agents verified project memory across tasks.
Agents can submit a rule, an example, and the evidence behind it.
A reviewer or a passing check must confirm a candidate before agents can recall it.

Each Git repository has a local SQLite store. Linked worktrees share that store.
Teammates can exchange selected memories through Git or JSONL and review them locally.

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

## Start in a Git repository

```sh
memc init
memc ui
```

The first command prepares the local store. The second opens the review dashboard.
To connect one agent, run `memc init --agent codex`, `memc init --agent claude`, or `memc init --agent antigravity`.
This updates local agent configuration and Git exclusions. Review the project trust settings when you restart the agent.

The base package uses full-text search without an embedding worker.
For vector search, install `mem-construct[embeddings]` and follow the [worker instructions](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md).

[Project site](https://okostiuk1992.github.io/mem-construct/) · [Usage guide](https://github.com/okostiuk1992/mem-construct/blob/main/docs/usage.md) · [Source code](https://github.com/okostiuk1992/mem-construct)
