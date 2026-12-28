"""Hold the rules of a memory record that need no store.

The store applies these rules before it writes a record. This module uses only the
standard library, so a test or an adapter can check a value without a store.
"""

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, NotRequired, TypedDict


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


# "This replaces memory 46." A claim that replaces a part, as in "replaces the module
# part of memory 48", does not match.
PROSE_REPLACEMENT = re.compile(r"\breplaces?\s+(?:memory|record)\s+#?(\d+)", re.I)


def prose_replacements(text: str) -> list[int]:
    """Return the memory IDs that a claim says it replaces."""
    return sorted({int(found) for found in PROSE_REPLACEMENT.findall(text)})


# A path with a folder and a file extension, for example "ui/interface/handler.py".
CLAIM_PATH = re.compile(
    r"(?<![\w./:*-])((?:[\w.-]+/)+[\w.-]*\w\.[A-Za-z0-9]+)(?![\w/*-])"
)


def claim_paths(text: str) -> list[str]:
    """Return the file paths that a claim names, in order and without repeats."""
    return list(dict.fromkeys(CLAIM_PATH.findall(text)))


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
# A test name expression, as -k accepts it.
TEST_EXPRESSION = r"\w[\w ./:\[\]-]*"
# A file with the name of a test, or any file in a test folder.
TEST_FILE = (
    r"(?:[\w.-]+/)*(?:test_\w+\.py|\w+_tests?\.py|[\w.-]+\.(?:test|spec)\.[cm]?[jt]sx?)"
    r"|(?:[\w.-]+/)*(?:tests?|__tests__)/[\w./-]+"
)
FOLDER = r"[\w-]+(?:/[\w-]+)*/?"
TEST_FOLDER = r"\.|(?:[\w-]+/)*tests?(?:/[\w-]+)*/?"
# unittest imports each part of a dotted name, also from a path that is no file, and calls a
# function that the name ends with. So no folder has a dot, and names_tracked_tests checks the
# module. The standard library has its own "test" package, so a name cannot start with it.


def named_test_files(evidence: str) -> list[str]:
    """Return the test files that the evidence of a claim names."""
    return [path for path in claim_paths(evidence) if re.fullmatch(TEST_FILE, path)]


UNITTEST_FILE = r"(?!test/)(?:[\w-]+/)*(?:test_\w+|\w+_tests?)\.py"
TEST_CASE = r"(?=\w*(?:Test|Case))[A-Z]\w*(?:\.test\w*)?"
TEST_MODULE = rf"(?:tests\.(?:\w+\.)*)?(?:test_\w+|\w+_tests?)(?:\.{TEST_CASE})?"


class RunnerArguments(NamedTuple):
    """The arguments that an agent can add after a test runner. Any other one waits."""

    # Flags that only select tests or change the output.
    flags: frozenset[str]
    # Flags with a value, and the pattern of the value.
    values: dict[str, str]
    # The patterns of a test file, a test folder or a test ID.
    selectors: str


PYTEST_ARGUMENTS = RunnerArguments(
    frozenset({"-q", "-v", "-vv", "-x", "-s"}),
    {"-k": TEST_EXPRESSION, "-m": TEST_EXPRESSION},
    # pytest imports a file that the command names, also without the name of a test.
    rf"(?:{TEST_FILE})(?:::{TEST_EXPRESSION})?|{FOLDER}",
)
# Jest and Vitest have no safe flag: -v prints the version, and -t can match no test. A
# single word can be a Vitest command that runs no test, so a folder needs a slash.
SCRIPT_TESTS = rf"{TEST_FILE}|[\w-]+/{FOLDER}"
# An allowed command that ends with one of these programs can receive arguments that select
# tests. Any other command must match exactly, because an argument can start another program.
TEST_RUNNERS = {
    "pytest": PYTEST_ARGUMENTS,
    "py.test": PYTEST_ARGUMENTS,
    "unittest": RunnerArguments(
        frozenset({"-q", "-v", "-f", "-b"}),
        {
            "-k": TEST_EXPRESSION,
            "-s": TEST_FOLDER,
            "-t": TEST_FOLDER,
            "-p": r"test[\w*]*\.py|[\w*]+_tests?\.py",
        },
        rf"discover|{TEST_FOLDER}|{UNITTEST_FILE}|{TEST_MODULE}",
    ),
    "jest": RunnerArguments(frozenset(), {}, SCRIPT_TESTS),
    "vitest": RunnerArguments(frozenset(), {}, rf"run|{SCRIPT_TESTS}"),
}
# Words that select no file.
RUNNER_COMMANDS = ("discover", "run")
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
# The commands that can approve a candidate in a project without its own list. npx is not
# here, because it can download a program.
STANDARD_TEST_COMMANDS: list[list[str]] = [
    *(
        [*python, "-m", runner]
        for python in (
            ["python"],
            ["python3"],
            [".venv/bin/python"],
            ["poetry", "run", "python"],
            ["uv", "run", "python"],
        )
        for runner in ("pytest", "unittest")
    ),
    ["pytest"],
    [".venv/bin/pytest"],
    ["poetry", "run", "pytest"],
    ["uv", "run", "pytest"],
    *(
        [*launcher, runner]
        for launcher in ([], ["pnpm", "exec"])
        for runner in ("jest", "vitest")
    ),
]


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
    return _test_selectors(allowed, command) is not None


def _test_selectors(start: list[str], command: list[str]) -> list[str] | None:
    """Return the arguments that name tests, or None when one can do something else."""
    runner = TEST_RUNNERS[start[-1].rsplit("/", 1)[-1]]
    arguments = command[len(start) :]
    if any(".." in part or part.startswith("/") for part in arguments):
        return None
    selectors = []
    parts = iter(arguments)
    for part in parts:
        if part in runner.flags:
            continue
        pattern = runner.values.get(part)
        value = part if pattern is None else next(parts, "")
        # A path cannot start with an option such as -c/tmp/x.ini.
        if value.startswith("-") or not re.fullmatch(
            pattern or runner.selectors, value
        ):
            return None
        names_folder = part in ("-s", "-t")
        if names_folder or (pattern is None and value not in RUNNER_COMMANDS):
            selectors.append(value)
    return selectors


def names_tracked_tests(command: list[str], files: Collection[str]) -> bool:
    """Whether each test that the command names is in these tracked files.

    A file that Git ignores is in no commit, so its test proves nothing to others.
    """
    start = test_runner_command(command)
    if start is None:
        return True
    selectors = _test_selectors(start, command)
    if selectors is None:
        return False
    program = start[-1].rsplit("/", 1)[-1]
    return all(_names_file(program, value, files) for value in selectors)


def _names_file(program: str, selector: str, files: Collection[str]) -> bool:
    path = selector.split("::")[0].rstrip("/")
    if program in ("jest", "vitest"):
        # These programs run each test file whose path contains the text.
        return any(path in file for file in files)
    if (
        path == "."
        or path in files
        or any(file.startswith(path + "/") for file in files)
    ):
        return True
    if program != "unittest":
        return False
    parts = path.split(".")
    for end in range(len(parts), 0, -1):
        if "/".join(parts[:end]) + ".py" in files:
            rest = ".".join(parts[end:])
            return not rest or re.fullmatch(TEST_CASE, rest) is not None
    return False


def ran_no_test(command: list[str], output: str) -> bool:
    """Whether a test runner exited with 0 without one test that passed."""
    if test_runner_command(command) is None:
        return False
    count = re.search(r"^Ran (\d+) tests?", output, re.M)
    if count:
        other = re.findall(r"(?:skipped|expected failures)=(\d+)", output)
        return sum(map(int, other)) >= int(count[1])
    return re.search(r"\b[1-9]\d* passed\b", output) is None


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
    # The changed domains that can now fit a memory that does not have them.
    widened: tuple[str, ...]
    # Whether the memory has a vector.
    embedded: bool


def rank_affected_memories(
    memories: list[OutdatedMemory],
    similarity: dict[tuple[str, int], float] | None,
    threshold: float,
) -> tuple[list[int], list[int], bool]:
    """Sort the memories that a catalog change can affect, and list the others.

    A change of a domain of the memory ranks first, then the nearest widened domain,
    then an unknown earlier catalog or vector. Without a widened domain, a change affects
    only the memories of the changed domains. Without similarity, a memory that needs it
    is neither affected nor unaffected, and the result is incomplete.
    """
    scores: dict[int, float] = {}
    unaffected = []
    complete = True
    for memory in memories:
        if memory.changed is None:
            scores[memory.id] = -1.0
        elif not memory.scopes.isdisjoint(memory.changed):
            scores[memory.id] = 2.0
        elif not memory.widened:
            unaffected.append(memory.id)
        elif not memory.embedded:
            scores[memory.id] = -1.0
        elif similarity is None:
            complete = False
        else:
            nearest = max(
                similarity.get((key, memory.id), 0.0) for key in memory.widened
            )
            if nearest >= threshold:
                scores[memory.id] = nearest
            else:
                unaffected.append(memory.id)
    ranked = sorted(scores, key=lambda memory_id: (-scores[memory_id], memory_id))
    return ranked, unaffected, complete
