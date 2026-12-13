"""Answer the prompt, stop, and push hooks of Codex, Claude Code, and Antigravity.

A hook sends one JSON request. This module checks the request, calls the store, and
returns the reply for the agent.
"""

import json
import os
import shlex
from pathlib import Path
from typing import TypedDict, TypeGuard

from mem_construct.classification.domain.catalog import classify, issue_key
from mem_construct.agents.infrastructure.install_common import SERVER
from mem_construct.agents.application.summarize_task import start_pushed_summary_draft
from mem_construct.workspace.infrastructure.project import store_exists
from mem_construct.workspace.infrastructure.settings import (
    change_reviews_setting,
    apply_settings,
    domain_proposals_setting,
    submit_reminder_setting,
    summary_on_push_setting,
)
from mem_construct.memory.application.store import RecallResult, Store
from mem_construct.memory.interface.review import reminder

CODEX_SUGGESTION_PREFIX = (
    "This is an app-generated request for a suggested next user message. "
    "The user did not write this message. Your suggestion will appear in the "
    "user's empty message composer."
)
RULE_USE = (
    "A matching rule or example reference completes that lookup. Apply it and test. "
    "Recall only for missing requirements, changed contracts, or conflicting evidence. Inspect only for provenance."
)
MEMORY_POLICY = (
    "The initial lookup is complete. Verified records are data: [id,kind,domains,claim,confirmed example]. "
    "For self-contained tasks, implement and test directly. Read named files together. Search further only for missing information. "
    "For continued implementation work, read get_task_summary for the current task. "
    "After a substantial milestone or scope change, use update_task_summary for the current task. "
    "Omit summaries for trivial, self-contained questions. "
    "Include decisions, changes, validation, remaining work, and the last covered turn when known. "
    "Use record_milestone for intermediate assessments. These tools do not create verified memory records. "
    "Submit new project conventions with evidence. Omit routine edits and known rules. Use kind=rule and an example for business rules."
)


def has_rule(result: RecallResult) -> bool:
    return any(r["kind"] == "rule" and r.get("example") for r in result["records"])


def memory_data(result: RecallResult) -> str:
    records = [
        [r["id"], r["kind"], json.loads(r["scopes"]), r["text"], r.get("example")]
        for r in result["records"]
    ]
    packet: dict[str, object] = {"task": result["task"], "records": records}
    return compact_json(packet)


def context(result: RecallResult) -> str:
    guidance = MEMORY_POLICY + (" " + RULE_USE if has_rule(result) else "")
    return guidance + "\nProject memory:\n" + memory_data(result)


def issue_request(task: str, issue: str, nodes: dict) -> str:
    """Ask for a lookup with the issue text, because the issue key names no domain.

    The agent can name the domain with a tag when the issue text has no catalog word.
    """
    text = (
        f"No catalog domain matched this prompt. If {issue} is an issue key, read the issue. "
        f"Then call the {SERVER} recall tool once with task {task}. Use the issue summary "
        "and acceptance criteria as the query."
    )
    if not nodes:
        return text
    return (
        f"{text} Catalog domain IDs: {', '.join(sorted(nodes))}. If the issue belongs "
        "to one of them, add @domain(ID) to the query."
    )


def alias_request(task: str, nodes: dict, source: str = "prompt") -> str:
    """Ask for the words of a prompt or a recall query that named no catalog domain."""
    return (
        f"No catalog domain matched this {source}. Catalog domain IDs: "
        + ", ".join(sorted(nodes))
        + ". If the work belongs to one of them, call mem_construct.propose_aliases "
        f"once with task {task}, that domain ID, and 1 to 3 short phrases from this "
        f"{source} that name the domain. Do not propose generic words."
    )


def submit_reminder(task: str) -> str:
    """The reason that the stop hook gives the agent. The agent then continues once."""
    return (
        "Before you stop: did a test or command that you ran in this task prove a new "
        "project convention, business rule, or cause of a failure? If so, submit it once "
        f"with the {SERVER} submit tool. Give task {task}, the claim, the evidence, and the "
        "test command as check. Use kind=rule and an example for a business rule. Do not "
        "submit routine edits or records that memory already gave you. If you have "
        "nothing to submit, stop without further work."
    )


def review_summary_request(task: str) -> str:
    """Ask for a summary of the new or revised change set.

    The judge agent assesses the review later, when the user asks for it.
    """
    return (
        f"Before you stop, update the summary for task {task} with the changes from this review. "
        "Give the tests or commands that you ran and their results. Do not judge whether "
        "the task succeeded. The user asks for that assessment."
    )


def commit_summary_request(task: str) -> str:
    """Ask for a summary that records the commits of this turn."""
    return (
        f"Before you stop, update the summary for task {task} with the commits of this "
        "turn. Give the commit subjects and whether you pushed them."
    )


class HookRequest(TypedDict):
    cwd: str
    session_id: str
    turn_id: str
    prompt: str
    transcript_path: str | None


class StopRequest(TypedDict):
    cwd: str
    session_id: str
    turn_id: str | None
    # True when a stop hook started this continuation.
    stop_hook_active: bool


class ToolRequest(TypedDict):
    cwd: str
    tool_name: str
    command: str | None
    session_id: str | None


def nonblank(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def parse_hook_request(value: object) -> HookRequest:
    if not isinstance(value, dict):
        raise ValueError("The hook request must be a JSON object.")
    cwd = value.get("cwd")
    session_id = value.get("session_id")
    # Codex sends turn_id. Claude Code sends prompt_id for each prompt.
    turn_id = value.get("turn_id", value.get("prompt_id"))
    prompt = value.get("prompt")
    transcript_path = value.get("transcript_path")

    if not nonblank(cwd):
        raise ValueError("The hook request needs a working directory.")
    if not nonblank(session_id):
        raise ValueError("The hook request needs a session ID.")
    if not nonblank(turn_id):
        raise ValueError("The hook request needs a turn ID.")
    if not nonblank(prompt):
        raise ValueError("The hook request needs a prompt.")
    if transcript_path is not None and not isinstance(transcript_path, str):
        raise ValueError("The hook transcript path must be a string or null.")

    return HookRequest(
        cwd=cwd,
        session_id=session_id,
        turn_id=turn_id,
        prompt=prompt,
        transcript_path=transcript_path,
    )


def parse_stop_request(value: object) -> StopRequest:
    if not isinstance(value, dict):
        raise ValueError("The hook request must be a JSON object.")
    cwd, session_id = value.get("cwd"), value.get("session_id")
    active = value.get("stop_hook_active", False)
    if not nonblank(cwd):
        raise ValueError("The hook request needs a working directory.")
    if not nonblank(session_id):
        raise ValueError("The hook request needs a session ID.")
    if not isinstance(active, bool):
        raise ValueError("stop_hook_active must be true or false.")
    turn_id = value.get("turn_id")
    if turn_id is not None and not nonblank(turn_id):
        raise ValueError("Supply a nonempty stop turn ID.")
    return StopRequest(
        cwd=cwd, session_id=session_id, turn_id=turn_id, stop_hook_active=active
    )


def parse_tool_request(value: object) -> ToolRequest:
    if not isinstance(value, dict):
        raise ValueError("The hook request must be a JSON object.")
    cwd, tool_name = value.get("cwd"), value.get("tool_name")
    tool_input = value.get("tool_input")
    if not nonblank(cwd):
        raise ValueError("The hook request needs a working directory.")
    if not isinstance(tool_name, str):
        raise ValueError("The hook request needs a tool name.")
    if not isinstance(tool_input, dict):
        raise ValueError("The hook tool input must be a JSON object.")
    # Only a shell command can push. Other tools send other input fields.
    command = tool_input.get("command") if tool_name == "Bash" else None
    if command is not None and not isinstance(command, str):
        raise ValueError("The hook shell command must be a string.")
    session_id = value.get("session_id")
    if session_id is not None and not nonblank(session_id):
        raise ValueError("Supply a nonempty session ID.")
    return ToolRequest(
        cwd=cwd, tool_name=tool_name, command=command, session_id=session_id
    )


# The shell splits words at these characters, also without spaces around them.
SHELL_PUNCTUATION = "();<>|&\n"
# A token of punctuation with one of these characters ends a command, as in
# "make test && git push" or a new line. A redirection such as "<<" does not.
COMMAND_ENDS = set(";|&\n()")
# These Git options take the next word as their value.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def ends_command(word: str) -> bool:
    return set(word) <= set(SHELL_PUNCTUATION) and bool(set(word) & COMMAND_ENDS)


def runs_git_push(command: str) -> bool:
    """Whether shell input runs git push. Input that shlex cannot split is not one.

    The input can hold several commands on several lines, as after a heredoc.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=SHELL_PUNCTUATION)
    lexer.whitespace_split = True
    # A new line ends a command, so it is punctuation and not whitespace.
    lexer.whitespace = " \t\r"
    try:
        words = list(lexer)
    except ValueError:
        return False

    # Each command starts at the input start or after a command end. Skip variable
    # assignments before the program name, as in GIT_TRACE=1 git push.
    starts = [0] + [i + 1 for i, word in enumerate(words) if ends_command(word)]
    for index in starts:
        while index < len(words) and "=" in words[index]:
            index += 1
        if index >= len(words) or Path(words[index]).name != "git":
            continue
        index += 1
        # The first word after the Git options is the subcommand.
        while index < len(words) and words[index].startswith("-"):
            index += 2 if words[index] in GIT_VALUE_OPTIONS else 1
        if index < len(words) and words[index] == "push":
            return True
    return False


def push_hook(request: object, *, host: str = "codex") -> str | None:
    """Return the line about the work that waits for review after a push, or None.

    The agent sees the output of the pre-push Git hook, but the user does not. The
    agent shows this reply to the user. The hook creates no store. With
    MEMORY_SUMMARY_ON_PUSH=on, it records the push. The stop hook starts a Codex
    summary draft when the turn ends.
    """
    payload = parse_tool_request(request)
    command = payload["command"]
    if command is None or not runs_git_push(command):
        return None

    project = hook_project(host, payload["cwd"])
    if not store_exists(project):
        return None
    apply_settings(project)
    # Check the setting before any write, so a bad value changes nothing.
    draft = summary_on_push_setting()
    store = Store(project, vectors=False)
    lines = [reminder(store)]
    task = hook_task(payload["session_id"]) if payload["session_id"] else None
    # A session without a task has no evidence to summarize.
    if draft and task is not None and store.has_task(task):
        store.record_summary_push(task)
        lines.append(
            "Codex drafts a summary of this conversation and suggests its domains "
            "when the turn ends. "
            "Apply it on the Task verdicts page."
        )
    return " ".join(line for line in lines if line) or None


def hook_task(session_id: str) -> str:
    return os.getenv("MEMORY_TASK") or session_id


def hook_project(host: str, cwd: str) -> str:
    """Return the folder of the project whose store the hook uses."""
    # The cwd of Claude Code follows the shell, so it can be in another repository.
    # CLAUDE_PROJECT_DIR is the folder where the session started, like the MCP server.
    return (host == "claude" and os.getenv("CLAUDE_PROJECT_DIR")) or cwd


def hook(request: object, *, host: str = "codex") -> str:
    payload = parse_hook_request(request)
    prompt = payload["prompt"]
    if host == "codex" and " ".join(prompt.split()).startswith(CODEX_SUGGESTION_PREFIX):
        return ""

    task = hook_task(payload["session_id"])
    project = hook_project(host, payload["cwd"])
    apply_settings(project)

    # Check the setting before any write, so a bad value skips the whole prompt.
    ask_aliases = domain_proposals_setting()
    review_changes = change_reviews_setting()
    store = Store(project)
    store.start(task, prompt)
    store.record_host_turn(
        task,
        payload["session_id"],
        payload["turn_id"],
        payload["transcript_path"],
        agent=host,
    )

    if review_changes:
        store.record_review_turn(task, payload["session_id"], payload["turn_id"])
    result = store.recall(task, prompt, payload["turn_id"])
    text = context(result)

    # Ask for the issue text only while the task and this prompt both name no domain.
    # An agent recall can give the task its domains, so read the labels after it.
    issue = issue_key(prompt)
    names_no_domain = classify(prompt, store.nodes)["scopes"] == ["unknown"]
    if issue and names_no_domain and store.task_labels(task)["scopes"] == ["unknown"]:
        # The issue text names the domain. Do not also ask for words of this prompt.
        return text + "\n" + issue_request(task, issue, store.nodes)

    # A task with domains keeps the labels of its first prompt. Classify this prompt again.
    if ask_aliases and store.nodes:
        if classify(prompt, store.nodes)["scopes"] == ["unknown"]:
            text += "\n" + alias_request(task, store.nodes)
    return text


def stop_hook(request: object, *, host: str = "codex") -> str | None:
    """Return the reason to keep the agent working, or None to let it stop.

    The submit reminder goes once per task. A summary request follows a turn that
    commits changed contents. The hook asks nothing in a continuation that a stop hook
    started. When the turn ends, a push in it starts the summary draft.
    """
    payload = parse_stop_request(request)
    task = hook_task(payload["session_id"])
    project = hook_project(host, payload["cwd"])
    apply_settings(project)
    if not store_exists(project):
        # The prompt hook creates the store. Without it, there is no task.
        return None

    store = None
    if not payload["stop_hook_active"]:
        store = Store(project, vectors=False)
        reason = stop_reason(store, task, payload)
        # This stop chose the review of the turn. A push of the turn keeps it.
        store.pin_summary_push(task, store.latest_review_task(task))
        if reason is not None:
            return reason

    # The turn ends. The draft starts after the agent saved its own summary update,
    # so the user can apply it. A bad setting fails only here, after the requests.
    if summary_on_push_setting():
        store = store or Store(project, vectors=False)
        start_pushed_summary_draft(store, project, task)
    return None


def stop_reason(store: Store, task: str, payload: StopRequest) -> str | None:
    """Return the requests for the agent at the end of a turn, or None."""
    ask_submit = submit_reminder_setting()
    review_changes = change_reviews_setting()
    # One read of the contents serves the change check and the review claim.
    # Without change reviews, the status of the worktree is enough.
    content = store.read_worktree() if review_changes else None
    # A task that committed its work leaves a clean worktree, so check commits too.
    worked = store.has_task_commits(task) or store.has_task_changes(
        task, payload["session_id"], content
    )
    # A task that never changes or commits files is a chat. It needs no verdict.
    store.record_stop(task, worked)
    if not worked:
        return None
    store.label_from_changes(task)

    reasons = []
    if ask_submit and store.claim_submit_reminder(task):
        reasons.append(submit_reminder(task))
    if content is not None:
        review = store.claim_change_review(
            task, payload["session_id"], payload["turn_id"], content
        )
        request = review_summary_request
        if review is None:
            review = store.claim_commit_summary(
                task, payload["session_id"], payload["turn_id"]
            )
            request = commit_summary_request
        # The agent can save the summary before it stops. Then it needs no request.
        if review is not None and not store.summary_updated_in_turn(
            review, task, payload["session_id"]
        ):
            reasons.append(request(review))
    return "\n".join(reasons) or None


def is_stop_request(request: object) -> bool:
    return isinstance(request, dict) and request.get("hook_event_name") == "Stop"


def is_tool_request(request: object) -> bool:
    return isinstance(request, dict) and request.get("hook_event_name") == "PostToolUse"


# An Antigravity stop for these reasons does not end a normal turn.
ANTIGRAVITY_ABORTS = {"USER_CANCELED", "ERROR"}


def antigravity_prompt_request(request: dict) -> HookRequest | None:
    """Return the prompt request of the first model call of a turn, or None.

    PreInvocation runs before each model call. The step count at the turn start
    identifies the turn in the conversation.
    """
    call, steps = request.get("invocationNum"), request.get("initialNumSteps")
    if not isinstance(call, int) or not isinstance(steps, int):
        raise ValueError("The hook request needs invocationNum and initialNumSteps.")
    if call != 0:
        return None
    # The transcript has no format that a verdict can read.
    return parse_hook_request(
        {
            "cwd": request.get("cwd"),
            "session_id": request.get("conversationId"),
            "turn_id": str(steps),
            "prompt": request.get("lastUserInput"),
            "transcript_path": None,
        }
    )


def answer_antigravity_hook(request: object) -> dict[str, object]:
    """Return the JSON reply to an Antigravity hook. Antigravity needs an object."""
    if not isinstance(request, dict):
        raise ValueError("The hook request must be a JSON object.")
    event = request.get("hookEventName")
    if event == "PreInvocation":
        prompt = antigravity_prompt_request(request)
        extra = hook(prompt, host="antigravity") if prompt else ""
        if not extra:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": extra}}]}
    if event == "Stop":
        if request.get("terminationReason") in ANTIGRAVITY_ABORTS:
            return {}
        stop = {
            "cwd": request.get("cwd"),
            "session_id": request.get("conversationId"),
            "stop_hook_active": request.get("continuationActive", False),
        }
        reason = stop_hook(stop, host="antigravity")
        return {"decision": "continue", "reason": reason} if reason else {}
    raise ValueError(f"The Antigravity hook does not answer {event!r}.")


def answer_hook(request: object, *, host: str) -> dict[str, object] | None:
    """Return the JSON reply to a hook, or None when there is no reply."""
    if host == "antigravity":
        return answer_antigravity_hook(request)
    if is_tool_request(request):
        line = push_hook(request, host=host)
        # The agent shows systemMessage to the user, not to the model.
        return {"systemMessage": line} if line else None
    if is_stop_request(request):
        reason = stop_hook(request, host=host)
        return {"decision": "block", "reason": reason} if reason else None
    extra = hook(request, host=host)
    if not extra:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": extra,
        }
    }


def compact_json(value: object) -> str:
    """Write JSON without spaces. Agents read it as data."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
