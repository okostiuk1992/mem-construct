"""Read the memory settings: the frozen configuration and the repository settings file.

Domain and application code get the MEMORY_* settings through the functions of this
module. Infrastructure and interface adapters can read their own machine settings,
such as MEMORY_SOCKET and MEMORY_STATE.
"""

import json
import os
from dataclasses import dataclass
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
# The score margin of a lookup. frozen-config.json holds its value.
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
    "MEMORY_FIRST_LOOKUP_MARGIN",
    "MEMORY_LEARNED_WORDING",
    "MEMORY_DOMAIN_PROPOSALS",
    "MEMORY_SUBMIT_REMINDER",
    "MEMORY_TASK_SUMMARIES",
    "MEMORY_SUMMARY_ON_PUSH",
    "MEMORY_JUDGE_PROVIDER",
    "MEMORY_JUDGE_CODEX",
    "MEMORY_JUDGE_CLAUDE",
    "MEMORY_SOCKET",
)
# Only hooks read these settings. Agents do not forward them to the MCP server.
HOOK_SETTINGS = ("MEMORY_SUMMARY_ON_PUSH",)
# The settings of the frozen configuration stay valid in a settings file, with their
# frozen values only, so files from earlier versions still load.
# Machine paths, not profile values. A new profile keeps them from the current file.
MACHINE_SETTINGS = (
    "MEMORY_CATALOG",
    "MEMORY_CATALOG_FORMATTER",
    "MEMORY_SOCKET",
    "MEMORY_JUDGE_PROVIDER",
    "MEMORY_JUDGE_CODEX",
    "MEMORY_JUDGE_CLAUDE",
)
PROFILES: dict[str, dict[str, str]] = {
    # The frozen configuration is always in effect. Each profile writes the stop hook
    # requests, so the settings file shows them and a user can turn them off there.
    "default": {"MEMORY_SUBMIT_REMINDER": "on", "MEMORY_TASK_SUMMARIES": "on"},
    # This profile also asks for aliases.
    "guarded": {
        "MEMORY_DOMAIN_PROPOSALS": "on",
        "MEMORY_SUBMIT_REMINDER": "on",
        "MEMORY_TASK_SUMMARIES": "on",
    },
}


# Earlier freezes held these settings. A shell or a settings file of an earlier version
# can still set them, so each stays a valid name with any value. No code reads them.
RETIRED_SETTINGS: tuple[str, ...] = tuple(FROZEN["retired_settings"]["names"])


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
    """Whether the hook asks the agent to propose aliases when no domain matched.

    A proposal changes no retrieval until the user accepts it.
    """
    return switch_setting("MEMORY_DOMAIN_PROPOSALS")


def change_reviews_setting() -> bool:
    """Return whether the hooks request summaries of committed changes."""
    if "MEMORY_TASK_SUMMARIES" in os.environ:
        return switch_setting("MEMORY_TASK_SUMMARIES")
    return switch_setting("MEMORY_AGENT_VERDICTS", "on")


def summary_on_push_setting() -> bool:
    """Whether an agent push starts a judge summary draft when its turn ends.

    The judge agent receives the task evidence and transcripts. The user applies the draft.
    """
    # On by default. Set it off to send no task evidence to the judge agent after a push.
    return switch_setting("MEMORY_SUMMARY_ON_PUSH", "on")


# The agent CLIs that can judge, summarize, and suggest domains on request.
JUDGE_PROVIDERS = ("codex", "claude")


@dataclass(frozen=True)
class JudgeAgent:
    """The agent CLI that judges tasks and records, and drafts summaries and domains."""

    provider: str
    command: str

    @property
    def name(self) -> str:
        """The product name that the UI and the errors show."""
        return self.provider.capitalize()

    @property
    def command_setting(self) -> str:
        """The setting that names the command of this provider."""
        return f"MEMORY_JUDGE_{self.provider.upper()}"


def judge_agent_setting() -> JudgeAgent:
    """The judge agent. MEMORY_JUDGE_PROVIDER picks codex, the default, or claude.

    MEMORY_JUDGE_CODEX and MEMORY_JUDGE_CLAUDE name the commands. The defaults are
    codex and claude on PATH.
    """
    provider = os.getenv("MEMORY_JUDGE_PROVIDER", "codex").strip()
    if provider not in JUDGE_PROVIDERS:
        raise ValueError("MEMORY_JUDGE_PROVIDER must be codex or claude.")
    agent = JudgeAgent(
        provider, os.getenv(f"MEMORY_JUDGE_{provider.upper()}", provider).strip()
    )
    if not agent.command:
        raise ValueError(f"{agent.command_setting} must name the {agent.name} command.")
    return agent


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

    data = json.loads(path.read_text())
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("profile"), str)
        or not isinstance(data.get("settings"), dict)
    ):
        raise ValueError(f"{path} is not a version 1 settings file.")

    settings = data["settings"]
    if "MEMORY_AGENT_VERDICTS" in settings:
        settings.setdefault("MEMORY_TASK_SUMMARIES", settings.pop("MEMORY_AGENT_VERDICTS"))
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
        if key == "MEMORY_TASK_SUMMARIES" and "MEMORY_AGENT_VERDICTS" in os.environ:
            continue
        if key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied
