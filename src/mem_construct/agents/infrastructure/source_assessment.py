"""Validate the recommendations from a single review of related source changes."""

import json
import re
from typing import Any

from mem_construct.agents.infrastructure.judge import (
    RepositoryAccess,
    load_reply,
    run_agent,
)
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

REVIEW_NOTE = re.compile(
    r"(?:^|[.!?]\s+|\n)\s*(?:(?:verify|investigate|check|confirm) separately\b|"
    r"(?:open question|follow[- ]up|todo|investigation note):)",
    re.IGNORECASE,
)
ACTIONS = ("regression", "keep", "revise", "archive", "contradict", "investigate")
FIELDS: dict[str, Any] = {
    "memory": {"type": "integer"},
    "meaning_change": {"type": "string", "maxLength": EVIDENCE_MAX_CHARS},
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


def parse_source_decision(item: Any) -> SourceDecision:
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
    delta = item["meaning_change"]
    if not isinstance(delta, str) or len(delta) > EVIDENCE_MAX_CHARS:
        raise RuntimeError("Describe the change in meaning.")
    reason = item["reason"]
    revision = None
    if action == "regression":
        action = "investigate"
        reason = "Possible regression. " + reason
    if action == "revise":
        draft = parse_record_improvement(json.dumps(item["revision"]))
        revision = RecordImprovement(
            text=draft["text"],
            evidence=draft["evidence"],
            example=draft["example"],
            check=draft["check"],
        )
        gaps = [draft.get("missing_evidence"), draft.get("questions")]
        for value in (draft["text"], draft["example"], draft["evidence"]):
            if value and (note := REVIEW_NOTE.search(value)):
                gaps.append(value[note.start() :].lstrip(".!? \n"))
        if any(gaps):
            reason = "\n".join([reason, *(gap for gap in gaps if gap)])
            action, revision, lines = "investigate", None, []
        elif not delta.strip():
            action, revision = "keep", None
        else:
            reason = delta.strip() + "\n" + reason
    return SourceDecision(
        memory=item["memory"],
        action=action,
        reason=reason,
        verification=item["verification"],
        lines=lines,
        revision=revision,
    )


def assess_sources(
    judge: JudgeAgent,
    prompt: str,
    memories: list[int],
    repository: RepositoryAccess,
) -> list[SourceDecision]:
    reply = load_reply(run_agent(judge, prompt, SOURCE_SCHEMA, repository))
    if (
        not isinstance(reply, dict)
        or set(reply) != {"decisions"}
        or not isinstance(reply["decisions"], list)
    ):
        raise RuntimeError("Return a list of source decisions.")
    decisions = [parse_source_decision(item) for item in reply["decisions"]]
    if sorted(item["memory"] for item in decisions) != sorted(memories):
        raise RuntimeError("Return one decision for each requested memory.")
    return decisions
