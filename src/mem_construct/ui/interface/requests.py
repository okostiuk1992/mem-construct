"""Parse and validate the HTTP request bodies of the web UI."""

import json
import shlex
from http import HTTPStatus

from mem_construct.classification.domain.changes import (
    DomainChange,
    DomainEdit,
    DomainMerge,
    DomainRemoval,
)
from mem_construct.memory.application.store import (
    Store,
)


SCOPES_MAX = 32
# A draft can take over the replacements of several earlier drafts.
RETIRE_MAX = 50
COMMAND_MAX_CHARS = 300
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


def retire_value(body: dict) -> dict[int, str]:
    """Return the replaced memories that the user confirmed, with the versions shown."""
    value = body.get("retire", [])
    if (
        not isinstance(value, list)
        or len(value) > RETIRE_MAX
        or not all(
            isinstance(item, dict)
            and type(item.get("id")) is int
            and isinstance(item.get("record_version"), str)
            for item in value
        )
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST,
            f"retire must be at most {RETIRE_MAX} records with an id and a record_version.",
        )
    return {item["id"]: item["record_version"] for item in value}


def approval_commands_value(body: dict) -> list[list[str]]:
    """Parse the allowed test commands. The store validates each one."""
    value = body.get("commands")
    if not isinstance(value, list) or not all(
        isinstance(line, str) and line.strip() and len(line) <= COMMAND_MAX_CHARS
        for line in value
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST,
            f"commands must be a list of text with at most {COMMAND_MAX_CHARS} characters.",
        )
    try:
        return [shlex.split(line) for line in value]
    except ValueError as exc:
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, "Close each quotation mark in the commands."
        ) from exc


def choice_change(body: dict) -> tuple[str, str | None, list[str] | None]:
    """Parse the setting, its value, and the projects. Without projects, it is the default."""
    key, value, projects = body.get("key"), body.get("value"), body.get("projects")
    if (
        not isinstance(key, str)
        or not (value is None or isinstance(value, str))
        or not (
            projects is None
            or isinstance(projects, list)
            and all(isinstance(digest, str) for digest in projects)
        )
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, "Give a key, a value or null, and a project list."
        )
    return key, value, projects


def domain_change_value(body: dict) -> DomainChange:
    """Parse the change of one domain. The store validates it against the catalog."""

    def text(key: str) -> str:
        value = body.get(key)
        if not isinstance(value, str):
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, f"{key} must be text.")
        return value.strip()

    domain, action = text("id"), body.get("action")
    if action == "merge":
        return DomainMerge(domain, text("into"))
    if action == "remove":
        return DomainRemoval(domain)
    if action != "edit":
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, "action must be one of edit, merge, remove."
        )

    def texts(key: str) -> tuple[str, ...]:
        value = body.get(key)
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, f"{key} must be a list of text.")
        return tuple(value)

    aliases = tuple(dict.fromkeys(alias.strip() for alias in texts("aliases")))
    # A catalog that the user wrote can hold a blank alias, so shown can hold it too.
    if "" in aliases:
        raise HTTPProblem(HTTPStatus.BAD_REQUEST, "An alias must not be blank.")
    return DomainEdit(
        domain, text("name"), text("description"), aliases, texts("shown")
    )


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
