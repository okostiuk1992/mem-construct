"""Ask Codex to judge a task, and keep its verdict as a proposal for the user."""

from mem_construct.agents.infrastructure.judge import (
    JUDGE_INSTRUCTIONS,
    JudgeVerdict,
    clip,
    run_judge,
    transcript_excerpt,
)
from mem_construct.memory.application.store import Store

COMMITS_MAX_CHARS = 8000


def judge_prompt(evidence: dict, commits: str) -> str:
    """Write the instructions and the evidence of one task for the judge."""
    labels = evidence["labels"]
    sections = [
        JUDGE_INSTRUCTIONS,
        f"Task {evidence['task']}. Kind: {labels['kind']}. Domains: {', '.join(labels['scopes'])}.",
        "First query:\n"
        + (evidence["queries"][0] if evidence["queries"] else "(none)"),
        "Commits since the task started:\n"
        + (clip(commits, COMMITS_MAX_CHARS) or "(none known)"),
        "Transcript:\n" + (transcript_excerpt(evidence["transcripts"]) or "(none)"),
    ]
    return "\n\n".join(sections)


def build_judge_prompt(store: Store, task: str) -> str:
    """Collect the evidence of a task while the store is open, and write the prompt."""
    evidence = store.judge_evidence(task)
    start = evidence["start_head"]
    commits = store.commits_since(start) if start and start != "unborn" else ""
    return judge_prompt(evidence, commits)


def save_judge_verdict(
    store: Store, task: str, verdict: JudgeVerdict
) -> dict[str, object]:
    """Keep the verdict of the judge as a pending proposal. It trains nothing yet."""
    store.propose_outcome(
        task, verdict["success"], verdict["evidence"], verdict["check"]
    )
    return {"task": task, **verdict, "status": "pending"}


def request_verdict_proposal(store: Store, task: str, codex: str) -> dict[str, object]:
    """Run the judge for a task and save its answer as a pending proposed verdict.

    The judge runs outside any store transaction. A caller that holds a store lock
    across the run uses the three steps directly, as the UI does.
    """
    prompt = build_judge_prompt(store, task)
    return save_judge_verdict(store, task, run_judge(codex, prompt))
