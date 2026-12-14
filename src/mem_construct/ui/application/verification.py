"""Bind each approval to one assessment and the exact preceding preview."""

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mem_construct.agents.application.judge_record import PreparedRecordReview
from mem_construct.agents.infrastructure.verification import (
    TEST_INSTRUCTIONS,
    TestDraft,
    generate_test,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import RecordChangedError, VerificationRun
from mem_construct.ui.infrastructure.verification_git import (
    check_new_files,
    commit_test,
    display_destination,
    push_destination,
    push_test,
    run_test,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent

OpenStore = Callable[[], AbstractContextManager[Store]]


def prepare_verification(
    memory: int, prepared: PreparedRecordReview, assessment: dict[str, Any]
) -> "Verification":
    if (
        not prepared.repository
        or not prepared.review_head
        or not assessment["review"].get("needs_verification")
    ):
        raise ValueError(
            "First request a review with repository evidence that identifies a verification gap."
        )
    prompt = (
        TEST_INSTRUCTIONS
        + "\n\n"
        + json.dumps(
            {
                "claim": prepared.record_snapshot["text"],
                "example": prepared.record_snapshot["proposed_example"]
                or prepared.record_snapshot["example"],
                "review": assessment["review"]["reason"],
                "missing_evidence": assessment["review"].get("missing_evidence"),
                "verification": assessment["verification"],
            },
            ensure_ascii=False,
        )
        + "\n\n"
        + prepared.repository
    )
    return Verification(memory, prepared.record_version, prepared.review_head, prompt)


@dataclass
class Verification:
    memory: int
    version: str
    head: str
    prompt: str
    run_id: str = field(default_factory=lambda: secrets.token_hex(12))
    approval: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    step: str = "generate"
    draft: TestDraft | None = None
    outcome: dict[str, Any] | None = None
    evidence: VerificationRun | None = None
    destination: str | None = None
    replies: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)

    @property
    def branch(self) -> str:
        return f"codex/verify-{self.memory}-{self.run_id[:10]}"

    @property
    def message(self) -> str:
        return f"test: add regression coverage for memory #{self.memory}"

    def check_current(self, store: Store) -> Path:
        if (
            store.head() != self.head
            or store.inspect(self.memory)["record_version"] != self.version
        ):
            raise RecordChangedError(
                "The memory or repository changed. Request a new assessment."
            )
        return store.root

    def advance(
        self, step: str, approval: object, judge: JudgeAgent, open_store: OpenStore
    ) -> dict[str, Any]:
        if step in self.replies and approval == self.replies[step][0]:
            return self.replies[step][1]
        if step != self.step or not self.approval or self.approval != approval:
            raise ValueError(
                "Review the current proposal before you approve this step."
            )
        # A retry after Git succeeded only saves the original evidence. The store checks its version.
        attaching = step == "commit" and self.evidence and self.evidence["commit"]
        with open_store() as store:
            root = store.root if attaching else self.check_current(store)
        reply: dict[str, Any]
        next_step = ""
        if step == "generate":
            draft = generate_test(judge, self.prompt)
            with open_store() as store:
                self.check_current(store)
            if draft.files:
                check_new_files(root, self.head, draft)
                next_step = "run"
            self.draft = draft
            reply = {
                "reason": draft.reason,
                "diff": draft.diff(),
                "command": draft.command,
                "base": self.head,
            }
        elif step == "run":
            reply = self.run(root, open_store)
            if reply["outcome"] == "passed":
                next_step = "commit"
        elif step == "commit":
            reply = self.commit(root, open_store)
            if self.destination:
                next_step = "push"
        elif step == "push":
            assert self.destination and self.evidence and self.evidence["commit"]
            push_test(root, self.branch, self.evidence["commit"], self.destination)
            reply = {
                "branch": self.branch,
                "commit": self.evidence["commit"],
                "pushed": True,
            }
        else:
            raise ValueError("Unknown verification action.")
        self.replies[step] = (self.approval, reply)
        self.step = next_step
        self.approval = secrets.token_urlsafe(24) if next_step else ""
        reply.update(approval=self.approval, next_step=next_step)
        return reply

    def run(self, root: Path, open_store: OpenStore) -> dict[str, Any]:
        assert self.draft
        if self.outcome is None:
            self.outcome = run_test(root, self.head, self.draft)
        result = self.outcome
        if result["timed_out"]:
            outcome = "timed out"
        elif result["exit_code"] is None:
            outcome = "did not start"
        elif result.get("inconclusive"):
            outcome = "inconclusive"
        else:
            outcome = "passed" if result["exit_code"] == 0 else "failed"
        self.evidence = VerificationRun(
            run_id=self.run_id,
            record_version=self.version,
            base=self.head,
            paths=list(self.draft.files),
            command=self.draft.command,
            diff_sha256=hashlib.sha256(self.draft.diff().encode()).hexdigest(),
            exit_code=result["exit_code"],
            outcome=outcome,
            branch=None,
            commit=None,
        )
        with open_store() as store:
            self.check_current(store)
            store.save_verification_run(self.memory, self.evidence)
        return {
            **result,
            "outcome": outcome,
            "branch": self.branch,
            "message": self.message,
            "evidence": dict(self.evidence),
        }

    def commit(self, root: Path, open_store: OpenStore) -> dict[str, Any]:
        assert self.draft and self.evidence and self.evidence["outcome"] == "passed"
        if not self.evidence["commit"]:
            commit = commit_test(root, self.head, self.draft, self.branch, self.message)
            self.evidence["branch"] = self.branch
            self.evidence["commit"] = commit
        try:
            with open_store() as store:
                store.save_verification_run(self.memory, self.evidence)
                head_changed = store.head() != self.head
        except ValueError as exc:
            raise RecordChangedError(
                f"Git created {self.evidence['commit']} on {self.branch}. "
                "The memory changed or no longer exists. MemConstruct could not attach the commit."
            ) from exc
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                f"Git created {self.evidence['commit']} on {self.branch}. "
                "MemConstruct could not save the commit reference. Retry to save it without creating another commit."
            ) from exc
        self.destination = None if head_changed else push_destination(root)
        return {
            "head_changed": head_changed,
            "destination": display_destination(self.destination)
            if self.destination
            else None,
            "branch": self.branch,
            "commit": self.evidence["commit"],
            "evidence": dict(self.evidence),
        }
