"""Ask Codex to judge a candidate record, and keep its review as a proposal for the user."""

import shlex

from mem_construct.agents.application.judge_verdict import COMMITS_MAX_CHARS
from mem_construct.agents.infrastructure.judge import (
    RECORD_JUDGE_INSTRUCTIONS,
    JudgeReview,
    clip,
    transcript_excerpt,
)
from mem_construct.memory.application.store import ProposedReview, Store


def record_judge_prompt(evidence: dict, commits: str) -> str:
    """Write the instructions and the evidence of one candidate for the judge."""
    record = evidence["record"]
    check = record["proposed_check"]
    sections = [
        RECORD_JUDGE_INSTRUCTIONS,
        f"Record {record['id']}. Kind: {record['kind']}. Task: {record['task']}.",
        "Claim:\n" + record["text"],
        "Evidence of the submitter:\n" + record["evidence"],
        "Proposed example:\n" + (record["proposed_example"] or "(none)"),
        "Proposed check:\n" + (shlex.join(check) if check else "(none)"),
        "Commits since the task started:\n"
        + (clip(commits, COMMITS_MAX_CHARS) or "(none known)"),
        "Transcript:\n" + (transcript_excerpt(evidence["transcripts"]) or "(none)"),
    ]
    return "\n\n".join(sections)


def build_record_judge_prompt(store: Store, memory: int) -> str:
    """Collect the evidence of a candidate while the store is open, and write the prompt."""
    evidence = store.review_evidence(memory)
    start = evidence["start_head"]
    commits = store.commits_since(start) if start and start != "unborn" else ""
    return record_judge_prompt(evidence, commits)


def save_record_review(
    store: Store, memory: int, review: JudgeReview
) -> ProposedReview:
    """Keep the review of the judge as a proposal. It changes no record."""
    return store.propose_review(memory, review["accept"], review["evidence"])
