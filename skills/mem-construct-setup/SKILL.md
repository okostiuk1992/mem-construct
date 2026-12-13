---
name: mem-construct-setup
description: Set up or diagnose MemConstruct project memory in a local Git repository. Use this skill for CLI access, agent hooks, or MCP configuration.
---

# Set up MemConstruct

Use a local shell on macOS or Linux. Identify the target repository with `git rev-parse --show-toplevel`.
Linked worktrees share a memory store and settings.

## Check the local installation

If `memc` exists, run `memc doctor` in the target repository first.
If the report contains `store_error`, report it and any `settings_error`. Stop until the store opens.
Otherwise, check `root`, `settings.error`, `problems`, `warnings`, and the target entry in `worktrees`.
For diagnosis alone, report the findings or the missing CLI. Stop before cloning, installing, or changing configuration.
Before you reuse an existing CLI, run `memc init --help`.
If the CLI reports an unknown `init` command, request approval to upgrade the existing installation.
For an approved upgrade, identify which installation owns the executable.
Use `uv tool upgrade mem-construct` or `pipx upgrade mem-construct` only with the original package manager.
For a source installation, update the original MemConstruct checkout to an approved revision.
Check the [source build requirements](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md#requirements).
If the checkout already uses embeddings, run `make setup EXTRAS=embeddings` there. Otherwise, run `make setup`.
Do not overwrite existing command links. Repeat the capability check with the absolute path of the updated executable.
Continue only if the check succeeds.
For any other failure, report the error and stop setup.
Reuse a compatible installation.

## Install from PyPI

Skip new installation commands if the CLI already works.
If the CLI is missing, obtain authorization before installation.
Use Python 3.11 or later with SQLite FTS5 and extension loading.
On macOS, use Homebrew Python or a compatible Python from uv.
To select Python 3.14 with uv, add `--managed-python --python 3.14` after `uv tool install`.
For pipx, add `--python /absolute/path/to/python3` after `pipx install`. Substitute the compatible interpreter path.
For full-text search, run `uv tool install mem-construct`. If you use pipx, run `pipx install mem-construct` instead.
For a new installation with vector search, use `uv tool install 'mem-construct[embeddings]'` or `pipx install 'mem-construct[embeddings]'`.
Check `memc --version` after installation. If necessary, use the absolute path that the package manager reports.

## Optional vector search

For full-text search, skip this section.
If the embeddings extra is missing, obtain approval before adding it with the original installation method.
For PyPI installations, set `version` to the version number from `memc --version`.
For a uv installation from PyPI, set `python_path` to the original Python interpreter path.
For PyPI installations, stop if you cannot confirm the version or required interpreter.
For a uv installation from PyPI, run `uv tool install --reinstall --python "$python_path" "mem-construct[embeddings]==$version"`.
For a pipx installation from PyPI, run `pipx runpip mem-construct install "mem-construct[embeddings]==$version"`.
For a source build, use `make setup EXTRAS=embeddings` in the MemConstruct checkout.
Reuse a healthy worker if available.
If you need a new worker, check authorization before downloading the model.
Run `memc download-model` with the embeddings extra installed.
Start `memc worker` in a separate persistent terminal. The worker runs in the foreground.
If no persistent terminal is available, ask the user to start the worker in a separate terminal.

Run subsequent commands in the target repository.

## Choose the integration

For CLI access alone, run `memc init`. Check the result with `memc doctor`. Skip agent configuration.
Agents with local shell access can use `memc start`, `memc recall`, and `memc submit` directly.

For automatic memory, select only the requested agent.
Use `codex` for Codex, `claude` for Claude Code, or `antigravity` for Antigravity.
Confirm that the request covers local hooks, MCP configuration, and changes to the shared Git exclude file.
For example, this command installs Codex integration only in the current worktree.
It skips shared Git reminder hooks.

```sh
memc init --agent codex
memc doctor
```

Check that the requested agent reports `true` for this worktree.
Report any `not_ignored` paths. Keep machine-specific configuration out of commits.
Report problems and warnings, including worker failures. Without the worker, recall loses its vector fallback.
If task labels lack relevant domains, examine `memc catalog-draft` before proposing catalog changes.

Tell the user to start a new session.
Leave project trust and approval of hooks and MCP servers to the user.
See the [installation guide](https://github.com/okostiuk1992/mem-construct/blob/main/docs/install.md) for agent-specific approval steps.
