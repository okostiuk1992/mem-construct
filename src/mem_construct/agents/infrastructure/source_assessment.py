"""Validate the recommendations from a single review of related source changes."""

import json
from typing import Any

from mem_construct.agents.infrastructure.judge import load_reply, run_agent
from mem_construct.agents.infrastructure.record_improvement import (
    IMPROVEMENT_SCHEMA,
    parse_record_improvement,
)
from mem_construct.agents.infrastructure.repository_evidence import PRIVATE_PATH
from mem_construct.memory.domain.records import (
    EVIDENCE_MAX_CHARS,
    RecordImprovement,
    SourceDecision,
)
from mem_construct.memory.domain.source_lines import (
    SOURCE_LINES_MAX,
    checked_source_lines,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent

ACTIONS = ("keep", "revise", "archive", "contradict", "investigate")
FIELDS: dict[str, Any] = {
    "memory": {"type": "integer"},
    "action": {"type": "string", "enum": list(ACTIONS)},
    "reason": {"type": "string", "maxLength": EVIDENCE_MAX_CHARS},
    "verification": {"type": "string", "maxLength": EVIDENCE_MAX_CHARS},
    "lines": {
        "type": "array",
        "maxItems": SOURCE_LINES_MAX,
        "items": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "line": {"type": "string"}},
            "required": ["path", "line"],
            "additionalProperties": False,
        },
    },
    "revision": {"anyOf": [IMPROVEMENT_SCHEMA, {"type": "null"}]},
}
SOURCE_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": FIELDS,
                "required": list(FIELDS),
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}


def _decision(item: Any) -> SourceDecision:
    if not isinstance(item, dict) or set(item) != set(FIELDS):
        raise RuntimeError("Return all source review fields for each memory.")
    action = item["action"]
    if type(item["memory"]) is not int or action not in ACTIONS:
        raise RuntimeError("Return a memory ID and a valid decision.")
    for key in ("reason", "verification"):
        value = item[key]
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > EVIDENCE_MAX_CHARS
        ):
            raise RuntimeError("Give a short reason and verification procedure.")
    try:
        lines = checked_source_lines(item["lines"])
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    if any(PRIVATE_PATH.search(line["path"]) for line in lines):
        raise RuntimeError("Repository review excludes this path.")
    if lines and action not in ("keep", "revise"):
        raise RuntimeError(
            "Only a retained or revised memory can have replacement lines."
        )
    if (action == "revise") != (item["revision"] is not None):
        raise RuntimeError("Supply a draft only for a revision.")
    revision = None
    if action == "revise":
        draft = parse_record_improvement(json.dumps(item["revision"]))
        revision = RecordImprovement(
            text=draft["text"],
            evidence=draft["evidence"],
            example=draft["example"],
            check=draft["check"],
        )
    return SourceDecision(
        memory=item["memory"],
        action=action,
        reason=item["reason"],
        verification=item["verification"],
        lines=lines,
        revision=revision,
    )


def assess_sources(
    judge: JudgeAgent, prompt: str, memories: list[int]
) -> list[SourceDecision]:
    reply = load_reply(run_agent(judge, prompt, SOURCE_SCHEMA))
    if (
        not isinstance(reply, dict)
        or set(reply) != {"decisions"}
        or not isinstance(reply["decisions"], list)
    ):
        raise RuntimeError("Return a list of source decisions.")
    decisions = [_decision(item) for item in reply["decisions"]]
    if sorted(item["memory"] for item in decisions) != sorted(memories):
        raise RuntimeError("Return one decision for each requested memory.")
    return decisions
