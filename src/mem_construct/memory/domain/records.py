"""Hold the rules of a memory record that need no store.

The store applies these rules before it writes a record. This module uses only the
standard library, so a test or an adapter can check a value without a store.
"""

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict


from mem_construct.memory.domain.source_lines import SourceLine


# Pytest exits with this code when it cannot find a test that the command names.
PYTEST_USAGE_ERROR = 4
PYTEST_PROGRAMS = frozenset({"pytest", "py.test"})
# An argument after one of these names the program that runs, as in `poetry run pytest`.
RUNNER_ARGUMENTS = frozenset({"run", "-m"})


def is_check_out_of_date(command: list[str], exit_code: int) -> bool:
    """Tell whether a failed check no longer runs its test, so it proves nothing about the claim."""
    if exit_code != PYTEST_USAGE_ERROR:
        return False
    for index, part in enumerate(command):
        names_program = index == 0 or command[index - 1] in RUNNER_ARGUMENTS
        if names_program and part.rsplit("/", 1)[-1] in PYTEST_PROGRAMS:
            return True
    return False


def describe_check_failure(command: list[str], exit_code: int | None) -> str:
    """Name the result of a failed check. A failure before exit codes were saved has no code."""
    if exit_code is None:
        return "Check failed"
    # A negative code is the signal that stopped the command.
    if exit_code < 0:
        return f"Check stopped by signal {-exit_code}"
    if is_check_out_of_date(command, exit_code):
        return f"Check out of date (pytest exit code {exit_code})"
    return f"Check failed with exit code {exit_code}"


# How the judge reads a failed check.
CHECK_VERDICTS = ("broken", "unrelated", "environment", "disproved")
# The verdicts that can propose a corrected or narrower check command.
CHECK_COMMAND_VERDICTS = ("broken", "unrelated")
# The verdict when the judge gave no valid answer.
CHECK_VERDICT_FAILED = "failed"
CHECK_VERDICT_REASON_MAX_CHARS = 500


class CheckFailure(TypedDict):
    """The latest failed run of a saved check, with the end of its output."""

    seq: int
    command: list[str]
    exit_code: int
    output: str


class CheckVerdict(TypedDict):
    """The judge's reading of one failed check run."""

    verdict: str
    reason: str
    # A corrected or narrower check command, only for a broken check or an unrelated failure.
    command: list[str] | None
    checked: float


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
# A proposed check is an argument list. The user reads it before it runs, or allows its
# command for automatic approval.
CHECK_MAX_PARTS, CHECK_MAX_CHARS = 32, 2000
REPLACEMENTS_MAX, REPLACEMENT_REASON_MAX_CHARS = 5, 300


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


class Replacement(TypedDict):
    """A memory that a new claim replaces, as an agent names it."""

    memory: int
    reason: str


def checked_replacements(value: object) -> list[Replacement]:
    """Validate the memories that a submission replaces."""
    if not isinstance(value, list) or len(value) > REPLACEMENTS_MAX:
        raise ValueError(f"Name at most {REPLACEMENTS_MAX} memories to replace.")
    checked: dict[int, Replacement] = {}
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"memory", "reason"}
            or type(item["memory"]) is not int
            or not isinstance(item["reason"], str)
            or not 1 <= len(item["reason"].strip()) <= REPLACEMENT_REASON_MAX_CHARS
        ):
            raise ValueError(
                "Give each replaced memory as its memory ID and a reason of at most "
                f"{REPLACEMENT_REASON_MAX_CHARS} characters."
            )
        checked[item["memory"]] = Replacement(
            memory=item["memory"], reason=item["reason"].strip()
        )
    return list(checked.values())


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


def approval_needs_proof(
    record: Mapping[str, Any], retired: Collection[int] = ()
) -> bool:
    """Whether the submitted evidence is not enough to approve this candidate.

    A new commit makes a recommendation stale, but it does not settle an objection.
    Only a change of the memory does. The approval also retires the memories in retired,
    so a conflict with one of them ends.
    """
    review = record["proposed_review"]
    disputed = bool(
        review
        and review["record_version"] in (None, record["record_version"])
        and (review.get("needs_verification") or not review["accept"])
    )
    conflict = any(
        item["relation"] == "conflict" and item["id"] not in retired
        for item in record["related"]
    )
    return disputed or conflict or bool(record.get("source_removed"))


# A passing check can approve these kinds without the user. A business rule needs an example
# that the user accepts.
AUTOMATIC_KINDS = ("fact", "pitfall")
# The proof of an automatic approval starts with this text, so the user can find and undo it.
AUTOMATIC_PROOF = "Automatic check: "
APPROVAL_COMMANDS_MAX = 20
# An allowed command that ends with one of these programs can receive arguments that select
# tests. Any other command must match exactly, because an argument can start another program.
# The value lists the flags that only select tests or change the output. Any other option waits
# for the user. Jest and Vitest have none: -v prints the version, and -t can match no test.
PYTEST_FLAGS = frozenset({"-q", "-v", "-vv", "-x", "-s", "-k", "-m"})
TEST_RUNNERS = {
    "pytest": PYTEST_FLAGS,
    "py.test": PYTEST_FLAGS,
    "unittest": frozenset({"-q", "-v", "-f", "-b", "-k", "-s", "-p", "-t"}),
    "jest": frozenset(),
    "vitest": frozenset(),
}
# These launchers give the arguments after the program to the program.
TEST_LAUNCHERS = frozenset(
    {
        ("poetry", "run"),
        ("uv", "run"),
        ("pipenv", "run"),
        ("pdm", "run"),
        ("pnpm", "exec"),
        ("npx",),
    }
)
# A test path, a test ID or a name expression inside the repository.
TEST_SELECTOR = re.compile(r"(?!.*\.\.)\w[\w ./:\[\]-]*")


def is_automatic_approval(status: str, proof: str | None) -> bool:
    return status == "active" and (proof or "").startswith(AUTOMATIC_PROOF)


def checked_approval_commands(commands: list[list[str]]) -> list[list[str]]:
    """Validate the test commands that can run and approve without the user."""
    if len(commands) > APPROVAL_COMMANDS_MAX:
        raise ValueError(f"Allow at most {APPROVAL_COMMANDS_MAX} commands.")
    return [checked_arguments(command) for command in commands]


def test_runner_command(command: list[str]) -> list[str] | None:
    """Return the start of a command through its test runner, or None without one."""
    for index, part in enumerate(command):
        before = tuple(command[:index])
        if before[-1:] == ("-m",) and "python" in "".join(before[-2:-1]):
            before = before[:-2]
        names_program = not before or before in TEST_LAUNCHERS
        if names_program and part.rsplit("/", 1)[-1] in TEST_RUNNERS:
            return command[: index + 1]
    return None


def allows_command(allowed: list[str], command: list[str]) -> bool:
    """Whether the command is the allowed command, or selects tests of its test runner."""
    if command == allowed:
        return True
    if test_runner_command(allowed) != allowed or command[: len(allowed)] != allowed:
        return False
    flags = TEST_RUNNERS[allowed[-1].rsplit("/", 1)[-1]]
    return all(
        part in flags or TEST_SELECTOR.fullmatch(part)
        for part in command[len(allowed) :]
    )


def can_approve_automatically(
    record: Mapping[str, Any], commands: list[list[str]]
) -> bool:
    """Whether a passing check is enough to approve this candidate without the user."""
    command = record["proposed_check"]
    if record["status"] != "candidate" or not command or record.get("manual_check"):
        return False
    routine = (
        record["kind"] in AUTOMATIC_KINDS
        and record["revision_of"] is None
        and record["source_freshness"] in ("current", "untracked")
    )
    # The user compares memories, so any relation that needs a comparison waits.
    compared = (
        approval_needs_proof(record)
        or record["possible_duplicate"]
        or record["newer_claim"]
        or record["held_by"]
        or any(item["relation"] == "duplicate" for item in record["related"])
        # The user already decided on this memory once.
        or any(
            entry["event"] in ("accepted", "rejected")
            for entry in record["review_history"]
        )
        or any(
            old["status"] == "active" or old["changed"] for old in record["replaces"]
        )
    )
    return (
        routine
        and not compared
        and any(allows_command(allowed, command) for allowed in commands)
    )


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


DIRECTORY_FLAGS = frozenset({"-C", "--directory", "--prefix", "--rootdir"})
_PATH_HINT_CHARS = frozenset("/\\")


def absolute_directory_flag_args(command: list[str]) -> list[str]:
    """Return directory-changing flag arguments that specify an absolute path."""
    found: list[str] = []
    skip_next = False
    for index, arg in enumerate(command[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if arg.startswith("-C/"):
            found.append(arg[2:])
            continue
        if arg in DIRECTORY_FLAGS:
            if index + 1 < len(command) and command[index + 1].startswith("/"):
                found.append(command[index + 1])
                skip_next = True
            continue
        for flag in DIRECTORY_FLAGS:
            if flag.startswith("--") and arg.startswith(f"{flag}="):
                value = arg.partition("=")[2]
                if value.startswith("/"):
                    found.append(value)
                break
    return found


def check_command_paths(command: list[str]) -> list[str]:
    """Extract repository-relative file paths from a check command's arguments."""
    paths: list[str] = []
    for arg in command[1:]:
        if arg.startswith(("-", "::")):
            continue
        candidate = arg.split("::", 1)[0].replace("\\", "/")
        if not candidate or candidate.startswith("/"):
            continue
        while candidate.startswith("./"):
            candidate = candidate[2:]
        candidate = candidate.rstrip("/")
        if not candidate or candidate.startswith("-"):
            continue
        if any(ch in candidate for ch in _PATH_HINT_CHARS) or (
            "." in candidate and not candidate.startswith(".")
        ):
            paths.append(candidate)
    return paths


@dataclass(frozen=True)
class OutdatedMemory:
    """An active memory whose domains were set with an earlier catalog."""

    id: int
    scopes: frozenset[str]
    # The domains that changed since that catalog, or None when that catalog is unknown.
    changed: tuple[str, ...] | None
    # Whether the memory has a vector.
    embedded: bool


def rank_affected_memories(
    memories: list[OutdatedMemory],
    similarity: dict[tuple[str, int], float] | None,
    threshold: float,
) -> tuple[list[int], list[int], bool]:
    """Sort the memories that a catalog change can affect, and list the others.

    A change of a domain of the memory ranks first, then the nearest changed domain,
    then an unknown earlier catalog or vector. Without similarity, a memory that needs it
    is neither affected nor unaffected, and the result is incomplete.
    """
    scores: dict[int, float] = {}
    unaffected = []
    complete = True
    for memory in memories:
        if memory.changed is not None and memory.scopes & set(memory.changed):
            scores[memory.id] = 2.0
        elif memory.changed is None or not memory.embedded:
            scores[memory.id] = -1.0
        elif similarity is None:
            complete = False
        else:
            nearest = max(
                (similarity.get((key, memory.id), 0.0) for key in memory.changed),
                default=0.0,
            )
            if nearest >= threshold:
                scores[memory.id] = nearest
            else:
                unaffected.append(memory.id)
    ranked = sorted(scores, key=lambda memory_id: (-scores[memory_id], memory_id))
    return ranked, unaffected, complete
