"""Prepare and generate domain suggestions from task evidence."""

import json
from typing import Any

from mem_construct.agents.application.judge_verdict import judge_prompt
from mem_construct.agents.infrastructure.domain_suggestions import (
    INSTRUCTIONS,
    DomainSuggestion,
    suggest_domains,
)


def suggest_task_domains(
    codex: str, evidence: dict[str, Any], nodes: dict[str, dict[str, Any]]
) -> list[DomainSuggestion]:
    if not nodes:
        return []
    catalog = [
        {
            key: node[key]
            for key in ("id", "name", "description", "parent")
            if key in node
        }
        for node in nodes.values()
    ]
    instructions = (
        INSTRUCTIONS
        + "\n\nProject catalog:\n"
        + json.dumps(catalog, ensure_ascii=False)
    )
    if evidence["transcript_task"] != evidence["task"]:
        # The source chat can continue after the reviewed turn.
        evidence = {**evidence, "transcripts": []}
    prompt = judge_prompt(
        evidence, evidence.get("review_commit") or "", instructions=instructions
    )
    return suggest_domains(codex, prompt, set(nodes))
