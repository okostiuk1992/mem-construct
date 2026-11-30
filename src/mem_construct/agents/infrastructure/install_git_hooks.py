"""Install the Git reminder hooks in the Git folder of a repository."""

import shlex
import sys
from pathlib import Path


from mem_construct.workspace.infrastructure.project import (
    git,
)
from mem_construct.agents.infrastructure.install_common import unchanged


# The reminder hook prints what waits for the user after a pull, after a branch
# change, and before a push. It reads the store and the catalog only. It never runs
# a check. It never blocks the push, because the store does not go with the push.
HOOK_SIGNATURE = "# mem-construct reminder hook"


GIT_HOOKS = ("post-merge", "post-checkout", "pre-push")


def hooks_folder(project: str | Path) -> tuple[Path, bool]:
    """Return the hooks folder, and whether it is in the Git folder of the repository.

    Outside it, core.hooksPath points into the worktree, where the hooks are team
    files, or to a folder that other repositories share. Install never writes there.
    """
    folder = Path(
        git(project, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    )
    common = Path(
        git(project, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    return folder, folder.resolve().is_relative_to(common.resolve())


def hook_script(name: str) -> str:
    # post-checkout gets 1 as its third argument for a branch change, 0 for files.
    guard = '[ "$3" = "1" ] || exit 0\n' if name == "post-checkout" else ""
    command = shlex.join([sys.executable, "-m", "mem_construct.cli"])
    return (
        "#!/bin/sh\n"
        f"{HOOK_SIGNATURE}. `mem-construct uninstall` removes it.\n"
        + guard
        + f'{command} --project "$(git rev-parse --show-toplevel)" remind || true\n'
    )


# Install adds the Git hooks by default, so each refusal names the way to skip them.
SKIP_GIT_HOOKS = "Or use --no-git-hooks to skip the reminder hooks."


def hook_writes(project: str | Path, remove: bool) -> list[tuple[Path, str | None]]:
    """Plan the hook files. Refuse to replace a hook that install did not write."""
    folder, owned_folder = hooks_folder(project)
    if not owned_folder:
        if remove:
            # Install never writes outside the Git folder, so there is nothing to remove.
            return []
        raise ValueError(
            f"core.hooksPath points to {folder}. Add the reminder there yourself. "
            + SKIP_GIT_HOOKS
        )
    writes: list[tuple[Path, str | None]] = []
    for name in GIT_HOOKS:
        path = folder / name
        current = path.read_text(errors="replace") if path.is_file() else ""
        owned = HOOK_SIGNATURE in current
        if path.exists() and not owned:
            if remove:
                continue
            raise ValueError(
                f"{path} exists. Add the reminder to it yourself. " + SKIP_GIT_HOOKS
            )
        text = None if remove else hook_script(name)
        if not unchanged(path, text):
            writes.append((path, text))
    return writes
