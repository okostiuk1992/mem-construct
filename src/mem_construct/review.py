"""Review candidate records one by one, and run the checks that agents proposed.

A record enters retrieval only when the user accepts it with a proof, or when a check
that the user chose to run passes. A proposed command never runs without a key press.
"""

import json
import shlex
import subprocess
from collections.abc import Callable

from .catalog import catalog_coverage, shared_modules
from .store import Store

ACTIONS = {
    "c": "run the proposed check",
    "a": "accept with your proof",
    "e": "edit the example",
    "d": "change the domains",
    "r": "reject",
    "s": "skip",
    "q": "quit",
}


def run_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
) -> tuple[int, dict | None]:
    """Run a check in the worktree. If it passes, verify the record and keep the check.

    The command runs outside any store transaction. It inherits the terminal, so the
    user sees its output.
    """
    checked = subprocess.run(command, cwd=store.root)
    if checked.returncode:
        return checked.returncode, None
    return 0, accept_check(store, memory, command, example, expect)


def accept_check(
    store: Store,
    memory: int,
    command: list[str],
    example: str | None,
    expect: str | None = None,
) -> dict:
    """Verify a record after its check passed, and keep the check for recheck."""
    proof = f"Exit code 0 from {shlex.join(command)}"
    record = store.edit(memory, "verify", proof, example=example, expect=expect)
    store.save_check(memory, command)
    return record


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
    if record["proposed_example"]:
        lines.append(f"Proposed example: {visible(record['proposed_example'])}")
    if record["proposed_check"]:
        lines.append(f"Proposed check: {visible(shlex.join(record['proposed_check']))}")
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
    keys = [k for k in ACTIONS if k != "c" or record["proposed_check"]]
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
                    memory, "scope", scopes=domains, expect="candidate"
                )
                say(f"Domains: {', '.join(json.loads(changed['scopes']))}")
            elif choice == "r":
                store.edit(memory, "forget", expect="candidate")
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
                    command = current["proposed_check"]
                    say(f"Running: {visible(shlex.join(command))}")
                    code, _ = run_check(store, memory, command, example, "candidate")
                    if code:
                        say(f"The check failed with exit code {code}.")
                        continue
                else:
                    proof = ask("Proof, what you checked: ").strip()
                    if not proof:
                        continue
                    store.edit(
                        memory, "verify", proof, example=example, expect="candidate"
                    )
                counts["accepted"] += 1
                return True
        except ValueError as exc:
            say(f"Not done: {visible(str(exc))}")
            if "no longer candidate" in str(exc):
                return True


# A saved check counts as old when this many commits came after the run that saved it.
OLD_CHECK_COMMITS = 20


def reminder(store: Store) -> str:
    """Return one line about the work that waits for the user, or an empty string."""
    parts = []
    candidates = store.one(
        "SELECT count(*) AS n FROM memories WHERE status='candidate'"
    )["n"]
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
            parts.append(f"modules without a domain: {', '.join(uncovered[:3])}")
        if coverage["stale_module_aliases"] or coverage["stale_shared_modules"]:
            parts.append("catalog names removed modules (mem-construct catalog-check)")
    checks = store.stored_checks()
    old = 0
    if checks:
        # One Git call for all checks. A revision outside the recent commits, or one
        # that this clone does not have, makes the check old.
        recent = subprocess.run(
            [
                "git",
                "-C",
                str(store.root),
                "rev-list",
                "-n",
                str(OLD_CHECK_COMMITS),
                "HEAD",
            ],
            capture_output=True,
            text=True,
        ).stdout.split()
        old = sum(1 for check in checks if check["revision"] not in recent)
    if old:
        parts.append(
            f"{old} saved checks ran {OLD_CHECK_COMMITS}+ commits ago (mem-construct recheck)"
        )
    return "mem-construct: " + "; ".join(parts) if parts else ""
