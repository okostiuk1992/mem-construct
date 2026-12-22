"""Review candidate records one by one, and run the checks that agents proposed.

A record enters retrieval only when the user accepts it with a proof, or when a check
that the user chose to run passes. A proposed command never runs without a key press.
"""

import hashlib
import json
import re
import shlex
import subprocess
from collections.abc import Callable
from typing import Any, TypedDict

from mem_construct.classification.domain.catalog import (
    BackgroundScopedRecord,
    BroadDomain,
    background_scoped_records,
    broad_domains,
    classify,
    module_names,
    path_domains,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_coverage,
    shared_modules,
)
from mem_construct.memory.application.checks import run_check
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import TaskLookup
from mem_construct.memory.domain.records import (
    VERIFIABLE_STATUSES,
    check_command_paths,
)
from mem_construct.memory.infrastructure.team_git import MAX_TEAM_BYTES, TEAM_FILE
from mem_construct.memory.interface.team import team_file
from mem_construct.workspace.infrastructure.project import committed_changed_files

# The number of recent tasks whose first prompts show how the catalog labels tasks.
RECENT_TASKS = 50
DOMAIN_HEALTH_WINDOWS = (10, RECENT_TASKS, 200)

ACTIONS = {
    "c": "run the proposed check",
    "a": "accept with your proof",
    "e": "edit the example",
    "d": "change the domains",
    "r": "reject",
    "s": "skip",
    "q": "quit",
}


def visible(text: str) -> str:
    """Escape each character that a terminal does not print as itself.

    An agent writes the claim, the evidence, the example, and the command. A control
    character could otherwise hide or fake a line of the review screen.
    """
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
        for ch in text
    )


def show(record: dict) -> str:
    domains = ", ".join(json.loads(record["scopes"]))
    lines = [
        "",
        visible(
            f"[{record['id']}] {record['kind']} | domains {domains}"
            f" | task {record['task']} | revision {record['revision'][:12]}"
        ),
        f"Claim: {visible(record['text'])}",
        f"Evidence: {visible(record['evidence'])}",
    ]

    for match in record.get("related", []):
        lines.append(
            f"Possible {match['relation']} with #{match['id']}: {visible(match['text'])}"
        )
    newer = record.get("newer_claim")
    if newer:
        lines.append(
            f"Possibly out of date. The same task later submitted #{newer['id']}: {visible(newer['text'])}"
        )
    if record["proposed_example"]:
        lines.append(f"Proposed example: {visible(record['proposed_example'])}")
    if record.get("manual_check"):
        lines.append(f"Manual verification: {visible(record['manual_check'])}")
    elif record["proposed_check"]:
        lines.append(f"Proposed check: {visible(shlex.join(record['proposed_check']))}")
    for source in record.get("source_lines", []):
        removed = (
            f" (removed in {source['commit'][:12]})"
            if source["state"] == "removed"
            else ""
        )
        lines.append(
            f"Source line{removed}: {visible(source['path'])}: {visible(source['line'])}"
        )

    return "\n".join(lines)


def review(
    store: Store, ask: Callable[[str], str], say: Callable[[str], None]
) -> dict[str, int]:
    """Walk through the candidates. Return the number of each decision."""
    counts = {"accepted": 0, "rejected": 0, "skipped": 0}
    try:
        for record in store.candidates():
            if not decide(store, record, ask, say, counts):
                break
    except (EOFError, KeyboardInterrupt):
        # The user stopped. The decisions so far are saved.
        say("")
    return counts


def decide(
    store: Store,
    record: dict,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    counts: dict[str, int],
) -> bool:
    """Ask for one decision on a record. Return False when the user quits.

    Each change requires that the record is still a candidate, so a decision made
    in another process is never overwritten.
    """
    say(show(record))

    memory, example = record["id"], record["proposed_example"]
    version = record["record_version"]
    runnable = record["proposed_check"] and not record.get("manual_check")
    keys = [k for k in ACTIONS if k != "c" or runnable]
    menu = " ".join(f"[{k}] {ACTIONS[k]}" for k in keys)

    while True:
        choice = ask(f"{menu}\n> ").strip().lower()
        if choice == "q":
            return False
        if choice == "s":
            counts["skipped"] += 1
            return True
        if choice not in keys:
            say("Choose one of the keys.")
            continue
        try:
            if choice == "e":
                example = (
                    ask(f"Example [{visible(example or '')}]: ").strip() or example
                )
            elif choice == "d":
                domains = ask("Domain IDs, separated by spaces: ").split()
                if not domains:
                    say("Give at least one domain ID.")
                    continue
                changed = store.edit(
                    memory,
                    "scope",
                    scopes=domains,
                    expect="candidate",
                    expected_version=version,
                )
                version = changed["record_version"]
                say(f"Domains: {', '.join(json.loads(changed['scopes']))}")
            elif choice == "r":
                store.edit(
                    memory, "forget", expect="candidate", expected_version=version
                )
                counts["rejected"] += 1
                return True
            else:
                if record["kind"] == "rule" and not example:
                    # A business rule enters retrieval only with an example the user saw.
                    example = ask("A rule needs an example. Example: ").strip()
                    if not example:
                        continue
                if choice == "c":
                    current = store.inspect(memory)
                    if current["status"] != "candidate":
                        raise ValueError("The record is no longer candidate.")
                    if current["proposed_check"] != record["proposed_check"]:
                        raise ValueError(
                            "The suggested check changed. Review it again."
                        )
                    command = current["proposed_check"]
                    say(f"Running: {visible(shlex.join(command))}")
                    code, _ = run_check(
                        store,
                        memory,
                        command,
                        example,
                        "candidate",
                        expected_version=version,
                    )
                    if code:
                        say(f"The check failed with exit code {code}.")
                        continue
                else:
                    proof = ask("Proof, what you checked: ").strip()
                    if not proof:
                        continue
                    store.edit(
                        memory,
                        "verify",
                        proof,
                        example=example,
                        expect="candidate",
                        expected_version=version,
                    )
                counts["accepted"] += 1
                return True
        except ValueError as exc:
            say(f"Not done: {visible(str(exc))}")
            if "no longer candidate" in str(exc):
                return True


# A saved check counts as old when this many commits came after the run that saved it.
OLD_CHECK_COMMITS = 20


def catalog_labels(store: Store, text: str) -> list[str]:
    """Return the domains that the catalog in effect gives the text."""
    # A domain tag skips the catalog words, and it can name an old domain.
    text = re.sub(r"@domain\([^)]*\)", " ", text)
    scopes = classify(text, store.nodes)["scopes"]
    if not isinstance(scopes, list):
        raise TypeError("The classifier returned no scope list.")
    return [str(scope) for scope in scopes]


class CatalogScopeProblems(TypedDict):
    broad_domains: list[BroadDomain]
    background_scoped_records: list[BackgroundScopedRecord]


class CatalogSample(TypedDict):
    lookups: list[TaskLookup]
    active: list[list[str]]
    labels: list[list[str]]
    stored: list[tuple[int, list[str]]]


def sample_fingerprint(sample: CatalogSample) -> str:
    """Identify changes to the evidence without returning prompts or claims."""
    return hashlib.sha256(json.dumps(sample, sort_keys=True).encode()).hexdigest()


def catalog_sample(store: Store, recent: int = RECENT_TASKS) -> CatalogSample:
    """Compare current catalog matches on prompts and claims with saved record scopes."""
    # A reminder runs in Git hooks, so read the records without their delivery counts.
    records = [
        r for r in store.record_summaries() if r["status"] in VERIFIABLE_STATUSES
    ]
    lookups = store.recent_task_lookups(recent)
    texts = [row["prompt"] for row in lookups] + [r["text"] for r in records]
    stored = [(int(r["id"]), list(json.loads(r["scopes"]))) for r in records]
    return {
        "lookups": lookups,
        "active": [
            scopes for r, (_, scopes) in zip(records, stored) if r["status"] == "active"
        ],
        "labels": [catalog_labels(store, text) for text in texts],
        "stored": stored,
    }


def catalog_scope_problems(
    store: Store, recent: int = RECENT_TASKS
) -> CatalogScopeProblems:
    """Find broad domains and records that keep a background scope beside another."""
    sample = catalog_sample(store, recent)
    return {
        "broad_domains": broad_domains(store.nodes, sample["labels"]),
        "background_scoped_records": background_scoped_records(
            store.nodes, sample["stored"]
        ),
    }


def reminder(store: Store) -> str:
    """Return one line about the work that waits for the user, or an empty string."""
    parts = []
    candidates = store.candidate_count()
    if candidates:
        parts.append(f"{candidates} candidates to review (mem-construct review)")
    aliases = len(store.alias_proposals())
    if aliases:
        parts.append(f"{aliases} alias proposals (mem-construct aliases list)")

    if store.nodes:
        path = store.catalog_path()
        coverage = catalog_coverage(store.root, store.nodes, shared_modules(path))
        uncovered = coverage["uncovered_modules"]
        if uncovered:
            parts.append(
                f"modules without a domain: {', '.join(uncovered[:3])} (mem-construct ui)"
            )
        if coverage["stale_module_aliases"] or coverage["stale_shared_modules"]:
            parts.append("catalog names removed modules (mem-construct catalog-check)")
        problems = catalog_scope_problems(store)
        broad = [d["domain"] for d in problems["broad_domains"]]
        if broad:
            parts.append(
                f"domains that label most tasks: {', '.join(broad[:3])} "
                "(mem-construct catalog-check)"
            )
        scoped = problems["background_scoped_records"]
        if scoped:
            parts.append(
                f"{len(scoped)} records keep a background scope (mem-construct catalog-check --fix-scopes)"
            )

    waiting = len(store.open_source_reviews())
    if waiting:
        parts.append(f"{waiting} source reviews wait for a decision (mem-construct ui)")

    team_updates = pending_team_changes(store)
    if team_updates:
        parts.append(
            f"{team_updates} team memory changes to review (mem-construct sync pull)"
        )

    old = len(stale_checks(store))

    if old:
        parts.append(
            f"{old} saved checks ran {OLD_CHECK_COMMITS}+ commits ago (mem-construct recheck --stale)"
        )

    return "mem-construct: " + "; ".join(parts) if parts else ""


def pending_team_changes(store: Store) -> int:
    """Return unapplied team memory changes in local .memory/team.jsonl without network calls."""
    memory_dir = store.root / ".memory"
    path = store.root / TEAM_FILE
    if memory_dir.is_symlink() or path.is_symlink() or not path.is_file():
        return 0
    try:
        if path.stat().st_size > MAX_TEAM_BYTES:
            return 0
        data = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0
    if not data.strip():
        return 0
    try:
        changes = team_file(data)
        plan = store.preview_team(changes)
    except ValueError:
        return 0
    return sum(item["status"] != "unchanged" for item in plan["items"])


class CheckCommand(TypedDict):
    command: list[str]
    memories: list[int]


class CheckPlan(TypedDict):
    # The fingerprint of the commit, the commands, and the records that the user saw.
    version: str
    head: str
    commands: list[CheckCommand]
    record_versions: dict[int, str]


def plan_stale_checks(store: Store, *, skip_failed: bool = False) -> CheckPlan:
    """Group the stale checks by command, so each command runs once."""
    commands: dict[tuple[str, ...], CheckCommand] = {}
    versions: dict[int, str] = {}
    # The user can change the branch now, so each comparison uses the commit that the plan names.
    head = store.head()
    for check in stale_checks(store, head):
        memory = int(check["memory"])
        if skip_failed and store.latest_check_failure(memory) is not None:
            continue
        versions[memory] = store.inspect(memory)["record_version"]
        commands.setdefault(
            tuple(check["command"]), CheckCommand(command=check["command"], memories=[])
        )["memories"].append(memory)
    plan = list(commands.values())
    content = json.dumps([head, plan, sorted(versions.items())])
    return CheckPlan(
        version=hashlib.sha256(content.encode()).hexdigest(),
        head=head,
        commands=plan,
        record_versions=versions,
    )


def stale_checks(store: Store, head: str | None = None) -> list[dict[str, Any]]:
    """Return active saved checks whose covered files or domains changed since their last run."""
    checks = store.stored_checks()
    head = head or store.head()
    # Without a commit, no check can be old.
    if not checks or head == "unborn":
        return []
    # A failed query must not make each check look old, because an old check can run by itself.
    recent = subprocess.run(
        [
            "git",
            "-C",
            str(store.root),
            "rev-list",
            "-n",
            str(OLD_CHECK_COMMITS),
            head,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    old_checks = [check for check in checks if check["revision"] not in recent]
    if not old_checks:
        return []

    lines_by_memory = store.source_line_paths([check["memory"] for check in old_checks])
    names = module_names(store.nodes) if store.nodes else {}
    changed_cache: dict[str, set[str] | None] = {}
    domains_cache: dict[str, set[str]] = {}
    stale: list[dict[str, Any]] = []

    for check in old_checks:
        memory = int(check["memory"])
        lines = lines_by_memory.get(memory, set())
        domains = {s for s in check.get("scopes", []) if s in store.nodes}
        cmd_paths = set(check_command_paths(check["command"]))
        if not lines and not domains and not cmd_paths:
            stale.append(check)
            continue

        rev = check["revision"]
        if rev not in changed_cache:
            changed = committed_changed_files(store.root, rev, head)
            changed_cache[rev] = changed
            if changed is not None and store.nodes:
                touched: set[str] = set()
                for path in changed:
                    touched.update(path_domains(path, store.nodes, names))
                domains_cache[rev] = touched
            else:
                domains_cache[rev] = set()

        changed = changed_cache[rev]
        if changed is None:
            stale.append(check)
            continue
        if lines:
            if (lines & changed) or (cmd_paths & changed):
                stale.append(check)
        elif (cmd_paths & changed) or (domains & domains_cache[rev]):
            stale.append(check)

    return stale
