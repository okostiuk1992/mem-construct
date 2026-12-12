"""Hold the rules of a memory record that need no store.

The store applies these rules before it writes a record. This module uses only the
standard library, so a test or an adapter can check a value without a store.
"""

import hashlib
import json
from typing import NotRequired, TypedDict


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


# A pitfall records a verified failure cause, for example a helper that a fresh checkout leaves unchanged.
KINDS = ("fact", "procedure", "decision", "fix", "rule", "pitfall")
# A record starts as a candidate. Only a verification makes it active.
STATUSES = ("candidate", "active", "superseded", "forgotten")
# A verification or an acceptance check applies only to a record with one of these statuses.
VERIFIABLE_STATUSES = ("candidate", "active")

TEXT_MAX_CHARS = 2000
EVIDENCE_MAX_CHARS = 4000
EXAMPLE_MAX_CHARS = 320
# A proposed check is an argument list. The user reads it before it runs.
CHECK_MAX_PARTS, CHECK_MAX_CHARS = 32, 2000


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


def checked_command(command: object) -> list[str]:
    """Validate a proposed check command. It runs without a shell."""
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
