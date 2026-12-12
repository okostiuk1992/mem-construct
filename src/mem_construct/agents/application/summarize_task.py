"""Collect bounded evidence for a task summary proposal without changing the store."""

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from mem_construct.agents.application.judge_verdict import judge_prompt
from mem_construct.agents.application.suggest_task_domains import task_domain_prompt
from mem_construct.agents.infrastructure.domain_suggestions import (
    DomainSuggestion,
    suggest_domains,
)
from mem_construct.agents.infrastructure.install import worktrees
from mem_construct.agents.infrastructure.summary import (
    SUMMARY_INSTRUCTIONS,
    run_summary_generation,
    start_summary_draft,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_summaries import SUMMARY_DRAFT_ATTEMPTS
from mem_construct.workspace.infrastructure.settings import JudgeAgent

SUMMARY_CONTEXT_MAX_CHARS = 8000
SUMMARY_WORKTREES_MAX_CHARS = 2000


@dataclass(frozen=True)
class PreparedSummary:
    prompt: str
    base_revision: int
    covered_turn: str | None
    # None when the catalog has no domains. The judge then suggests none.
    domain_prompt: str | None
    domain_catalog: dict[str, dict[str, Any]]


def repository_worktrees(store: Store) -> str:
    """List complete paths of the current worktrees within the character budget."""
    try:
        roots = worktrees(store.root)
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"The worktree list is unavailable: {exc}"
    listed = ""
    shown = 0
    for root in roots:
        line = f"{root}\n"
        if len(listed) + len(line) > SUMMARY_WORKTREES_MAX_CHARS:
            break
        listed += line
        shown += 1
    if shown < len(roots):
        listed += f"({len(roots) - shown} more are not listed.)\n"
    return listed


def prepare_summary(
    store: Store, task: str, additional_context: str = ""
) -> PreparedSummary:
    """Capture the summary revision and the domain prompt before generation runs.

    Generation runs outside the store lock.
    """
    if not isinstance(additional_context, str):
        raise ValueError("Supply text for the additional summary context.")
    if len(additional_context) > SUMMARY_CONTEXT_MAX_CHARS:
        raise ValueError(
            f"Limit additional summary context to {SUMMARY_CONTEXT_MAX_CHARS} characters."
        )
    evidence = store.summary_evidence(task)
    nodes = store.nodes
    summary = evidence["summary"]
    start = evidence["start_head"]
    commits = ""
    if start and start != "unborn":
        try:
            commits = store.commits_since(
                start, worktree_root=evidence["worktree_root"]
            )
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            commits = f"Commit evidence is unavailable for this task worktree: {exc}"
    instructions = (
        SUMMARY_INSTRUCTIONS
        + "\n\nTask worktree: "
        + evidence["worktree_root"]
        + "\nCurrent worktrees of the task repository:\n"
        + repository_worktrees(store)
        + "\n\nAdditional user context (user-reported evidence):\n"
        + json.dumps(additional_context, ensure_ascii=False)
    )
    return PreparedSummary(
        prompt=judge_prompt(evidence, commits, instructions=instructions),
        base_revision=summary["revision"] if summary else 0,
        covered_turn=evidence.get("covered_turn"),
        domain_prompt=task_domain_prompt(evidence, nodes) if nodes else None,
        domain_catalog={key: node.copy() for key, node in nodes.items()},
    )


def suggest_summary_domains(
    judge: JudgeAgent, prepared: PreparedSummary
) -> list[DomainSuggestion]:
    """Ask the judge for the catalog domains of a prepared task summary."""
    if prepared.domain_prompt is None:
        return []
    return suggest_domains(judge, prepared.domain_prompt, prepared.domain_catalog)


def start_pushed_summary_draft(store: Store, project: str, task: str) -> float | None:
    """Start a new run for the review of the turn that pushed."""
    review = store.pushed_review(task)
    if review is None:
        return None
    run = store.claim_summary_draft(review, push_from=task)
    if run is None:
        return None
    try:
        start_summary_draft(project, review, run)
    except OSError as exc:
        store.fail_summary_draft(review, run, str(exc))
        raise
    return run


def draft_summary(store: Store, task: str, judge: JudgeAgent, run: float) -> None:
    """Generate the summary draft and domain suggestions of a claimed run.

    The user applies the summary and confirms the domains later. The judge runs
    outside the store lock. A failure is saved with the draft and raised again.
    """
    try:
        for attempt in range(SUMMARY_DRAFT_ATTEMPTS):
            if not store.summary_draft_running(task, run):
                return
            prepared = prepare_summary(store, task)
            proposal = run_summary_generation(judge, prepared.prompt)
            if not store.summary_draft_running(task, run):
                return
            domains = suggest_summary_domains(judge, prepared)
            if attempt + 1 == SUMMARY_DRAFT_ATTEMPTS or not store.summary_draft_stale(
                task, prepared.base_revision, prepared.covered_turn
            ):
                break
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        store.fail_summary_draft(task, run, str(exc))
        raise
    store.save_summary_draft(
        task, run, proposal, prepared.base_revision, prepared.covered_turn, domains
    )
