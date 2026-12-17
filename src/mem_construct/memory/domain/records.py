"""Hold the rules of a memory record that need no store.

The store applies these rules before it writes a record. This module uses only the
standard library, so a test or an adapter can check a value without a store.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict


from mem_construct.memory.domain.source_lines import SourceLine


class RecordChangedError(ValueError):
    """The candidate no longer matches the content that the user reviewed."""


class RecordSnapshot(TypedDict):
    proof: NotRequired[str]
    status: str
    text: str
    evidence: str
    proposed_example: str | None
    example: str | None
    proposed_check: list[str] | None
    kind: str
    scopes: str


class SharedRecord(TypedDict):
    """Keep only the fields that a team can exchange."""

    text: str
    evidence: str
    kind: str
    scopes: list[str]
    example: str | None


def record_digest(record: SharedRecord) -> str:
    """Identify the shared content independently of the local store."""
    content = json.dumps(
        record, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class RecordImprovement(TypedDict):
    text: str
    evidence: str
    example: str | None
    check: list[str] | None


class SourceDecision(TypedDict):
    memory: int
    action: str
    reason: str
    verification: str
    lines: list[SourceLine]
    revision: RecordImprovement | None
    clarification: NotRequired[str]
    accepted_fingerprint: NotRequired[str]
    # The decision replaced an investigation that the user did not finish.
    continues: NotRequired[bool]


def unfinished(decision: SourceDecision | None) -> SourceDecision | None:
    """Return the decision only if it is an open investigation."""
    return decision if decision and decision["action"] == "investigate" else None


# A pitfall records a verified failure cause, for example a helper that a fresh checkout leaves unchanged.
KINDS = ("fact", "procedure", "decision", "fix", "rule", "pitfall")
# A record starts as a candidate. Only a verification makes it active.
STATUSES = ("candidate", "active", "superseded", "forgotten", "contradicted")
# A verification or an acceptance check applies only to a record with one of these statuses.
VERIFIABLE_STATUSES = ("candidate", "active", "contradicted")

NOTE_MAX_CHARS = 240
TEXT_MAX_CHARS = 2000
EVIDENCE_MAX_CHARS = 4000
EXAMPLE_MAX_CHARS = 320
# A proposed check is an argument list. The user reads it before it runs.
CHECK_MAX_PARTS, CHECK_MAX_CHARS = 32, 2000


def compose_claim(
    text: str,
    evidence: str,
    applies_when: str | None,
    exceptions: str | None,
    rationale: str | None,
) -> tuple[str, str]:
    """Keep conditions in the verified claim and the reason in the evidence."""
    if applies_when and applies_when.strip():
        text = f"Applies when {applies_when.strip().rstrip('.')}. {text.strip()}"
    if exceptions and exceptions.strip():
        text = f"{text.strip()}\nExceptions: {exceptions.strip()}"
    if rationale and rationale.strip():
        evidence = f"{evidence.strip()}\nRationale: {rationale.strip()}"
    return text, evidence


class RelatedMemory(TypedDict):
    id: int
    text: str
    relation: str


# Compare claims conservatively. Similar wording alone cannot establish a conflict.
NEGATIONS = frozenset({"not", "never", "no", "cannot", "without"})
OPPOSITES = (
    {"up", "down"},
    {"before", "after"},
    {"allow", "deny"},
    {"include", "exclude"},
    {"enable", "disable"},
    {"true", "false"},
    {"minimum", "maximum"},
)
COMMON_WORDS = frozenset(
    "a an and applies are as at be by exceptions for from in is it must of on or the to when with".split()
)


def _subject(claim: str) -> set[str]:
    words = set(re.findall(r"[^\W\d_]+", claim.casefold()))
    return words - COMMON_WORDS - NEGATIONS


def shares_subject(first: str, second: str) -> bool:
    """Whether the claims share a third of the words of the shorter claim."""
    left, right = _subject(first), _subject(second)
    overlap = len(left & right)
    return overlap >= 2 and overlap * 3 >= min(len(left), len(right))


def approval_needs_proof(record: Mapping[str, Any]) -> bool:
    """Whether the submitted evidence is not enough to approve this candidate.

    A new commit makes a recommendation stale, but it does not settle an objection.
    Only a change of the memory does.
    """
    review = record["proposed_review"]
    disputed = bool(
        review
        and review["record_version"] in (None, record["record_version"])
        and (review.get("needs_verification") or not review["accept"])
    )
    conflict = any(item["relation"] == "conflict" for item in record["related"])
    return disputed or conflict or bool(record.get("source_removed"))


def possible_relation(first: str, second: str) -> str | None:
    """Suggest a comparison for a reviewer. Never change a record here."""
    if " ".join(first.split()) == " ".join(second.split()):
        return "duplicate"

    left, right = _subject(first), _subject(second)
    overlap = len(left & right)
    if overlap < 2 or overlap * 2 < max(len(left), len(right)):
        return None
    if left ^ right in OPPOSITES and len(left) == len(right):
        return "conflict"
    if left == right:
        negated = [
            bool(set(re.findall(r"\w+", s.casefold())) & NEGATIONS)
            for s in (first, second)
        ]
        numbers = [re.findall(r"\d+(?:\.\d+)?", s) for s in (first, second)]
        if negated[0] != negated[1] or (all(numbers) and numbers[0] != numbers[1]):
            return "conflict"
    return "complement"


def usable_example(example: str) -> bool:
    """Whether an example is concrete text of the permitted length."""
    return bool(example.strip()) and len(example) <= EXAMPLE_MAX_CHARS


def check_submission(text: str, evidence: str, kind: str, example: str | None) -> None:
    """Refuse a candidate that the store cannot keep."""
    has_text = bool(text.strip()) and len(text) <= TEXT_MAX_CHARS
    has_evidence = bool(evidence.strip()) and len(evidence) <= EVIDENCE_MAX_CHARS
    if not has_text or not has_evidence:
        raise ValueError("Provide a short memory and supporting evidence.")
    if kind not in KINDS:
        raise ValueError("Invalid memory kind.")
    if example is not None and not usable_example(example):
        raise ValueError(
            f"Use a concrete example of at most {EXAMPLE_MAX_CHARS} characters."
        )


def check_shared_record(record: SharedRecord) -> None:
    text, example = record["text"], record["example"]
    check_submission(text, record["evidence"], record["kind"], example)
    if text != text.strip() or (example is not None and example != example.strip()):
        raise ValueError("Remove surrounding whitespace from the claim and example.")


def checked_arguments(command: object) -> list[str]:
    """Validate the argument format, including checks in older review snapshots."""
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= CHECK_MAX_PARTS
        or not all(isinstance(part, str) and part for part in command)
        # A control character can hide part of the command on the screen of the user.
        or not all(part.isprintable() for part in command)
        or sum(len(part) for part in command) > CHECK_MAX_CHARS
    ):
        raise ValueError(
            f"Give the check as 1 to {CHECK_MAX_PARTS} non-empty, printable arguments "
            f"of at most {CHECK_MAX_CHARS} characters in total."
        )
    return list(command)


def is_manual_check(command: list[str]) -> bool:
    """Allow spaces in explicit paths and arguments, but refuse sentences as program names."""
    program = command[0]
    return " " in program and "/" not in program.partition(" ")[0]


def checked_command(command: object) -> list[str]:
    """Validate a proposed check command. It runs without a shell."""
    arguments = checked_arguments(command)
    if is_manual_check(arguments):
        raise ValueError(
            "Give the executable first. Supply each argument separately. "
            "Put manual steps in the evidence."
        )
    return arguments
