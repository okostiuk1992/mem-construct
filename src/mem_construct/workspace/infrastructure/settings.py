"""Read the memory settings: the frozen configuration and the repository settings file.

Domain and application code get the MEMORY_* settings through the functions of this
module. Infrastructure and interface adapters can read their own machine settings,
such as MEMORY_SOCKET and MEMORY_STATE.
"""

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TypedDict

from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import state_root, store_folder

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
# The score margin of a lookup. frozen-config.json holds its value.
FIRST_LOOKUP_MARGIN_SETTING = "MEMORY_FIRST_LOOKUP_MARGIN"
# Phase 2 tuned this similarity on the dev split for the selected embedder.
VECTOR_MIN_SIMILARITY = 0.35

# The repository settings file is next to the store, so every worktree reads the same
# values. A process environment variable overrides the value in the file.
SETTINGS_FILE = "settings.json"
# The model setting of each judge CLI, with its provider.
MODEL_SETTINGS = {
    "MEMORY_JUDGE_CODEX_MODEL": "codex",
    "MEMORY_JUDGE_CLAUDE_MODEL": "claude",
}
# The models, and the reasoning level of both CLIs.
JUDGE_OPTIONS = (*MODEL_SETTINGS, "MEMORY_JUDGE_EFFORT")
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
    "MEMORY_FIRST_LOOKUP_MARGIN",
    "MEMORY_LEARNED_WORDING",
    "MEMORY_DOMAIN_PROPOSALS",
    "MEMORY_SUBMIT_REMINDER",
    "MEMORY_TASK_SUMMARIES",
    "MEMORY_SUMMARY_ON_PUSH",
    "MEMORY_AUTO_APPROVE",
    "MEMORY_PLACE_MODULES",
    "MEMORY_JUDGE_PROVIDER",
    "MEMORY_JUDGE_CODEX",
    "MEMORY_JUDGE_CLAUDE",
    *JUDGE_OPTIONS,
    "MEMORY_SOCKET",
)
# Agents do not forward these variables to the MCP server. Hooks and their commands read
# them. The server reads MEMORY_PLACE_MODULES from the settings files, because a longer
# list would make each installed agent configuration out of date.
HOOK_SETTINGS = (
    "MEMORY_SUMMARY_ON_PUSH",
    "MEMORY_AUTO_APPROVE",
    "MEMORY_PLACE_MODULES",
    *JUDGE_OPTIONS,
)
# The judge CLI picks its own model or reasoning level for this value.
CLI_DEFAULT = "default"
# The settings that the user can also choose for all projects, with their values. The first
# value applies without a choice. The settings pages keep this order and put a heading
# before the first setting of each group.
CHOICES: dict[str, tuple[str, ...]] = {
    "MEMORY_AUTO_APPROVE": ("on", "off"),
    "MEMORY_SUBMIT_REMINDER": ("on", "off"),
    "MEMORY_DOMAIN_PROPOSALS": ("on", "off"),
    "MEMORY_PLACE_MODULES": ("on", "off"),
    "MEMORY_JUDGE_PROVIDER": ("codex", "claude"),
    "MEMORY_JUDGE_CODEX_MODEL": (CLI_DEFAULT,),
    "MEMORY_JUDGE_CLAUDE_MODEL": (CLI_DEFAULT,),
    # Both CLIs accept these levels.
    "MEMORY_JUDGE_EFFORT": (CLI_DEFAULT, "low", "medium", "high"),
    "MEMORY_SUMMARY_ON_PUSH": ("on", "off"),
}
# MODEL_SETTINGS also accept a model name. Each CLI knows its models, so no list is here.
# A name cannot start with a hyphen, because the CLI would read it as an option.
# The settings page uses the pattern too, so each escape must be valid in JavaScript.
MODEL_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:@\/\[\]\-]{0,199}"
# The settings of the frozen configuration stay valid in a settings file, with their
# frozen values only, so files from earlier versions still load.
# Machine paths and choices. A new profile keeps them from the current file, unless the
# profile sets them.
MACHINE_SETTINGS = (
    "MEMORY_CATALOG",
    "MEMORY_CATALOG_FORMATTER",
    "MEMORY_SOCKET",
    "MEMORY_SUMMARY_ON_PUSH",
    "MEMORY_AUTO_APPROVE",
    "MEMORY_DOMAIN_PROPOSALS",
    "MEMORY_PLACE_MODULES",
    "MEMORY_JUDGE_PROVIDER",
    "MEMORY_JUDGE_CODEX",
    "MEMORY_JUDGE_CLAUDE",
    *JUDGE_OPTIONS,
)
PROFILES: dict[str, dict[str, str]] = {
    # Both profiles enable submission reminders and change tracking.
    "default": {"MEMORY_SUBMIT_REMINDER": "on", "MEMORY_TASK_SUMMARIES": "on"},
    # This profile also saves the domain suggestions, so a default for all projects
    # cannot turn them off.
    "guarded": {
        "MEMORY_DOMAIN_PROPOSALS": "on",
        "MEMORY_SUBMIT_REMINDER": "on",
        "MEMORY_TASK_SUMMARIES": "on",
    },
}


# Earlier freezes held these settings. A shell or a settings file of an earlier version
# can still set them, so each stays a valid name with any value. No code reads them.
RETIRED_SETTINGS: tuple[str, ...] = tuple(FROZEN["retired_settings"]["names"])


def supported_choice(key: str, value: str) -> bool:
    """Whether a choice accepts this value."""
    if key in MODEL_SETTINGS:
        return re.fullmatch(MODEL_NAME_PATTERN, value) is not None
    return value in CHOICES.get(key, ())


def fixed_setting_problem(key: str, value: str) -> str | None:
    """Name the problem when a value differs from the frozen configuration."""
    if key in FIXED_SETTINGS and value != FIXED_SETTINGS[key]:
        return (
            f"{key}={value} is not supported. mem-construct runs only the frozen "
            f"configuration, {key}={FIXED_SETTINGS[key]}."
        )
    return None


def retired_setting_warnings(settings: dict[str, str]) -> list[str]:
    """Name each retired setting that is set. A retired setting has no effect."""
    return [
        f"{key} is a retired setting. It has no effect. Remove it."
        for key in RETIRED_SETTINGS
        if key in settings
    ]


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
    """Whether the hooks ask the agent for aliases and for the domains of new modules.

    A proposal changes no retrieval until the user accepts it.
    """
    return switch_setting("MEMORY_DOMAIN_PROPOSALS", "on")


def place_modules_setting() -> bool:
    """Whether an agent can write the name of its new module to an existing domain."""
    return switch_setting("MEMORY_PLACE_MODULES", "on")


def change_reviews_setting() -> bool:
    """Return whether the hooks track committed changes."""
    if "MEMORY_TASK_SUMMARIES" in os.environ:
        return switch_setting("MEMORY_TASK_SUMMARIES")
    return switch_setting("MEMORY_AGENT_VERDICTS", "on")


def summary_on_push_setting() -> bool:
    """Whether an agent push starts a summary draft immediately.

    The judge agent receives the task evidence and transcripts. The user can undo the summary.
    """
    # On by default. Set it off to send no task evidence to the judge agent after a push.
    return switch_setting("MEMORY_SUMMARY_ON_PUSH", "on")


def automatic_approval_setting() -> bool:
    """Whether a passing test command can approve a routine candidate without the user."""
    return switch_setting("MEMORY_AUTO_APPROVE", "on")


# The agent CLIs that can judge, summarize, and suggest domains on request.
JUDGE_PROVIDERS = CHOICES["MEMORY_JUDGE_PROVIDER"]


@dataclass(frozen=True)
class JudgeAgent:
    """The agent CLI that judges tasks and records, and drafts summaries and domains."""

    provider: str
    command: str
    # None keeps the default of the CLI.
    model: str | None = None
    effort: str | None = None

    @property
    def name(self) -> str:
        """The product name that the UI and the errors show."""
        return self.provider.capitalize()

    @property
    def command_setting(self) -> str:
        """The setting that names the command of this provider."""
        return f"MEMORY_JUDGE_{self.provider.upper()}"


def judge_option(key: str) -> str | None:
    """Return the model or the reasoning level of the judge. None keeps the CLI default."""
    value = os.getenv(key, CLI_DEFAULT).strip()
    if not supported_choice(key, value):
        raise ValueError(f"{key}={value} is not a supported choice.")
    return None if value == CLI_DEFAULT else value


def provider_judge(
    provider: str, model: str | None, effort: str | None = None
) -> JudgeAgent:
    """Return the judge agent of a provider with the command that its setting names."""
    command = os.getenv(f"MEMORY_JUDGE_{provider.upper()}", provider).strip()
    agent = JudgeAgent(provider, command, model, effort)
    if not command:
        raise ValueError(f"{agent.command_setting} must name the {agent.name} command.")
    return agent


def model_choice_judge(key: str, model: str) -> JudgeAgent:
    """Return the judge that a model setting names, with this model."""
    if not supported_choice(key, model):
        raise ValueError(f"{key}={model} is not a supported choice.")
    return provider_judge(MODEL_SETTINGS[key], model)


def judge_agent_setting() -> JudgeAgent:
    """The judge agent. MEMORY_JUDGE_PROVIDER picks codex, the default, or claude.

    MEMORY_JUDGE_CODEX and MEMORY_JUDGE_CLAUDE name the commands. The defaults are
    codex and claude on PATH. The CLI ignores the user configuration, so the model and
    the reasoning level come only from the MEMORY_JUDGE_* settings.
    """
    provider = os.getenv("MEMORY_JUDGE_PROVIDER", "codex").strip()
    if provider not in JUDGE_PROVIDERS:
        raise ValueError("MEMORY_JUDGE_PROVIDER must be codex or claude.")
    return provider_judge(
        provider,
        model=judge_option(f"MEMORY_JUDGE_{provider.upper()}_MODEL"),
        effort=judge_option("MEMORY_JUDGE_EFFORT"),
    )


def submit_reminder_setting() -> bool:
    """Whether each prompt asks for new knowledge, and one request or reminder follows per task.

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


def catalog_override() -> str | None:
    return os.environ.get("MEMORY_CATALOG")


def catalog_setting() -> str:
    """Return the catalog path that MEMORY_CATALOG names, or the default path."""
    override = catalog_override()
    return DEFAULT_CATALOG if override is None else override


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

    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("profile"), str)
        or not isinstance(data.get("settings"), dict)
    ):
        raise ValueError(f"{path} is not a version 1 settings file.")

    settings = data["settings"]
    if "MEMORY_AGENT_VERDICTS" in settings:
        settings.setdefault(
            "MEMORY_TASK_SUMMARIES", settings.pop("MEMORY_AGENT_VERDICTS")
        )
    for key, value in settings.items():
        if key not in PROFILE_SETTINGS or not isinstance(value, str):
            raise ValueError(f"{path} has an unsupported setting: {key}.")
        if problem := fixed_setting_problem(key, value):
            raise ValueError(f"{path}: {problem}")

    return RepositorySettings(profile=data["profile"], settings=settings)


def settings_text(profile: str, settings: dict[str, str]) -> str:
    # Earlier readers reject unknown keys in a shared version 1 file.
    if "MEMORY_TASK_SUMMARIES" in settings:
        settings = settings.copy()
        settings["MEMORY_AGENT_VERDICTS"] = settings.pop("MEMORY_TASK_SUMMARIES")
    data = {
        "version": 1,
        "profile": profile,
        "settings": dict(sorted(settings.items())),
    }
    return json.dumps(data, indent=2) + "\n"


def read_defaults(root: Path) -> dict[str, str]:
    """Return the choices of the user for all projects. The file is in the state folder."""
    found = read_settings(root)
    settings = found["settings"] if found else {}
    for key, value in settings.items():
        if not supported_choice(key, value):
            raise ValueError(
                f"{root / SETTINGS_FILE} has an unsupported setting: {key}={value}."
            )
    return settings


def save_choice(folder: Path, key: str, value: str | None) -> None:
    """Save a choice in the settings file of a store, or of all projects. None removes it."""
    if key not in CHOICES or (value is not None and not supported_choice(key, value)):
        raise ValueError(f"{key}={value} is not a supported choice.")
    found = read_settings(folder) or RepositorySettings(profile="custom", settings={})
    settings = {k: v for k, v in found["settings"].items() if k != key}
    if value is not None:
        settings[key] = value
    if settings != found["settings"]:
        atomic(folder / SETTINGS_FILE, settings_text(found["profile"], settings))


def current_choice(key: str, applied: Collection[str], cwd: str | Path = ".") -> str:
    """Return a choice as the files hold it now, for a process that runs for a long time.

    applied names the variables that apply_settings set from the files at the start.
    """
    if key in os.environ and key not in applied:
        value = os.environ[key]
    else:
        found = read_settings(store_folder(cwd))
        settings = read_defaults(state_root()) | (found["settings"] if found else {})
        value = settings.get(key, CHOICES[key][0])
    if value not in CHOICES[key]:
        raise ValueError(f"{key} must be one of {', '.join(CHOICES[key])}.")
    return value


def apply_settings(
    cwd: str | Path = ".", state: str | Path | None = None
) -> dict[str, str]:
    """Put the settings into the process environment, and return the values set.

    The settings of the repository win over the defaults for all projects. A value that the caller set in the environment stays. A process reads the file once,
    so a running MCP server sees a changed file only in a new Codex session.
    """
    found = read_settings(store_folder(cwd, state))
    settings = {
        **read_defaults(state_root(state)),
        **(found["settings"] if found else {}),
    }
    applied = {}
    for key, value in settings.items():
        if key == "MEMORY_TASK_SUMMARIES" and "MEMORY_AGENT_VERDICTS" in os.environ:
            continue
        if key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied
