"""Read the memory settings: the frozen configuration and the repository settings file.

Domain and application code get the MEMORY_* settings through the functions of this
module. Infrastructure and interface adapters can read their own machine settings,
such as MEMORY_SOCKET and MEMORY_STATE.
"""

import json
import math
import os
from importlib import resources
from pathlib import Path
from typing import TypedDict

from mem_construct.workspace.infrastructure.project import store_folder

# The frozen configuration is the only behavior. Its file is the one source of the values.
FROZEN = json.loads(
    (resources.files("mem_construct") / "frozen-config.json").read_text()
)
# The freeze left learned wording at its default, off, so it is fixed too.
FIXED_SETTINGS: dict[str, str] = {
    **FROZEN["settings"],
    "MEMORY_LEARNED_WORDING": "off",
}
# The catalog path, relative to the repository root, when MEMORY_CATALOG is not set.
DEFAULT_CATALOG = ".memory/domains.json"
# The recall size limit in bytes, when MEMORY_RECALL_TOKEN_BUDGET is not set.
DEFAULT_RECALL_TOKEN_BUDGET = 2048
# The experiment setting of the first-lookup score margin. It is not frozen.
FIRST_LOOKUP_MARGIN_SETTING = "MEMORY_FIRST_LOOKUP_MARGIN"
# Phase 2 tuned this similarity on the dev split for the selected embedder.
VECTOR_MIN_SIMILARITY = 0.35

# The repository settings file is next to the store, so every worktree reads the same
# values. A process environment variable overrides the value in the file.
SETTINGS_FILE = "settings.json"
PROFILE_SETTINGS = (
    "MEMORY_CATALOG",
    "MEMORY_CATALOG_FORMATTER",
    "MEMORY_CLASSIFIER",
    "MEMORY_RECALL_TOKEN_BUDGET",
    "MEMORY_ADAPTIVE_POLICY",
    "MEMORY_ADAPTIVE_INITIAL",
    "MEMORY_RETRIEVAL",
    "MEMORY_VECTOR_MIN_SIMILARITY",
    "MEMORY_VECTOR_GUARD",
    "MEMORY_INITIAL_SKIP",
    "MEMORY_LEARNED_WORDING",
    "MEMORY_DOMAIN_PROPOSALS",
    "MEMORY_SUBMIT_REMINDER",
    "MEMORY_AGENT_VERDICTS",
    "MEMORY_JUDGE_CODEX",
    "MEMORY_SOCKET",
)
# The settings of the frozen configuration stay valid in a settings file, with their
# frozen values only, so files from earlier versions still load.
# Machine paths, not profile values. A new profile keeps them from the current file.
MACHINE_SETTINGS = (
    "MEMORY_CATALOG",
    "MEMORY_CATALOG_FORMATTER",
    "MEMORY_SOCKET",
    "MEMORY_JUDGE_CODEX",
)
PROFILES: dict[str, dict[str, str]] = {
    # The frozen configuration is always in effect. Each profile writes the stop hook
    # requests, so the settings file shows them and a user can turn them off there.
    "default": {"MEMORY_SUBMIT_REMINDER": "on", "MEMORY_AGENT_VERDICTS": "on"},
    # This profile also asks for aliases.
    "guarded": {
        "MEMORY_DOMAIN_PROPOSALS": "on",
        "MEMORY_SUBMIT_REMINDER": "on",
        "MEMORY_AGENT_VERDICTS": "on",
    },
}


def fixed_setting_problem(key: str, value: str) -> str | None:
    """Name the problem when a value differs from the frozen configuration."""
    if key in FIXED_SETTINGS and value != FIXED_SETTINGS[key]:
        return (
            f"{key}={value} is not supported. mem-construct runs only the frozen "
            f"configuration, {key}={FIXED_SETTINGS[key]}."
        )
    return None


def check_fixed_settings() -> None:
    """Refuse an environment value that differs from the frozen configuration."""
    for key in FIXED_SETTINGS:
        value = os.environ.get(key)
        if value is not None and (problem := fixed_setting_problem(key, value)):
            raise ValueError(problem)


def switch_setting(key: str, default: str = "off") -> bool:
    """Read an on or off setting."""
    value = os.getenv(key, default)
    if value not in ("off", "on"):
        raise ValueError(f"{key} must be off or on.")
    return value == "on"


def domain_proposals_setting() -> bool:
    """Whether the hook asks the agent to propose aliases when no domain matched.

    A proposal changes no retrieval until the user accepts it.
    """
    return switch_setting("MEMORY_DOMAIN_PROPOSALS")


def agent_verdicts_setting() -> bool:
    """Whether agents can propose a verdict for a task.

    A proposed verdict trains no recall policy until the user confirms or changes it.
    """
    # On by default. A proposal changes nothing until the user decides.
    return switch_setting("MEMORY_AGENT_VERDICTS", "on")


def judge_codex_setting() -> str:
    """The Codex command that judges a task on request. The default is codex on PATH."""
    value = os.getenv("MEMORY_JUDGE_CODEX", "codex").strip()
    if not value:
        raise ValueError("MEMORY_JUDGE_CODEX must name the Codex command.")
    return value


def submit_reminder_setting() -> bool:
    """Whether the stop hook asks the agent once per task to submit what it proved.

    A submission stays a candidate until the user or a check verifies it.
    """
    # On by default. A submission stays a candidate until it is verified.
    return switch_setting("MEMORY_SUBMIT_REMINDER", "on")


def vector_min_similarity() -> float:
    value = float(os.getenv("MEMORY_VECTOR_MIN_SIMILARITY", str(VECTOR_MIN_SIMILARITY)))
    if not 0 <= value <= 1:
        raise ValueError("MEMORY_VECTOR_MIN_SIMILARITY must be between 0 and 1.")
    return value


def recall_token_budget() -> int:
    """Return the size limit of the records that one recall delivers."""
    budget = os.getenv("MEMORY_RECALL_TOKEN_BUDGET", str(DEFAULT_RECALL_TOKEN_BUDGET))
    return max(0, int(budget))


def first_lookup_margin() -> float | None:
    """Return the score margin of the first-lookup experiment, or None when it is off.

    MEMORY_FIRST_LOOKUP_MARGIN is an experiment setting outside the frozen configuration.
    Off, the default, keeps the frozen first lookup of one record.
    """
    value = os.getenv(FIRST_LOOKUP_MARGIN_SETTING, "off")
    if value == "off":
        return None
    try:
        margin = float(value)
    except ValueError:
        margin = math.nan
    if not (math.isfinite(margin) and margin >= 1):
        raise ValueError(
            f"{FIRST_LOOKUP_MARGIN_SETTING} must be off or a number of at least 1."
        )
    return margin


def catalog_setting() -> str:
    """Return the catalog path that MEMORY_CATALOG names, or the default path."""
    return os.environ.get("MEMORY_CATALOG", DEFAULT_CATALOG)


def catalog_formatter_setting() -> str:
    """Return the formatter command that the user configured."""
    return os.getenv("MEMORY_CATALOG_FORMATTER", "")


class RepositorySettings(TypedDict):
    profile: str
    settings: dict[str, str]


def read_settings(folder: Path) -> RepositorySettings | None:
    path = folder / SETTINGS_FILE
    if not path.exists():
        return None

    data = json.loads(path.read_text())
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("profile"), str)
        or not isinstance(data.get("settings"), dict)
    ):
        raise ValueError(f"{path} is not a version 1 settings file.")

    settings = data["settings"]
    for key, value in settings.items():
        if key not in PROFILE_SETTINGS or not isinstance(value, str):
            raise ValueError(f"{path} has an unsupported setting: {key}.")
        if problem := fixed_setting_problem(key, value):
            raise ValueError(f"{path}: {problem}")

    return RepositorySettings(profile=data["profile"], settings=settings)


def settings_text(profile: str, settings: dict[str, str]) -> str:
    data = {
        "version": 1,
        "profile": profile,
        "settings": dict(sorted(settings.items())),
    }
    return json.dumps(data, indent=2) + "\n"


def apply_settings(
    cwd: str | Path = ".", state: str | Path | None = None
) -> dict[str, str]:
    """Put the repository settings into the process environment, and return the values set.

    A value that the caller set in the environment stays. A process reads the file once,
    so a running MCP server sees a changed file only in a new Codex session.
    """
    found = read_settings(store_folder(cwd, state))
    applied = {}
    for key, value in (found["settings"] if found else {}).items():
        if key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied
