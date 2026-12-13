"""Ask Codex to judge a task, and keep its verdict as a proposal for the user."""

import json
from dataclasses import dataclass

from mem_construct.agents.infrastructure.judge import (
    JUDGE_INSTRUCTIONS,
    JudgeVerdict,
    run_judge,
    transcript_excerpt,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.tasks import AssessmentContext, TASK_SUMMARY_MAX_CHARS
from mem_construct.workspace.infrastructure.settings import JudgeAgent

JUDGE_PROMPT_MAX_CHARS = 120_000
COMMITS_MAX_CHARS = 8000
QUERY_MAX_CHARS = 4000
TASK_LABELS_MAX_CHARS = 2000
ASSESSMENT_MAX_CHARS = 2000
MILESTONES_MAX_CHARS = 12_000
MILESTONES_MAX_COUNT = 20
OMITTED_TEXT = "\n[... text omitted to fit the judge context budget ...]\n"


@dataclass(frozen=True)
class PreparedJudge:
    prompt: str
    assessment_context: AssessmentContext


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
            "Replace it with a shorter summary before requesting an assessment."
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


def judge_prompt(
    evidence: dict, commits: str, *, instructions: str = JUDGE_INSTRUCTIONS
) -> str:
    """Write bounded task evidence without truncating serialized JSON."""
    labels = evidence["labels"]
    task_labels = (
        f"Task {evidence['task']}. Kind: {labels['kind']}. "
        f"Domains: {', '.join(labels['scopes'])}."
    )
    assessment = json.dumps(evidence.get("assessment_context"), ensure_ascii=False)
    if len(assessment) > ASSESSMENT_MAX_CHARS:
        raise ValueError("The assessment context exceeds the judge context limit.")
    sections = [
        instructions,
        bounded_text(task_labels, TASK_LABELS_MAX_CHARS),
        "Current task summary (agent-reported):\n"
        + summary_json(evidence.get("summary")),
        "Recent milestone assessments (not final verdicts; omitted_count reports excluded entries):\n"
        + milestone_json(evidence.get("milestones", [])),
        "Assessed revision and code snapshot:\n" + assessment,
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


def prepare_judge(store: Store, task: str) -> PreparedJudge:
    """Capture the task revision before the judge runs outside the store lock."""
    evidence = store.judge_evidence(task)
    start = evidence["start_head"]
    assessment_context = evidence["assessment_context"]
    commits = (
        store.commits_since(
            start,
            worktree_root=assessment_context.get("worktree_root"),
            end=evidence["review_commit"] or "HEAD",
        )
        if start and start != "unborn"
        else ""
    )
    return PreparedJudge(judge_prompt(evidence, commits), assessment_context)


def build_judge_prompt(store: Store, task: str) -> str:
    """Build the prompt for callers that only display the evidence."""
    return prepare_judge(store, task).prompt


def save_judge_verdict(
    store: Store,
    task: str,
    verdict: JudgeVerdict,
    assessment_context: AssessmentContext | None = None,
) -> dict[str, object]:
    """Keep the verdict of the judge as a pending proposal. It is not a verdict yet.

    An unproven verdict is not a proposal. The task keeps its current state.
    """
    if verdict["success"] is None:
        raise ValueError(
            "The judge found no proof of the result and proposed no verdict. "
            f"{verdict['reason']} {verdict['evidence']} Record the verdict yourself, "
            "or ask again after the checks run."
        )
    store.propose_outcome(
        task,
        verdict["success"],
        verdict["evidence"],
        verdict["check"],
        reason=verdict["reason"],
        assessment_context=assessment_context,
    )
    return {"task": task, **verdict, "status": "pending"}


def request_verdict_proposal(
    store: Store, task: str, judge: JudgeAgent
) -> dict[str, object]:
    """Run the judge for a task and save its answer as a pending proposed verdict.

    The judge runs outside any store transaction. A caller that holds a store lock
    across the run uses the three steps directly, as the UI does.
    """
    prepared = prepare_judge(store, task)
    return save_judge_verdict(
        store, task, run_judge(judge, prepared.prompt), prepared.assessment_context
    )
