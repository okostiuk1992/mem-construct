"""Read and write one shared memory per JSON line."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from mem_construct.memory.domain.sharing import Change, change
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


def _parse_record(fields: object) -> SharedRecord:
    if not isinstance(fields, dict) or set(fields) != SHARED_FIELDS:
        raise ValueError("Supply exactly the fields of an exported memory.")
    if type(fields["version"]) is not int or fields["version"] != EXCHANGE_VERSION:
        raise ValueError("Unsupported memory exchange version.")
    record = read_content(
        {key: value for key, value in fields.items() if key not in ("id", "version")}
    )
    if fields["id"] != record_digest(record):
        raise ValueError("The memory ID does not match the content.")
    return record


def read_content(fields: dict) -> SharedRecord:
    if set(fields) != SHARED_FIELDS - {"id", "version"}:
        raise ValueError("Supply the shared memory fields.")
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
    return SharedRecord(
        text=fields["text"],
        evidence=fields["evidence"],
        kind=fields["kind"],
        scopes=scopes,
        example=example,
    )


@dataclass(frozen=True)
class Exchange:
    changes: list[Change]
    legacy: bool


def parse_exchange(lines: Iterable[bytes]) -> Exchange:
    version_one = True
    result: list[Change] = []
    seen: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        try:
            fields = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(fields, dict) or fields.get("version") != 2:
                legacy = _parse_record(fields)
                item = change(legacy, record_digest(legacy), None)
            else:
                version_one = False
                if type(fields["version"]) is not int or set(fields) != {
                    "version",
                    "parent",
                    "lineage",
                    "revision",
                    "record",
                }:
                    raise ValueError("Supply exactly the version 2 fields.")
                lineage, parent, raw = (
                    fields["lineage"],
                    fields["parent"],
                    fields["record"],
                )
                for key in [lineage] + ([parent] if parent is not None else []):
                    if not isinstance(key, str) or not re.fullmatch(
                        "[0-9a-f]{64}", key
                    ):
                        raise ValueError("Supply a valid lineage and parent.")
                if raw is not None and not isinstance(raw, dict):
                    raise ValueError("Supply only the shared memory fields.")
                if raw is None and parent is None:
                    raise ValueError("A retraction needs a parent revision.")
                item = change(
                    read_content(raw) if raw is not None else None, lineage, parent
                )
                if item["revision"] != fields["revision"]:
                    raise ValueError("The revision does not match the content.")
            if seen.setdefault(item["lineage"], item["revision"]) != item["revision"]:
                raise ValueError("Supply one revision per lineage.")
            result.append(item)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"Line {number}: {exc}") from exc
    if not result:
        raise ValueError("Supply at least one memory.")
    return Exchange(result, version_one)


def parse_records(lines: Iterable[bytes]) -> list[SharedRecord]:
    """Keep the original reader restricted to version 1."""
    exchange = parse_exchange(lines)
    if not exchange.legacy:
        raise ValueError("Unsupported memory exchange version.")
    return [item["record"] for item in exchange.changes if item["record"] is not None]
