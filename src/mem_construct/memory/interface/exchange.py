"""Read and write one shared memory per JSON line."""

import json
from collections.abc import Iterable

from mem_construct.memory.domain.records import SharedRecord, record_digest


EXCHANGE_VERSION = 1
SHARED_FIELDS = {"version", "id", "text", "evidence", "kind", "scopes", "example"}


def format_record(record: SharedRecord) -> str:
    fields = {"version": EXCHANGE_VERSION, "id": record_digest(record), **record}
    return json.dumps(fields)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("A field occurs more than once.")
    return fields


def _parse_record(line: bytes) -> SharedRecord:
    fields = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(fields, dict) or set(fields) != SHARED_FIELDS:
        raise ValueError("Supply exactly the fields of an exported memory.")
    if type(fields["version"]) is not int or fields["version"] != EXCHANGE_VERSION:
        raise ValueError("Unsupported memory exchange version.")
    if not all(isinstance(fields[key], str) for key in ("text", "evidence", "kind")):
        raise ValueError("Supply strings for the claim, evidence, and kind.")
    scopes = fields["scopes"]
    if not isinstance(scopes, list) or not all(
        isinstance(scope, str) for scope in scopes
    ):
        raise ValueError("Supply a list of scope IDs.")
    example = fields["example"]
    if example is not None and not isinstance(example, str):
        raise ValueError("Supply a string or null for the example.")
    record = SharedRecord(
        text=fields["text"],
        evidence=fields["evidence"],
        kind=fields["kind"],
        scopes=scopes,
        example=example,
    )
    if fields["id"] != record_digest(record):
        raise ValueError("The memory ID does not match the content.")
    return record


def parse_records(lines: Iterable[bytes]) -> list[SharedRecord]:
    records = []
    for number, line in enumerate(lines, 1):
        try:
            records.append(_parse_record(line))
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"Line {number}: {exc}") from exc
    if not records:
        raise ValueError("Supply at least one memory.")
    return records
