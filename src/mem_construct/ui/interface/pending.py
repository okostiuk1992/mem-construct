"""Hold the confirmations and the previews that wait for the user."""

from typing import NotRequired, TypeVar, TypedDict

from mem_construct.ui.application.verification import Verification

from mem_construct.memory.domain.records import (
    RecordImprovement,
)
from mem_construct.agents.application.summarize_task import (
    PreparedSummary,
)
from mem_construct.agents.application.judge_record import (
    PreparedRecordReview,
)
from mem_construct.memory.domain.tasks import (
    DomainSuggestion,
    TaskSummary,
    TaskSummaryContent,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent


# A confirmation is good for one run, within this time.
CONFIRMATION_SECONDS = 600


class PendingConfirmation(TypedDict):
    expires: float


ConfirmationState = TypeVar("ConfirmationState", bound=PendingConfirmation)


class PendingDelete(PendingConfirmation):
    digest: str
    memory: int
    record_version: str
    effects_version: str


class PendingTaskDelete(PendingConfirmation):
    digest: str
    task: str
    effects_version: str


class PendingTasksDelete(PendingConfirmation):
    digest: str
    tasks: list[str]
    effects_version: str


class PendingCheck(PendingConfirmation):
    digest: str
    memory: int
    purpose: str
    command: list[str]
    record_version: str


class PendingJudge(PendingConfirmation):
    digest: str
    memory: int


class PendingProposal(TypedDict):
    digest: str
    expires: float
    busy: bool


ProposalState = TypeVar("ProposalState", bound=PendingProposal)


class PendingSummary(PendingProposal):
    task: str
    prepared: PreparedSummary
    current_summary: TaskSummary | None
    judge: JudgeAgent
    proposal: TaskSummaryContent | None
    domain_suggestions: list[DomainSuggestion] | None
    result: dict[str, object] | None


class PendingRecordAssistance(PendingProposal):
    verification: NotRequired[Verification]
    assessment: dict[str, object] | None
    feedback: dict[str, str]
    memory: int
    mode: str
    prepared: PreparedRecordReview
    current_record: dict
    judge: JudgeAgent
    proposal: RecordImprovement | None
    result: dict[str, object] | None
