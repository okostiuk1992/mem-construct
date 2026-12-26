"""Read and change the settings of all projects for the web UI."""

import os
import shlex
from pathlib import Path
from typing import TypedDict

from mem_construct.memory.domain.records import STANDARD_TEST_COMMANDS
from mem_construct.workspace.infrastructure.project import STORE_DIGEST, STORE_FILE
from mem_construct.workspace.infrastructure.settings import (
    CHOICES,
    MODEL_NAME_PATTERN,
    MODEL_SETTINGS,
    read_defaults,
    read_settings,
    save_choice,
    supported_choice,
)


class Choice(TypedDict):
    key: str
    options: list[str]
    # A choice with a pattern takes free text that matches it.
    pattern: str | None
    # The value for a project without its own value.
    value: str
    # The environment of this server hides both files. Agents can have another environment.
    environment: str | None


class ProjectChoices(TypedDict):
    # Only the values that the project sets itself.
    values: dict[str, str]
    problem: str | None


class ChoicesOverview(TypedDict):
    choices: list[Choice]
    projects: dict[str, ProjectChoices]
    # Why the defaults file cannot be read. No project can load its settings then.
    problem: str | None
    standard_commands: list[str]
    state: str


def _project_choices(folder: Path) -> ProjectChoices:
    try:
        found = read_settings(folder)
    except (OSError, ValueError) as exc:
        return ProjectChoices(values={}, problem=str(exc))
    settings = found["settings"] if found else {}
    values = {key: settings[key] for key in CHOICES if key in settings}
    wrong = [f"{key}={v}" for key, v in values.items() if not supported_choice(key, v)]
    return ProjectChoices(
        values=values,
        problem=f"This value is not supported: {', '.join(wrong)}." if wrong else None,
    )


def _is_store(state: Path, digest: str) -> bool:
    return bool(STORE_DIGEST.fullmatch(digest)) and (
        (state / digest / STORE_FILE).is_file()
    )


def choices_overview(state: Path) -> ChoicesOverview:
    """Return each choice with its default, and the values that projects set themselves.

    Call it under the store lock, because an open store changes the environment.
    """
    defaults: dict[str, str] = {}
    problem = None
    try:
        defaults = read_defaults(state)
    except (OSError, ValueError) as exc:
        problem = str(exc)
    return ChoicesOverview(
        choices=[
            Choice(
                key=key,
                options=list(options),
                pattern=MODEL_NAME_PATTERN if key in MODEL_SETTINGS else None,
                value=defaults.get(key, options[0]),
                environment=os.environ.get(key),
            )
            for key, options in CHOICES.items()
        ],
        projects={
            folder.name: _project_choices(folder)
            for folder in sorted(state.iterdir())
            if _is_store(state, folder.name)
        }
        if state.is_dir()
        else {},
        problem=problem,
        standard_commands=[shlex.join(command) for command in STANDARD_TEST_COMMANDS],
        state=str(state),
    )


def change_choice(
    state: Path, key: str, value: str | None, projects: list[str] | None
) -> None:
    """Save a choice for these projects, or the default without a list. None removes it."""
    if projects is None:
        save_choice(state, key, value)
        return
    if unknown := [digest for digest in projects if not _is_store(state, digest)]:
        raise ValueError(f"No project has the ID {unknown[0]}.")
    # A file that cannot be read stops the change before the first write.
    for digest in projects:
        read_settings(state / digest)
    for digest in projects:
        save_choice(state / digest, key, value)
