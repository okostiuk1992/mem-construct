"""Define task summaries and assessment snapshots."""

from typing import Literal, NotRequired, TypedDict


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
    worktree_root: NotRequired[str]
    summary_revision: int
    code_snapshot: str
    turn_revision: int
    # The snapshot without the domain catalog. A catalog edit does not make a verdict stale.
    code_snapshot_without_catalog: NotRequired[str]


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
    proposal: TaskSummaryContent | None
    # Catalog domains that the judge suggests for the task. The user confirms them.
    domain_suggestions: list[DomainSuggestion] | None
    error: str | None
    # A ready draft is stale when the task summary changed after its run started.
    stale: bool


class Milestone(AssessmentContext):
    id: int
    task: str
    title: str
    evidence: str
    status: str


class VerdictHistoryItem(TypedDict):
    seq: int
    task: str
    success: bool
    evidence: str
    check: list[str] | None
    status: str
    decision_evidence: str | None
    summary_revision: int | None
    code_snapshot: str | None
    turn_revision: int | None
    root: str | None
    # None for an assessment from an earlier version, which had no reason.
    reason: str | None


def check_uncached_tokens(uncached_tokens: int | None) -> None:
    """Refuse a task cost that is not a nonnegative integer. None means unknown."""
    if uncached_tokens is not None and (
        type(uncached_tokens) is not int or uncached_tokens < 0
    ):
        raise ValueError("Uncached input tokens must be a nonnegative integer.")
