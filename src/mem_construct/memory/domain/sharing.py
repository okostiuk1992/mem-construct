"""Identify shared revisions and check the content of an export."""

import hashlib
import json
import re
from typing import TypedDict

from mem_construct.memory.domain.records import SharedRecord, record_digest


class Change(TypedDict):
    lineage: str
    parent: str | None
    revision: str
    record: SharedRecord | None


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def change(record: SharedRecord | None, lineage: str, parent: str | None) -> Change:
    digest = record_digest(record) if record else None
    return Change(
        lineage=lineage,
        parent=parent,
        revision=fingerprint([lineage, parent, digest]),
        record=record,
    )


def encode_changes(changes: list[Change]) -> str:
    return "".join(
        json.dumps({"version": 2, **item}, sort_keys=True) + "\n" for item in changes
    )


PRIVATE = re.compile(
    r"(?i)(?:/(?:Users|home|private|var/folders|tmp)/|[a-z]:[\\/]Users[\\/]|~/)[^\s,;]+"
    r"|(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*[^\s,;]+"
    r"|(?:gh[pousr]_|github_pat_|sk-|AKIA)[\w-]{12,}|Bearer\s+\S+"
    r"|\b[a-z]+://[^/\s@]+@"
)


def redact(record: SharedRecord) -> SharedRecord:
    def clean(value: str) -> str:
        return PRIVATE.sub("[redacted]", value)

    return SharedRecord(
        text=clean(record["text"]),
        kind=record["kind"],
        evidence=clean(record["evidence"]),
        scopes=record["scopes"],
        example=clean(record["example"]) if record["example"] else None,
    )


def overlaps(a: SharedRecord, b: SharedRecord) -> bool:
    if a["kind"] != b["kind"] or not set(a["scopes"]).intersection(b["scopes"]):
        return False
    left, right = (
        set(re.findall(r"\w+", record["text"].casefold())) for record in (a, b)
    )
    return left == right or (
        len(left & right) >= 3 and len(left & right) * 2 >= len(left | right)
    )
