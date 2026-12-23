"""Define task summaries and assessment snapshots."""

from typing import Literal, TypedDict


TASK_SUMMARY_MAX_CHARS = 24_000
TASK_COVERED_TURN_MAX_CHARS = 200


class SummaryChangedError(ValueError):
    """The stored summary no longer matches the generated proposal."""


class TaskSummaryContent(TypedDict):
    title: str
    goal: str
    current_state: str
    decisions: list[str]
    changes: list[str]
    validation: list[str]
    remaining: list[str]


class TaskSummary(TaskSummaryContent):
    revision: int
    covered_turn: str | None


class AssessmentContext(TypedDict):
    summary_revision: int
    code_snapshot: str
    turn_revision: int


# The summary_drafts status check allows the same values.
SummaryDraftStatus = Literal["running", "ready", "failed"]


class DomainSuggestion(TypedDict):
    id: str
    reason: str


DomainReviewStatus = Literal["agrees", "differs", "failed"]

# The lookup label of a task that matched no domain. It names no domain.
UNKNOWN_DOMAIN = "unknown"


class DomainReview(TypedDict):
    """The result of a judge domain check of a task. The user decides on a difference."""

    status: DomainReviewStatus
    suggestions: list[DomainSuggestion]
    error: str | None
    checked: float


def domain_review_status(
    current: list[str], suggested: list[str]
) -> DomainReviewStatus:
    """Compare the domains of a task with the suggestion. Order does not count."""
    known = {domain for domain in current if domain != UNKNOWN_DOMAIN}
    return "agrees" if known == set(suggested) else "differs"


class SummaryDraft(TypedDict):
    # A run that stops without a result shows as failed.
    status: SummaryDraftStatus
    started: float
    error: str | None


class AutomaticSummary(TypedDict):
    """The latest summary that a draft saved. The user can undo it until the summary changes."""

    run: float
    # The replaced summary, or None for the first summary of the task.
    previous: TaskSummary | None
    warning: str | None


class Milestone(AssessmentContext):
    id: int
    task: str
    title: str
    evidence: str
    status: str
