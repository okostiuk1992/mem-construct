"""Ask the judge why a saved check failed."""

import json
from typing import Any

from mem_construct.agents.infrastructure.judge import RepositoryAccess, run_agent
from mem_construct.memory.domain.records import (
    CHECK_COMMAND_VERDICTS,
    CHECK_VERDICT_REASON_MAX_CHARS,
    CHECK_VERDICTS,
    checked_command,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(CHECK_VERDICTS)},
        "reason": {"type": "string"},
        "command": {
            "anyOf": [{"type": "null"}, {"type": "array", "items": {"type": "string"}}]
        },
    },
    "required": ["verdict", "reason", "command"],
    "additionalProperties": False,
}


def judge_check_failure(
    judge: JudgeAgent, prompt: str, repository: RepositoryAccess
) -> tuple[str, str, list[str] | None]:
    """Return the verdict, its reason, and a corrected command for a broken check."""
    try:
        reply = json.loads(run_agent(judge, prompt, SCHEMA, repository))
    except json.JSONDecodeError:
        raise RuntimeError("The judge did not return a valid check verdict.") from None
    if not isinstance(reply, dict):
        raise RuntimeError("The judge did not return a check verdict.")
    verdict, reason, command = (
        reply.get("verdict"),
        reply.get("reason"),
        reply.get("command"),
    )
    if verdict not in CHECK_VERDICTS:
        raise RuntimeError("The judge returned an unknown check verdict.")
    if (
        not isinstance(reason, str)
        or not 0 < len(reason.strip()) <= CHECK_VERDICT_REASON_MAX_CHARS
    ):
        raise RuntimeError(
            f"The judge gave no reason of at most {CHECK_VERDICT_REASON_MAX_CHARS} characters."
        )
    if command is None:
        return verdict, reason.strip(), None
    if verdict not in CHECK_COMMAND_VERDICTS:
        raise RuntimeError(
            "The judge proposed a command for a check that is not broken or unrelated."
        )
    try:
        return verdict, reason.strip(), checked_command(command)
    except ValueError as exc:
        raise RuntimeError(f"The judge proposed an invalid command. {exc}") from None
