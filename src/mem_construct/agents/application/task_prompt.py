"""Build the task prompt for summaries and domain suggestions."""

import json

from mem_construct.agents.infrastructure.judge import transcript_excerpt
from mem_construct.memory.domain.tasks import TASK_SUMMARY_MAX_CHARS

JUDGE_PROMPT_MAX_CHARS = 120_000
COMMITS_MAX_CHARS = 8000
QUERY_MAX_CHARS = 4000
# The length of each record field that a judge prompt quotes.
RECORD_FIELD_MAX_CHARS = 4000
TASK_LABELS_MAX_CHARS = 2000
MILESTONES_MAX_CHARS = 12_000
MILESTONES_MAX_COUNT = 20
OMITTED_TEXT = "\n[... text omitted to fit the judge context budget ...]\n"


def bounded_text(text: str, limit: int) -> str:
    """Keep both ends of oversized text and mark the omitted middle."""
    if len(text) <= limit:
        return text
    available = limit - len(OMITTED_TEXT)
    if available < 2:
        raise ValueError("The judge context has no space for the evidence.")
    leading = available // 2
    trailing = available - leading
    return text[:leading] + OMITTED_TEXT + text[-trailing:]


def summary_json(summary: object) -> str:
    """Keep the complete summary or report that it exceeds the supported limit."""
    serialized = json.dumps(summary, ensure_ascii=False)
    if len(serialized) > TASK_SUMMARY_MAX_CHARS:
        raise ValueError(
            "The task summary exceeds the judge context limit. "
            "Replace it with a shorter summary before you try again."
        )
    return serialized


def milestone_json(milestones: list[dict]) -> str:
    """Include recent complete assessments and report how many entries were omitted."""
    selected: list[dict] = []
    for milestone in reversed(milestones[-MILESTONES_MAX_COUNT:]):
        candidate = [milestone, *selected]
        packet = {
            "assessments": candidate,
            "omitted_count": len(milestones) - len(candidate),
        }
        if len(json.dumps(packet, ensure_ascii=False)) > MILESTONES_MAX_CHARS:
            break
        selected = candidate
    return json.dumps(
        {
            "assessments": selected,
            "omitted_count": len(milestones) - len(selected),
        },
        ensure_ascii=False,
    )


def judge_prompt(evidence: dict, commits: str, *, instructions: str) -> str:
    """Write bounded task evidence without truncating serialized JSON."""
    labels = evidence["labels"]
    task_labels = (
        f"Task {evidence['task']}. Kind: {labels['kind']}. "
        f"Domains: {', '.join(labels['scopes'])}."
    )
    sections = [
        instructions,
        bounded_text(task_labels, TASK_LABELS_MAX_CHARS),
        "Current task summary (agent-reported):\n"
        + summary_json(evidence.get("summary")),
        "Recent milestone assessments (omitted_count reports excluded entries):\n"
        + milestone_json(evidence.get("milestones", [])),
        "First query:\n"
        + bounded_text(
            evidence["queries"][0] if evidence["queries"] else "(none)", QUERY_MAX_CHARS
        ),
        "Commits since the task started:\n"
        + (bounded_text(commits, COMMITS_MAX_CHARS) or "(none known)"),
    ]
    prefix = "\n\n".join(sections) + "\n\nTranscript:\n"
    transcript_budget = JUDGE_PROMPT_MAX_CHARS - len(prefix)
    transcript = transcript_excerpt(evidence["transcripts"]) or "(none)"
    return prefix + bounded_text(transcript, transcript_budget)
