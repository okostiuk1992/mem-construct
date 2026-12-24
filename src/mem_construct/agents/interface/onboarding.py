"""Guide a terminal user through project setup and verification of one fact."""

import os
import shutil
from pathlib import Path

from mem_construct.agents.infrastructure.install import check_installation
from mem_construct.agents.infrastructure.install_common import AGENTS
from mem_construct.agents.interface.codex import binary
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import EVIDENCE_MAX_CHARS, TEXT_MAX_CHARS
from mem_construct.memory.interface.review import visible

AGENT_NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity"}


def detect_agent(agent: str) -> bool:
    """Check executable locations without running a coding agent."""
    local = Path.home() / ".local/bin" / agent
    if local.is_file() and os.access(local, os.X_OK):
        return True
    if agent == "codex":
        try:
            binary()
            return True
        except FileNotFoundError:
            pass
    elif shutil.which(agent):
        return True
    if agent == "antigravity" and shutil.which("agy"):
        return True
    return any(
        (folder / f"{AGENT_NAMES[agent]}.app").is_dir()
        for folder in (Path("/Applications"), Path.home() / "Applications")
    )


def explain_push_drafts() -> None:
    print("After validation, the stop hook can ask the agent for a memory decision.")
    print(
        "By default, an agent push starts a summary draft without asking for confirmation."
    )
    print("The judge provider receives task evidence and transcript excerpts.")
    print(
        "For memory proposals, the provider also receives change counts, Python declaration names and recent claims."
    )
    print("The draft becomes the task summary. You can undo it on the Tasks page.")
    print("Set MEMORY_SUMMARY_ON_PUSH=off to disable automatic drafts.")


def explain_automatic_approval() -> None:
    print(
        "After an agent stops, a passing standard test command can approve a new fact or pitfall."
    )
    print(
        "The command runs without a question. Turn it off in Settings of memc ui, "
        "or set MEMORY_AUTO_APPROVE=off."
    )


def choose_agent(root: Path) -> str | None:
    print(f"MemConstruct  ·  {visible(str(root))}")
    print("\n1. Choose how to use project memory.")
    print("   0  Local only (keep the current agent settings)")
    for number, agent in enumerate(AGENTS, 1):
        check = check_installation(root, agent)
        status = "detected" if detect_agent(agent) else "not detected"
        if check.installed:
            status += ", already connected"
        elif check.hook_update:
            status += ", select to update hooks"
        elif check.error:
            status += ", check configuration with memc doctor"
        print(f"   {number}  {AGENT_NAMES[agent]:<14} {status}")

    print("\nConnecting an agent updates its hooks and MCP files in this worktree.")
    print("It also updates local Git exclusions for all linked worktrees.")
    explain_automatic_approval()
    explain_push_drafts()
    while True:
        choice = (
            input("Choose an agent by number or name [0], or q to quit > ")
            .strip()
            .lower()
        )
        if choice in ("", "0"):
            return None
        if choice == "q":
            raise SystemExit(0)
        for number, agent in enumerate(AGENTS, 1):
            if choice in (str(number), agent, AGENT_NAMES[agent].lower()):
                return agent
        print("Choose a listed option.")


def read_field(prompt: str, limit: int) -> str:
    while True:
        value = input(prompt).strip()
        if len(value) <= limit:
            return value
        print(f"Use at most {limit} characters. Press Enter to skip this step.")


def first_memory(store: Store) -> None:
    if store.has_active_records():
        print("This project already has verified memories.")
        return
    if store.candidate_count():
        print("Run memc review to check pending memories.")
    print("\n2. Save a project fact.")
    print(
        "Choose something you can check, such as where this project defines its test command."
    )
    print("Leave out secrets. Press Enter to skip this step.")
    text = read_field("What should your agent remember? > ", TEXT_MAX_CHARS)
    if not text:
        return
    evidence = read_field(
        "Where can someone check this fact? Give a file or test. > ", EVIDENCE_MAX_CHARS
    )
    if not evidence:
        print("No evidence provided. No memory was saved.")
        return

    memory = store.submit_setup_fact(text, evidence)
    current = store.inspect(memory)
    if (
        current["status"] != "candidate"
        or current["evidence"] != evidence
        or current["kind"] != "fact"
    ):
        raise ValueError("The memory changed. Review it with memc ui.")
    verify_fact(store, current)


def verify_fact(store: Store, current: dict) -> None:
    memory = current["id"]
    print("\n3. Verify the candidate.")
    print(f"   Fact       {visible(current['text'])}")
    print(f"   Evidence   {visible(current['evidence'])}")
    print("\nYour agent cannot recall this candidate until you verify it.")
    print("Check the evidence now. Press Enter to leave the candidate for memc review.")
    confirm = input("Does the evidence confirm this fact? [y/N] > ")
    proof = ""
    if confirm.strip().lower() in ("y", "yes"):
        proof = input("What did you check? > ").strip()
    if not proof:
        print(f"Memory {memory} is pending. Run memc review when you are ready.")
        return
    store.edit(
        memory,
        "verify",
        proof,
        expect="candidate",
        expected_version=current["record_version"],
    )
    print(f"Memory {memory} is verified. Your agent can recall it in a new task.")
