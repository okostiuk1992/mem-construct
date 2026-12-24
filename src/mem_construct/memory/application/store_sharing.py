"""Plan team transfers. Check the reviewed snapshot again before each write."""

import json
from collections.abc import Iterator
from typing import Any, TypedDict

from mem_construct.memory.application.store_approvals import ApprovalStore
from mem_construct.memory.domain.records import (
    SharedRecord,
    check_shared_record,
    record_digest,
)
from mem_construct.memory.domain.sharing import (
    Change,
    Finding,
    blocks_export,
    change,
    fingerprint,
    overlaps,
    privacy_findings,
    redact,
)


class ExportItem(TypedDict):
    memory: int
    status: str
    private: bool
    local_digest: str
    change: Change


class ExportView(ExportItem):
    local: SharedRecord
    previous: SharedRecord | None
    clean: SharedRecord | None
    findings: list[Finding]
    blocked: bool
    history: list[dict[str, Any]]


class LastExport(TypedDict):
    created: str
    destination: str
    total: int


class Incoming(TypedDict):
    status: str
    reason: str
    change: Change
    local: SharedRecord | None
    memory: int | None
    version: str | None
    active: bool


class Preview(TypedDict):
    token: str
    items: list[Incoming]


class Decision(TypedDict):
    action: str
    record: SharedRecord | None


class Applied(TypedDict):
    imported: list[int]
    forgotten: list[int]
    skipped: int


def content(row: dict[str, Any]) -> SharedRecord:
    return SharedRecord(
        text=row["text"],
        evidence=row["evidence"],
        kind=row["kind"],
        scopes=json.loads(row["scopes"]),
        example=row["example"] or row["proposed_example"]
        if row["status"] != "active"
        else row["example"],
    )


class SharingStore(ApprovalStore):
    def team_activity(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT created,action,memory,revision FROM team_events ORDER BY seq DESC LIMIT 20"
            )
        ]

    def last_team_export(self) -> LastExport | None:
        row = self.db.execute(
            "SELECT created,destination,total FROM team_last_export"
        ).fetchone()
        if not row:
            return None
        return LastExport(
            created=row["created"], destination=row["destination"], total=row["total"]
        )

    def export_views(self) -> list[ExportView]:
        """Keep local evidence and privacy findings outside the exchange format."""
        with self.db:
            self.db.execute("BEGIN")
            result: list[ExportView] = []
            for entry, local in self._exports(False):
                item = entry["change"]
                lineage = item["lineage"]
                history = [
                    dict(row)
                    for row in self.db.execute(
                        "SELECT created,action,revision FROM team_events WHERE lineage=? ORDER BY seq DESC",
                        (lineage,),
                    )
                ]
                record = item["record"]
                clean = redact(local) if entry["private"] else None
                result.append(
                    ExportView(
                        **entry,
                        local=local,
                        previous=self._previous_export(item)
                        if entry["status"] in ("revised", "retracted")
                        else None,
                        clean=clean,
                        findings=privacy_findings(local) if record else [],
                        blocked=bool(
                            record
                            and (
                                blocks_export(local)
                                or (clean and clean != redact(clean))
                            )
                        ),
                        history=history,
                    )
                )
            return result

    def _previous_export(self, item: Change) -> SharedRecord | None:
        key = (item["lineage"], item["parent"])
        copy = self.db.execute(
            "SELECT content FROM team_export_copies WHERE lineage=? AND revision=?", key
        ).fetchone()
        if copy:
            previous: SharedRecord = json.loads(copy["content"])
            return previous
        # Older stores can still have the exact superseded or verified record.
        old = self.db.execute(
            """SELECT memory,digest FROM team_events WHERE lineage=? AND revision=?
            AND memory IS NOT NULL ORDER BY seq DESC LIMIT 1""",
            key,
        ).fetchone()
        if old:
            prior = content(self.inspect(old["memory"]))
            for version in (prior, redact(prior)):
                if record_digest(version) == old["digest"]:
                    return version
        return None

    def _exports(self, redacted: bool) -> Iterator[tuple[ExportItem, SharedRecord]]:
        rows = self.db.execute("""SELECT m.id,m.status,h.* FROM memories m LEFT JOIN team_heads h ON h.memory=m.id
            WHERE m.status='active' OR (m.status IN ('forgotten','superseded') AND h.digest IS NOT NULL) ORDER BY m.id""")
        for row in rows:
            memory = row["id"]
            original = content(self.inspect(memory))
            digest = record_digest(original)
            lineage = row["lineage"]
            record: SharedRecord | None = original
            # A superseded memory keeps its head when its replacement continues another lineage.
            if row["status"] != "active":
                status = "retracted"
                record = None
            elif not row["lineage"]:
                status = "new"
            elif row["local_digest"] == digest and row["digest"]:
                status = "unchanged"
            else:
                status = "revised"
            private = record is not None and redact(record) != record
            if record and redacted:
                record = redact(record)
            if (
                status == "unchanged"
                and record
                and record_digest(record) != row["digest"]
            ):
                record = redact(record)
                # A later version can redact more than the version that made the export.
                if record_digest(record) != row["digest"]:
                    status = "revised"
            if lineage is None and record:
                lineage = record_digest(record)
            item = change(
                record,
                lineage,
                row["parent"] if status == "unchanged" else row["revision"],
            )
            yield (
                ExportItem(
                    memory=memory,
                    status=status,
                    private=private,
                    local_digest=digest,
                    change=item,
                ),
                original,
            )

    def team_exports(self) -> list[ExportItem]:
        with self.db:
            self.db.execute("BEGIN")
            return [entry for entry, _ in self._exports(False)]

    def prepare_export(
        self, ids: list[int] | None, redacted: bool = False
    ) -> list[ExportItem]:
        with self.db:
            self.db.execute("BEGIN")
            selected: list[ExportItem] = []
            wanted = set(ids) if ids is not None else None
            for item, original in self._exports(redacted):
                if wanted is None and item["status"] == "unchanged":
                    continue
                if wanted is not None and item["memory"] not in wanted:
                    continue
                record = item["change"]["record"]
                if record:
                    self._check_content(record)
                    if redact(record) != record or blocks_export(original):
                        raise ValueError(
                            "Remove private content or redact the selected memories."
                        )
                selected.append(item)
            if ids is not None and len(selected) != len(ids):
                raise ValueError("Select each available record only once.")
            if not selected:
                raise ValueError("No memories match this export.")
            if len({item["change"]["lineage"] for item in selected}) != len(selected):
                raise ValueError("Select one memory per lineage.")
            return selected

    def _event(self, action: str, item: Change, memory: int | None) -> None:
        record = item["record"]
        self.db.execute(
            "INSERT INTO team_events(action,lineage,revision,memory,parent,digest) VALUES(?,?,?,?,?,?)",
            (
                action,
                item["lineage"],
                item["revision"],
                memory,
                item["parent"],
                record_digest(record) if record else None,
            ),
        )

    def _save_head(self, item: Change, memory: int, digest: str) -> None:
        record = item["record"]
        self.db.execute(
            """INSERT INTO team_heads(lineage,memory,revision,parent,digest,local_digest) VALUES(?,?,?,?,?,?)
            ON CONFLICT(lineage) DO UPDATE SET memory=excluded.memory,revision=excluded.revision,parent=excluded.parent,
            digest=excluded.digest,local_digest=excluded.local_digest""",
            (
                item["lineage"],
                memory,
                item["revision"],
                item["parent"],
                record_digest(record) if record else None,
                digest,
            ),
        )

    def finish_export(self, items: list[ExportItem], action: str = "exported") -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for entry in items:
                item, memory = entry["change"], entry["memory"]
                head = self.db.execute(
                    "SELECT * FROM team_heads WHERE lineage=? OR memory=?",
                    (item["lineage"], memory),
                ).fetchone()
                if head and head["revision"] == item["revision"]:
                    if head["memory"] != memory:
                        raise ValueError(
                            "The export baseline changed. Review the export again."
                        )
                    self._remember_export(item, memory)
                    continue
                if (head["revision"] if head else None) != item["parent"] or (
                    head and head["memory"] != memory
                ):
                    raise ValueError(
                        "The export baseline changed. Review the export again."
                    )
                row = self.inspect(memory)
                expected = (
                    ("active",) if item["record"] else ("forgotten", "superseded")
                )
                if (
                    row["status"] not in expected
                    or record_digest(content(row)) != entry["local_digest"]
                ):
                    raise ValueError(
                        "A memory changed during export. Review the export again."
                    )
                self._save_head(item, memory, entry["local_digest"])
                self._event(action, item, memory)
                self._remember_export(item, memory)
            self.db.execute(
                "INSERT OR REPLACE INTO team_last_export(singleton,destination,total) VALUES(1,?,?)",
                (action, len(items)),
            )

    def _remember_export(self, item: Change, memory: int) -> None:
        if item["record"] is None:
            self.db.execute(
                "DELETE FROM team_export_copies WHERE lineage=?", (item["lineage"],)
            )
            return
        self.db.execute(
            """INSERT OR REPLACE INTO team_export_copies(lineage,memory,revision,content)
            VALUES(?,?,?,?)""",
            (item["lineage"], memory, item["revision"], json.dumps(item["record"])),
        )

    def team_ancestor(self, item: Change, revision: str) -> bool:
        """Allow intermediate file exports only on the same chain of revisions."""
        parent = item["parent"]
        seen = set()
        while parent and parent not in seen:
            if parent == revision:
                return True
            seen.add(parent)
            row = self.db.execute(
                "SELECT parent FROM team_events WHERE lineage=? AND revision=? ORDER BY seq DESC LIMIT 1",
                (item["lineage"], parent),
            ).fetchone()
            parent = row["parent"] if row else None
        return False

    def _incoming(self, item: Change, active: dict[int, SharedRecord]) -> Incoming:
        lineage, record = item["lineage"], item["record"]
        head = self.db.execute(
            "SELECT * FROM team_heads WHERE lineage=?", (lineage,)
        ).fetchone()
        last = self.db.execute(
            """SELECT e.memory,m.status,e.action FROM team_events e JOIN memories m ON m.id=e.memory
            WHERE e.lineage=? AND e.action IN ('candidate','verified','kept','forgotten')
            ORDER BY e.seq DESC LIMIT 1""",
            (lineage,),
        ).fetchone()
        memory = (
            head["memory"]
            if head
            else last["memory"]
            if last and last["action"] == "candidate"
            else None
        )
        status, reason = "new", "This memory has no local revision."
        if self.db.execute(
            "SELECT 1 FROM team_events WHERE lineage=? AND revision=?",
            (lineage, item["revision"]),
        ).fetchone():
            status, reason = "unchanged", "You already processed this revision."
        elif last and last["action"] == "candidate" and last["status"] == "candidate":
            status, reason = (
                "pending",
                "Review the existing candidate before you import another revision.",
            )
        elif record is None:
            status, reason = (
                ("retracted", "Confirm removal from local recall.")
                if memory in active
                else ("unchanged", "No active local memory needs removal.")
            )
        elif last and last["action"] == "candidate" and last["status"] == "forgotten":
            status, reason = "conflict", "You rejected an earlier revision."
        elif head:
            status, reason = (
                "revised",
                "Verification will replace the linked local memory.",
            )
            if memory not in active:
                status, reason = "conflict", "You archived the local memory."
            elif head["revision"] != item["parent"] or head[
                "local_digest"
            ] != record_digest(active[memory]):
                status, reason = (
                    "conflict",
                    "The local and incoming revisions diverged.",
                )
        else:
            matched = self._matching_record(record)
            receipt = self.db.execute(
                "SELECT memory FROM record_imports WHERE digest=?", (lineage,)
            ).fetchone()
            if matched is not None:
                memory = matched
                status, reason = "unchanged", "The same content exists locally."
                if (
                    matched in active
                    and not self.db.execute(
                        "SELECT 1 FROM team_heads WHERE memory=?", (matched,)
                    ).fetchone()
                ):
                    status, reason = (
                        "matched",
                        "Link the identical active memory to this team revision.",
                    )
            elif receipt and lineage == record_digest(record):
                memory = receipt["memory"]
                status, reason = "unchanged", "You already imported this JSONL memory."
            elif receipt:
                memory = receipt["memory"]
                status, reason = (
                    "conflict",
                    "Review the revision of an earlier JSONL import.",
                )
            else:
                for key, local in active.items():
                    if overlaps(record, local):
                        memory = key
                        status, reason = (
                            "overlap",
                            "Similar claims share a domain. Check whether both apply.",
                        )
                        break
        row = self.inspect(memory) if memory is not None else None
        return Incoming(
            status=status,
            reason=reason,
            change=item,
            memory=memory,
            local=content(row) if row else None,
            version=row["record_version"] if row else None,
            active=memory in active,
        )

    def _preview(self, changes: list[Change]) -> Preview:
        active = {
            r[0]: content(self.inspect(r[0]))
            for r in self.db.execute(
                "SELECT id FROM memories WHERE status='active' ORDER BY id"
            )
        }
        items: list[Incoming] = []
        seen = set()
        for number, item in enumerate(changes, 1):
            entry = self._incoming(item, active)
            if item["record"]:
                try:
                    check_shared_record(item["record"])
                    # A line that needs no import can name a domain that a merge removed.
                    if entry["status"] not in ("unchanged", "pending"):
                        self._check_content(item["record"])
                except ValueError as exc:
                    raise ValueError(f"Line {number}: {exc}") from exc
            if item["lineage"] not in seen:
                items.append(entry)
                seen.add(item["lineage"])
        return Preview(token=fingerprint(items), items=items)

    def preview_records(self, records: list[SharedRecord]) -> Preview:
        """Preview legacy imports without creating receipts or team links."""
        unique = self._unique_records(records, report_missing=True)
        items: list[Incoming] = []
        with self.db:
            self.db.execute("BEGIN")
            for digest, record in unique.items():
                match = self._legacy_match(digest, record)
                row = self.inspect(match.memory) if match.memory is not None else None
                reason = "Import this memory as a candidate."
                if match.has_receipt:
                    reason = "You already imported this JSONL memory."
                elif row:
                    reason = "The same content exists locally."
                items.append(
                    Incoming(
                        status="unchanged" if row else "new",
                        reason=reason,
                        change=change(record, digest, None),
                        memory=match.memory,
                        local=content(row) if row else None,
                        version=row["record_version"] if row else None,
                        active=bool(row and row["status"] == "active"),
                    )
                )
        return Preview(token=fingerprint(items), items=items)

    def preview_team(self, changes: list[Change]) -> Preview:
        with self.db:
            self.db.execute("BEGIN")
            return self._preview(changes)

    def apply_team(
        self, changes: list[Change], token: str, decisions: dict[str, Decision]
    ) -> Applied:
        revision = self.head()
        result = Applied(imported=[], forgotten=[], skipped=len(changes))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            plan = self._preview(changes)
            if token != plan["token"]:
                raise ValueError("The preview changed. Preview the import again.")
            for entry in plan["items"]:
                item, status, memory = entry["change"], entry["status"], entry["memory"]
                record = item["record"]
                choice = decisions.get(item["lineage"])
                action = choice["action"] if choice else "accept"
                if status in ("unchanged", "pending"):
                    continue
                if status == "matched" and memory and record:
                    if not self.db.execute(
                        "SELECT 1 FROM team_heads WHERE memory=?", (memory,)
                    ).fetchone():
                        self._save_head(item, memory, record_digest(record))
                        self._event("matched", item, memory)
                    continue
                if status not in ("new", "revised") and not choice:
                    raise ValueError(
                        "Resolve each conflict and retraction before import."
                    )
                if action == "keep":
                    if (
                        entry["active"]
                        and memory
                        and self.db.execute(
                            "SELECT 1 FROM team_heads WHERE memory=? AND lineage=?",
                            (memory, item["lineage"]),
                        ).fetchone()
                    ):
                        # Base the next local export on the revision that the user declined.
                        self._save_head(
                            item, memory, record_digest(record) if record else ""
                        )
                    self._event("kept", item, memory)
                    continue
                if status == "retracted" and memory and action == "forget":
                    self.db.execute(
                        "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                        (memory,),
                    )
                    self._drop_vector(memory)
                    self._save_head(
                        item, memory, record_digest(content(self.inspect(memory)))
                    )
                    self._event("forgotten", item, memory)
                    result["forgotten"].append(memory)
                else:
                    if (
                        not record
                        or action not in ("merge", "accept", "both")
                        or (action == "both" and status != "overlap")
                    ):
                        raise ValueError("Select a valid conflict resolution.")
                    if action == "merge":
                        if not choice or not choice["record"]:
                            raise ValueError("Supply the merged memory.")
                        record = choice["record"]
                        self._check_content(record)
                    candidate = self._insert_shared_candidate(record, revision)
                    if entry["active"] and action != "both":
                        self.db.execute(
                            "UPDATE memories SET revision_of=?,revision_source_version=?,is_revision=1 WHERE id=?",
                            (memory, entry["version"], candidate),
                        )
                    self._event("candidate", item, candidate)
                    result["imported"].append(candidate)
                result["skipped"] -= 1
        return result
