"""Parse and validate the HTTP request bodies of the web UI."""

import json
from http import HTTPStatus

from mem_construct.memory.application.store import (
    Store,
)


SCOPES_MAX = 32
# One bulk deletion holds at most this many tasks.
TASKS_MAX = 500


class HTTPProblem(Exception):
    def __init__(
        self,
        status: HTTPStatus,
        message: str,
        *,
        code: str | None = None,
        recover: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.recover = recover


def text_value(body: dict, key: str, limit: int) -> str | None:
    """Return a text field. An empty or blank value is None."""
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"{key} must be text of at most {limit} characters."
        )
    return value if value.strip() else None


def int_value(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    # A JSON true is a Python int. It is not a record ID.
    if type(value) is not int or value < 1:
        raise HTTPProblem(HTTPStatus.BAD_REQUEST, f"{key} must be a record ID.")
    return value


def choice_value(body: dict, key: str, choices: tuple[str, ...]) -> str | None:
    value = body.get(key)
    if value is not None and value not in choices:
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"{key} must be one of {', '.join(choices)}."
        )
    return value


def scopes_value(body: dict) -> list[str]:
    value = body.get("scopes")
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= SCOPES_MAX
        or not all(isinstance(s, str) and s and len(s) <= 100 for s in value)
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"scopes must be 1 to {SCOPES_MAX} domain IDs."
        )
    return value


def tasks_value(body: dict) -> list[str]:
    value = body.get("tasks")
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= TASKS_MAX
        or not all(isinstance(t, str) and t and len(t) <= 200 for t in value)
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"tasks must be 1 to {TASKS_MAX} task IDs."
        )
    return value


def command_value(body: dict) -> list[str]:
    value = body.get("command")
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST,
            "command must be the argument list that you confirmed.",
        )
    return value


def find_record(store: Store, memory: int) -> dict:
    for record in store.records():
        if record["id"] == memory:
            return record
    raise HTTPProblem(HTTPStatus.NOT_FOUND, f"Record {memory} does not exist.")


def matches(
    record: dict,
    status: str | None,
    kind: str | None,
    domain: str | None,
    text: str | None,
) -> bool:
    """Apply the filters of the record table."""
    if status and record["status"] != status:
        return False
    if kind and record["kind"] != kind:
        return False
    if domain and domain not in json.loads(record["scopes"]):
        return False
    if text:
        fields = ("text", "evidence", "example", "proposed_example", "proof")
        haystack = "\n".join(record[f] or "" for f in fields).casefold()
        return text.casefold() in haystack
    return True
