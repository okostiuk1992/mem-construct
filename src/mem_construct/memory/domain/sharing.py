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


KEY_BLOCK = r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*-----|\Z)"
# A named value: a key block, a quoted text, an authorization scheme with its value, a flat
# object or list, or one word. JSON inside a JSON text has a backslash before each quote.
SECRET_VALUE = (
    rf"(?:b?[\"']?{KEY_BLOCK}|\\+\"[^\"\\\n]*\\+\""
    r"|(?:\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
    r"|\{[^{}\n]*\}|\[[^\[\]\n]*\])[^\s,;]*"
    r"|[\"']?(?:Bearer|Basic)\s+\S+|[^\s,;]+)"
)
SECRET_NAME = (
    r"(?:password|passwd|secret|token|(?:api|access|private|secret)[_-]?key)"
    r"\\*[\"']?\s*[:=]"
)
# A value that is the next secret name, as in nested YAML, stays for its own match.
SECRET_PATTERN = (
    rf"{SECRET_NAME}+>?\s*(?!null(?:[\s,;}}\]]|$)|[\w-]{{0,40}}{SECRET_NAME})"
    rf"{SECRET_VALUE}"
    r"|(?:gh[pousr]_|github_pat_|glpat-|xox[abeoprs]-|sk-|AKIA)[\w-]{12,}"
    r"|(?<![\w-])eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|Bearer\s+\S+|Authorization[\"']?\s*[:=]\s*[\"']?Basic\s+\S+"
    r"|\b[a-z]+://[^/\s@]+@"
)
# Secrets only. Local paths stay, because they locate a failure in check output.
SECRET = re.compile(KEY_BLOCK + "|" + SECRET_PATTERN, re.IGNORECASE)
# The end of a key whose start is missing, because the output was cut.
CUT_KEY = re.compile(r"\A[\s\S]*-----END [^-]*PRIVATE KEY-----")
PRIVATE = re.compile(
    r"(?P<path>(?:/(?:Users|home|private|var/folders|tmp)/|[a-z]:[\\/]Users[\\/]|~/)[^\s,;]+)|"
    + SECRET_PATTERN,
    re.IGNORECASE,
)


def redact_output(text: str) -> str:
    """Remove secrets from command output. The text can start inside a private key."""
    return CUT_KEY.sub("[redacted]", SECRET.sub("[redacted]", text))


class Finding(TypedDict):
    field: str
    start: int
    end: int
    label: str


KEY_HEADER = "-----BEGIN "


def privacy_findings(record: SharedRecord) -> list[Finding]:
    findings: list[Finding] = []
    for field in ("text", "evidence", "example"):
        value = record[field] or ""
        for match in PRIVATE.finditer(value):
            findings.append(
                Finding(
                    field=field,
                    start=match.start(),
                    end=match.end(),
                    label="Local path"
                    if match.lastgroup == "path"
                    else "Possible credential",
                )
            )
        if KEY_HEADER in value:
            start = value.index(KEY_HEADER)
            findings.append(
                Finding(field=field, start=start, end=len(value), label="Key header")
            )
    return findings


def blocks_export(record: SharedRecord) -> bool:
    return KEY_HEADER in json.dumps(record)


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
