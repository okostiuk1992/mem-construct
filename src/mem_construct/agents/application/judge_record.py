"""Prepare version-bound reviews and improvements for candidate memory records."""

import json
import shlex
import subprocess
from dataclasses import dataclass

from mem_construct.agents.application.task_prompt import (
    COMMITS_MAX_CHARS,
    JUDGE_PROMPT_MAX_CHARS,
    bounded_text,
    summary_json,
)
from mem_construct.agents.infrastructure.judge import (
    RECORD_JUDGE_INSTRUCTIONS,
    JudgeReview,
    transcript_excerpt,
)
from mem_construct.agents.infrastructure.record_improvement import (
    IMPROVEMENT_INSTRUCTIONS,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_records import ProposedReview
from mem_construct.memory.domain.records import RecordSnapshot

RECORD_CONTEXT_MAX_CHARS = 8000
RECORD_FIELD_MAX_CHARS = 8000


@dataclass(frozen=True)
class PreparedRecordReview:
    prompt: str
    record_version: str
    record_snapshot: RecordSnapshot


def record_judge_prompt(
    evidence: dict,
    commits: str,
    additional_context: str = "",
    *,
    instructions: str = RECORD_JUDGE_INSTRUCTIONS,
) -> str:
    """Keep record evidence bounded and preserve the complete latest task summary."""
    if (
        not isinstance(additional_context, str)
        or len(additional_context) > RECORD_CONTEXT_MAX_CHARS
    ):
        raise ValueError(
            f"Supply additional record context of at most {RECORD_CONTEXT_MAX_CHARS} characters."
        )
    record = evidence["record"]
    check = record["proposed_check"]
    sections = [
        instructions,
        bounded_text(
            f"Record {record['id']}. Kind: {record['kind']}. Task: {record['task']}. Status: {record['status']}.",
            2000,
        ),
        "Captured record version: "
        + str(evidence.get("record_version", "unversioned")),
        "Claim:\n" + bounded_text(record["text"], RECORD_FIELD_MAX_CHARS),
        "Domains: "
        + bounded_text(str(record.get("scopes", "")), RECORD_FIELD_MAX_CHARS),
        "Possible relationships with active memories (unverified comparisons):\n"
        + bounded_text(
            json.dumps(evidence.get("related", []), ensure_ascii=False),
            RECORD_FIELD_MAX_CHARS,
        ),
        "Evidence of the submitter:\n"
        + bounded_text(record["evidence"], RECORD_FIELD_MAX_CHARS),
        "Verified proof:\n"
        + bounded_text(record.get("proof") or "(none)", RECORD_FIELD_MAX_CHARS),
        "Verified example:\n"
        + bounded_text(record.get("example") or "(none)", RECORD_FIELD_MAX_CHARS),
        "Proposed example:\n"
        + bounded_text(record["proposed_example"] or "(none)", RECORD_FIELD_MAX_CHARS),
        "Proposed check:\n"
        + bounded_text(
            shlex.join(check) if check else "(none)", RECORD_FIELD_MAX_CHARS
        ),
        "Latest task summary (agent-reported):\n"
        + summary_json(evidence.get("task_summary")),
        "Additional user context (user-reported evidence):\n"
        + json.dumps(additional_context, ensure_ascii=False),
        "Commits since the task started:\n"
        + (bounded_text(commits, COMMITS_MAX_CHARS) or "(none known)"),
    ]
    prefix = "\n\n".join(sections) + "\n\nTranscript:\n"
    return prefix + bounded_text(
        transcript_excerpt(evidence["transcripts"]) or "(none)",
        JUDGE_PROMPT_MAX_CHARS - len(prefix),
    )


def _prepare_record(
    store: Store,
    memory: int,
    additional_context: str,
    instructions: str,
    *,
    allow_active: bool = False,
) -> PreparedRecordReview:
    evidence = store.review_evidence(memory, allow_active=allow_active)
    start = evidence["start_head"]
    commits = ""
    if start and start != "unborn":
        try:
            commits = store.commits_since(
                start, worktree_root=evidence["worktree_root"]
            )
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            commits = f"Commit evidence is unavailable for this task worktree: {exc}"
    return PreparedRecordReview(
        record_judge_prompt(
            evidence, commits, additional_context, instructions=instructions
        ),
        evidence["record_version"],
        evidence["record_snapshot"],
    )


def prepare_record_review(
    store: Store, memory: int, additional_context: str = ""
) -> PreparedRecordReview:
    """Capture the record version before the review runs outside the store lock."""
    return _prepare_record(store, memory, additional_context, RECORD_JUDGE_INSTRUCTIONS)


def prepare_record_improvement(
    store: Store, memory: int, additional_context: str = ""
) -> PreparedRecordReview:
    """Capture a candidate improvement or active-record revision without changing either."""
    return _prepare_record(
        store, memory, additional_context, IMPROVEMENT_INSTRUCTIONS, allow_active=True
    )


def build_record_judge_prompt(store: Store, memory: int) -> str:
    """Build a review prompt for callers that only display the evidence."""
    return prepare_record_review(store, memory).prompt


def save_record_review(
    store: Store,
    memory: int,
    review: JudgeReview,
    *,
    expected_version: str | None = None,
    record_snapshot: RecordSnapshot | None = None,
) -> ProposedReview:
    """Save a recommendation bound to the reviewed record version without verifying it."""
    return store.propose_review(
        memory,
        review["accept"],
        review["evidence"],
        reason=review["reason"],
        expected_version=expected_version,
        record_snapshot=record_snapshot,
    )
