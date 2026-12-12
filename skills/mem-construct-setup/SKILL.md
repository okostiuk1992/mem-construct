---
name: mem-construct-setup
description: Set up or diagnose MemConstruct project memory in a local Git repository. Use this skill for CLI access, agent hooks, or MCP configuration.
---

# Set up MemConstruct

Use a local shell on macOS or Linux. Identify the target repository with `git rev-parse --show-toplevel`.
Keep the MemConstruct checkout separate from the target project.
Linked worktrees share a memory store and settings.

## Check the local installation

If `memc` exists, run `memc doctor` in the target repository first.
If the report contains `store_error`, report it and any `settings_error`. Stop until the store opens.
Otherwise, check `root`, `settings.error`, `problems`, `warnings`, and the target entry in `worktrees`.
For diagnosis alone, report the findings or the missing CLI. Stop before cloning, installing, or changing configuration.
Reuse a working installation.

Check the user's authorization before cloning, installing dependencies, or downloading the model.
If the CLI is missing, use an existing [MemConstruct checkout](https://github.com/okostiuk1992/mem-construct) or clone it into a new directory.
The source build requires Git, Make, Poetry 2.5.1 and Python 3.15.2 with SQLite FTS5 and extension loading.
On macOS, use Homebrew Python.

Run these commands in the MemConstruct checkout for a fresh installation.

```sh
make setup EXTRAS=embeddings &&
poetry run mem-construct download-model
```

Reuse an existing healthy worker.
Otherwise, run `poetry run mem-construct worker` in a separate persistent terminal in the MemConstruct checkout.
The worker runs in the foreground. Keep it out of the shell that runs the setup commands.
If no persistent terminal is available, ask the user to start the worker in a separate terminal.

Use the absolute path to the checkout's `.venv/bin/memc` when `memc` is outside the shell's search path.
Run subsequent commands in the target repository.

## Choose the integration

For CLI access alone, run `memc doctor`. Skip agent configuration.
Agents with local shell access can use `memc start`, `memc recall`, and `memc submit` directly.

For automatic memory, select only the requested agent.
Use `codex` for Codex, `claude` for Claude Code, or `antigravity` for Antigravity.
Confirm that the request covers local hooks, MCP configuration, and changes to the shared Git exclude file.
For example, this command installs Codex integration only in the current worktree.
It skips shared Git reminder hooks.

```sh
memc install --agent codex --no-git-hooks
memc doctor
```

Check that the requested agent reports `true` for this worktree.
Report any `not_ignored` paths. Keep machine-specific configuration out of commits.
Report problems and warnings, including worker failures. Without the worker, recall loses its vector fallback.
If task labels lack relevant domains, examine `memc catalog-draft` before proposing catalog changes.

Tell the user to start a new session.
Leave project trust and approval of hooks and MCP servers to the user.
See the [installation guide](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md) for agent-specific approval steps.
