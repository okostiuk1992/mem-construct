"""Read the token costs of completed turns from a Claude Code transcript."""

import json
from collections.abc import Iterable, Mapping
from typing import Any

# The stop reasons of the last answer of a turn that the agent completed.
COMPLETED_TURN = {"end_turn", "stop_sequence"}


def claude_uncached_tokens(usage: Mapping[str, Any]) -> int:
    """Return the input tokens that the prompt cache did not supply.

    Cache writes count as uncached, the same as in Codex, which reports only cache reads.
    """
    counts = (usage.get("input_tokens"), usage.get("cache_creation_input_tokens", 0))
    if not all(type(count) is int and count >= 0 for count in counts):
        raise ValueError("Claude Code reported inconsistent input token counts.")
    return sum(counts)


def claude_turn_cost(
    transcript: Iterable[str], session: str, wanted: set[str]
) -> int | None:
    """Return the uncached input of the wanted turns, or None when one is incomplete.

    A user prompt starts a turn, and its prompt ID is the turn. Claude Code writes one
    line for each content block, so the lines of one answer share its message ID.
    """
    turn = None
    owners: dict[str, str] = {}
    answers: dict[str, dict[str, tuple[int, object]]] = {}
    for number, line in enumerate(transcript):
        row = json.loads(line)
        if row.get("sessionId", session) != session or row.get("isSidechain"):
            continue
        if row.get("type") == "user" and row.get("promptId"):
            turn = row["promptId"]
            continue
        if row.get("type") != "assistant":
            continue

        # Claude Code writes a failed API request as a synthetic answer with zero usage
        # and stop_sequence. It ends the turn unless a later real answer follows.
        message = row.get("message") or {}
        error = bool(row.get("isApiErrorMessage"))
        if error:
            key = f"error:{number}"
        elif isinstance(message.get("id"), str) and isinstance(
            message.get("usage"), dict
        ):
            key = message["id"]
        elif turn in wanted:
            raise ValueError("A Claude Code answer has no message ID or usage.")
        else:
            continue
        # A replayed answer keeps the turn that first wrote it.
        if turn is None or owners.setdefault(key, turn) != turn or turn not in wanted:
            continue

        answer: tuple[int, object] = (0, None)
        if not error:
            usage = claude_uncached_tokens(message["usage"])
            answer = (usage, message.get("stop_reason"))
        turn_answers = answers.setdefault(turn, {})
        turn_answers.pop(key, None)
        turn_answers[key] = answer

    total = 0
    for wanted_turn in wanted:
        turn_answers_list = list(answers.get(wanted_turn, {}).values())
        if not turn_answers_list or turn_answers_list[-1][1] not in COMPLETED_TURN:
            return None
        total += sum(cost for cost, _ in turn_answers_list)
    return total
