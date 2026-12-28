"""Submit, verify, revise, and delete records, and keep their checks and reviews."""

import hashlib
import json
import shlex
import time
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, NotRequired, TypedDict, cast

from mem_construct.classification.domain.catalog import (
    FALLBACK_SCOPES,
    BackgroundScopedRecord,
    background_scoped_records,
    changed_domains,
    domain_text,
    foreground,
    missing_domains,
    module_names,
    path_domains,
    rule_labels,
    scope_ids,
    terms,
    widened_domains,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_version,
    committed_catalogs,
    judged_catalog_version,
)
from mem_construct.embedding.infrastructure.embedder import (
    EMBED_BATCH,
    embed,
)
from mem_construct.memory.domain.tasks import (
    DomainReview,
    DomainSuggestion,
    domain_review_status,
)
from mem_construct.memory.domain.records import (
    NOTE_MAX_CHARS,
    RelatedMemory,
    Replacement,
    approval_needs_proof,
    checked_replacements,
    named_test_files,
    prose_replacements,
    compose_claim,
    is_automatic_approval,
    possible_relation,
    RecordImprovement,
    SourceDecision,
    SharedRecord,
    RecordSnapshot,
    RecordChangedError,
    VERIFIABLE_STATUSES,
    CHECK_COMMAND_VERDICTS,
    CHECK_VERDICT_FAILED,
    OutdatedMemory,
    rank_affected_memories,
    CheckFailure,
    CheckVerdict,
    describe_check_failure,
    is_check_out_of_date,
    check_command_paths,
    check_shared_record,
    check_submission,
    checked_arguments,
    checked_command,
    is_manual_check,
    record_digest,
    shares_subject,
    usable_example,
    unfinished,
)
from mem_construct.memory.domain.sources import (
    check_source,
)
from mem_construct.memory.domain.sharing import SECRET
from mem_construct.memory.infrastructure.database import HELD_DRAFTS
from mem_construct.memory.application.store_connection import (
    MAX_COSINE_DISTANCE,
    pack,
    vector_text,
)
from mem_construct.workspace.infrastructure.settings import vector_min_similarity
from mem_construct.workspace.infrastructure.project import (
    commits_since,
    committed_changed_files,
    non_portable_check_argument,
)
from mem_construct.workspace.infrastructure.source_lines import (
    SavedLine,
    source_line_states,
)
from mem_construct.memory.application.store_source_lines import (
    LINES_CHANGED,
    SourceLineStatus,
    SourceLineStore,
    removed_source,
)


RELATED_LIMIT = 3
RELATION_CANDIDATES = 20
RELATION_TERM_LIMIT = 80
PRODUCED_MEMORY_PREVIEW = 180
# A saved check counts as old when this many commits came after the run that saved it.
OLD_CHECK_COMMITS = 20
# A new candidate at least this similar to an active record names it as a possible
# duplicate. With the shipped embedder, duplicates and distinct records can score alike,
# so the review shows the match and the user decides.
DUPLICATE_MIN_SIMILARITY = 0.75
RECORD_SNAPSHOT_FIELDS = frozenset(
    (
        "status",
        "text",
        "evidence",
        "proposed_example",
        "example",
        "proposed_check",
        "kind",
        "scopes",
    )
)


# The columns of a record domain check in the records query, without the review_ prefix.
REVIEW_COLUMNS = ("status", "suggestions", "error", "checked", "catalog")
# The activities of a check run or a check change. The latest one is the current state of the check.
CHECK_RUN_ACTIONS = "'check failed','check saved','check passed'"
LATEST_CHECK_RUN = (
    "SELECT max(seq) FROM memory_activity WHERE memory=? "
    f"AND action IN ({CHECK_RUN_ACTIONS})"
)
# A verdict that waits for the user: a disproved claim, or a check that the judge corrected.
# A later proof ends the review. The alias v names check_verdicts and m names memories.
COMMAND_VERDICTS_SQL = ",".join(f"'{verdict}'" for verdict in CHECK_COMMAND_VERDICTS)
OPEN_CHECK_REVIEW = f"""(v.verdict='disproved'
OR (v.verdict IN ({COMMAND_VERDICTS_SQL}) AND v.command IS NOT NULL))
AND NOT EXISTS(SELECT 1 FROM memory_activity w
WHERE w.memory=m.id AND w.action='verified' AND w.seq>v.seq)"""
NO_DISPROVING_VERDICT = "No open judge verdict disproves the latest check run."


# The columns of a check verdict in the records query, without the verdict_ prefix.
VERDICT_COLUMNS = ("name", "reason", "command", "checked")
# A claim this old belongs to a run that stopped. The UI server keeps one run for each project.
CATALOG_CLAIM_SECONDS = 900


# The active memories with the catalog stamp, the domain review and the vector that a
# catalog check reads.
OUTDATED_CANDIDATES = """SELECT m.id,m.scopes,s.catalog_version,
r.catalog_version AS reviewed,v.digest AS vector
FROM memories m
LEFT JOIN record_scope_catalogs s ON s.memory=m.id
LEFT JOIN record_domain_reviews r ON r.memory=m.id
LEFT JOIN vector_sources v ON v.memory=m.id
WHERE m.status='active'"""


def _settled_state(row: sqlite3.Row) -> tuple[object, ...]:
    """The parts of a memory that a catalog decision depends on."""
    return row["scopes"], row["catalog_version"], row["reviewed"], row["vector"]


class RecordChanged(ValueError):
    """The record changed while the judge read it, so the answer is for an older record."""


class CatalogCheck(TypedDict):
    # The memories for an automatic judge run.
    ids: list[int]
    # The memories whose catalog flag the change no longer needs.
    cleared: int
    # The seconds until the catalog counts as quiet, or 0 when the check did not wait.
    wait: float


def _decode_proposed_check(record: dict) -> None:
    """Keep the original arguments for version checks and review history."""
    if record["proposed_check"]:
        command = json.loads(record["proposed_check"])
        record["proposed_check"] = command
        if is_manual_check(command):
            record["manual_check"] = " ".join(command)


def source_freshness(lines: list[SourceLineStatus]) -> str:
    if removed_source(lines):
        return "changed"
    if not lines:
        return "untracked"
    return "current" if all(item["state"] == "current" for item in lines) else "unknown"


INVESTIGATION_CHANGED = "The investigation changed. Reopen the review."
# The wait for another writer after a judge run.
SAVE_ATTEMPTS = 10
SAVE_RETRY_SECONDS = 0.3


@dataclass(frozen=True)
class SourceSnapshot:
    memory: int
    version: str
    lines: list[SavedLine]
    activity: int | None
    history: int | None
    drafts: tuple["SourceSnapshot", ...]


def _with_source_lines(
    record: dict[str, Any], lines: list[SourceLineStatus]
) -> dict[str, Any]:
    """Add the source lines, and whether a commit removed one of them."""
    record["source_lines"] = lines
    record["source_freshness"] = source_freshness(lines)
    record["source_removed"] = record["source_freshness"] == "changed"
    record["validity"] = {
        "active": "verified",
        "candidate": "unverified",
        "contradicted": "contradicted",
    }.get(record["status"], "archived")
    return record


def _record_snapshot(record: Mapping[str, Any]) -> RecordSnapshot:
    """Copy the assessed fields without sharing mutable command arguments."""
    snapshot = {field: record[field] for field in RECORD_SNAPSHOT_FIELDS}
    if snapshot["proposed_check"] is not None:
        snapshot["proposed_check"] = list(snapshot["proposed_check"])
    if record.get("proof") is not None:
        snapshot["proof"] = record["proof"]
    return cast(RecordSnapshot, snapshot)


def _record_version(record: Mapping[str, Any]) -> str:
    """Identify the exact mutable fields and status assessed by a review."""
    return hashlib.sha256(
        json.dumps(
            _record_snapshot(record), sort_keys=True, ensure_ascii=False
        ).encode()
    ).hexdigest()


def _checked_record_snapshot(snapshot: RecordSnapshot, version: str) -> str:
    """Validate a supplied snapshot and bind it to the assessed record version."""
    if not RECORD_SNAPSHOT_FIELDS <= set(snapshot) or set(
        snapshot
    ) - RECORD_SNAPSHOT_FIELDS - {"proof"}:
        raise ValueError("Supply every assessed record field and no extra fields.")
    text_fields = ("status", "text", "evidence", "kind", "scopes")
    if not all(isinstance(snapshot.get(field), str) for field in text_fields):
        raise ValueError("Supply text for the assessed record fields.")
    if not all(
        snapshot.get(field) is None or isinstance(snapshot.get(field), str)
        for field in ("example", "proposed_example")
    ):
        raise ValueError("Supply text or null for the assessed examples.")
    if "proof" in snapshot and not isinstance(snapshot["proof"], str):
        raise ValueError("Supply text for the assessed verification proof.")
    if snapshot["proposed_check"] is not None:
        checked_arguments(snapshot["proposed_check"])
    if _record_version(snapshot) != version:
        raise ValueError("The assessed record snapshot does not match its version.")
    return json.dumps(snapshot, sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True)
class LegacyMatch:
    memory: int | None
    has_receipt: bool


class ImportResult(TypedDict):
    imported: list[int]
    skipped: int


class AutomaticDomains(TypedDict):
    """The domains that an automatic judge check replaced, while Undo can restore them."""

    previous: list[str]
    # The reason of the judge for each new domain. A change of an earlier version has none.
    reasons: dict[str, str]


class ProposedReview(TypedDict):
    review_head: NotRequired[str]
    repository_changed: NotRequired[bool]
    needs_verification: NotRequired[bool]
    retained_current: NotRequired[bool]
    record_version: str | None
    stale: bool
    accept: bool
    # None for a recommendation from an earlier version, which had no reason.
    reason: str | None
    evidence: str


class PossibleDuplicate(TypedDict):
    id: int
    text: str
    similarity: float


class ProposedReplacement(TypedDict):
    id: int
    text: str
    status: str
    reason: str
    record_version: str
    # The memory changed after the proposal, so the reason can be out of date.
    changed: bool


class AutomaticCheck(TypedDict):
    """The run that tried to approve a candidate. A stopped run has no result."""

    exit_code: int | None
    output: str | None


class NewerClaim(TypedDict):
    id: int
    text: str


def record_list(ids: list[int]) -> str:
    """Name the records of a deletion effect, for example "records #5 and #7"."""
    names = [f"#{memory}" for memory in ids]
    if len(names) == 1:
        return f"record {names[0]}"
    return f"records {', '.join(names[:-1])} and {names[-1]}"


def replaced_draft_proof(memory: int) -> str:
    """The review history entry of a draft that the approval of a newer draft retired."""
    return f"Memory #{memory} replaces this draft."


def record_preview(text: str) -> str:
    if len(text) > PRODUCED_MEMORY_PREVIEW:
        return text[:PRODUCED_MEMORY_PREVIEW].rstrip() + "…"
    return text


class RecordStore(SourceLineStore):
    def inspect(self, memory: int) -> dict[str, Any]:
        record = self._find_record(memory)
        if record is None:
            raise ValueError("Record does not exist.")
        return record

    def inspect_details(self, memory: int) -> dict[str, Any]:
        """Include local context for an explicit inspection."""
        record = self.inspect(memory)
        check = self.db.execute(
            "SELECT command,revision FROM checks WHERE memory=?", (memory,)
        ).fetchone()
        source = self.db.execute(
            "SELECT source,part FROM record_sources WHERE memory=?", (memory,)
        ).fetchone()
        record["saved_check"] = json.loads(check["command"]) if check else None
        record["saved_check_revision"] = check["revision"] if check else None
        lines = self.source_lines(memory)
        _with_source_lines(record, lines)
        if record["status"] == "active" and record["source_removed"]:
            head = self.head()
            snapshot = self.source_snapshot(memory)
            claim = self.source_claims([snapshot])[0]
            self.require_source_snapshots([snapshot])
            evidence = ("source_lines", "saved_check", "saved_check_revision")
            if (
                head != self.head()
                or snapshot.version != record["record_version"]
                or any(claim[field] != record[field] for field in evidence)
            ):
                raise RecordChangedError("Inspect the changed memory again.")
            proposal = self.source_proposal(head, snapshot)
            investigation = (
                unfinished(proposal) if proposal else self.earlier_investigation(memory)
            )
            record["source_review"] = {
                "fingerprint": self.source_fingerprint(head, snapshot, investigation),
                "head": head,
                "pending": proposal is not None and investigation is None,
                "drafts": claim["drafts"],
                **({"investigation": investigation} if investigation else {}),
            }
        return {
            **record,
            "source": dict(source) if source else None,
            "related": self.related_memories(memory, record["text"]),
            "review_history": self.record_review_history(memory),
        }

    def related_memories(self, memory: int, text: str) -> list[RelatedMemory]:
        """Find active claims for comparison, even without the embedding worker."""
        words = list(dict.fromkeys(terms(text)))[:RELATION_TERM_LIMIT]
        if not words:
            return []
        rows = self.db.execute(
            """SELECT m.id,m.text FROM search JOIN memories m ON m.id=search.rowid
            WHERE search MATCH ? AND m.status='active' AND m.id<>?
            ORDER BY rank,m.id LIMIT ?""",
            (" OR ".join(f'"{word}"' for word in words), memory, RELATION_CANDIDATES),
        )
        matches: list[RelatedMemory] = []
        for other, claim in rows:
            relation = possible_relation(text, claim)
            if relation:
                matches.append(RelatedMemory(id=other, text=claim, relation=relation))
        matches.sort(key=lambda item: item["relation"] == "complement")
        # A conflict needs the proof of the user, so the limit never hides one.
        conflicts = [item for item in matches if item["relation"] == "conflict"]
        others = [item for item in matches if item["relation"] != "conflict"]
        return conflicts + others[: max(RELATED_LIMIT - len(conflicts), 0)]

    def evidence_warnings(self, memories: list[int]) -> dict[str, str]:
        """Return warnings only for the records in this delivery."""
        if not memories:
            return {}
        return self._warnings(memories, self.all_source_lines(memories))

    def _warnings(
        self, memories: list[int], sources: dict[int, list[SourceLineStatus]]
    ) -> dict[str, str]:
        # The reason of each memory whose latest check failed.
        failed = {
            row[0]: describe_check_failure(json.loads(row[1] or "[]"), row[2])
            for row in self.db.execute(
                f"""SELECT j.value,k.command,e.exit_code
                FROM json_each(?) j JOIN memory_activity a ON a.seq=(
                SELECT seq FROM memory_activity WHERE memory=j.value
                AND action IN ({CHECK_RUN_ACTIONS})
                ORDER BY seq DESC LIMIT 1)
                LEFT JOIN checks k ON k.memory=j.value
                LEFT JOIN check_failures e ON e.seq=a.seq WHERE a.action='check failed'""",
                (json.dumps(memories),),
            )
        }
        warnings = {}
        for memory in memories:
            reasons = []
            if removed_source(sources.get(memory, [])):
                reasons.append("Source changed")
            if memory in failed:
                reasons.append(failed[memory])
            if reasons:
                warnings[str(memory)] = ". ".join(reasons) + "."
        return warnings

    def source_claims(self, snapshots: list[SourceSnapshot]) -> list[dict[str, Any]]:
        """Read only the fields needed for a source review."""
        memories = [snapshot.memory for snapshot in snapshots]
        sources = self.all_source_lines(memories)
        warnings = self._warnings(memories, sources)
        checks = {
            row["memory"]: row
            for row in self.db.execute(
                "SELECT memory,command,revision FROM checks WHERE memory IN (SELECT value FROM json_each(?))",
                (json.dumps(memories),),
            )
        }
        claims = []
        for snapshot in snapshots:
            memory = snapshot.memory
            record = self.inspect(memory)
            if record["status"] != "active":
                raise RecordChangedError("Select active memories for a group review.")
            check = checks.get(memory)
            claims.append(
                {
                    "id": memory,
                    **_record_snapshot(record),
                    "saved_check": json.loads(check["command"]) if check else None,
                    "saved_check_revision": check["revision"] if check else None,
                    "source_lines": sources.get(memory, []),
                    "warning": warnings.get(str(memory)),
                    "drafts": [
                        {
                            "id": draft.memory,
                            "disputed": self._draft_disputed(
                                draft.memory, draft.version
                            ),
                            **_record_snapshot(self.inspect(draft.memory)),
                        }
                        for draft in snapshot.drafts
                    ],
                }
            )
        return claims

    def source_snapshot(self, memory: int) -> SourceSnapshot:
        """Bind the claim, source revisions and latest check to a review."""
        record = self.inspect(memory)
        activity = self.one(
            "SELECT max(seq) AS latest FROM memory_activity WHERE memory=?", (memory,)
        )
        history = self.one(
            "SELECT max(seq) AS latest FROM record_review_history WHERE memory=?",
            (memory,),
        )
        lines = self._saved_lines(memory)
        drafts = []
        if record["status"] == "active" and lines:
            rows = self.db.execute(
                """SELECT id FROM memories WHERE status='candidate' AND revision_of=?
                AND revision_source_version=? ORDER BY id""",
                (memory, record["record_version"]),
            )
            for row in rows:
                draft = self.source_snapshot(row["id"])
                if draft.lines == lines:
                    drafts.append(draft)
        return SourceSnapshot(
            memory,
            record["record_version"],
            lines,
            activity["latest"],
            history["latest"],
            tuple(drafts),
        )

    def source_fingerprint(
        self,
        head: str,
        snapshot: SourceSnapshot,
        investigation: SourceDecision | None = None,
    ) -> str:
        data = json.dumps([self.folder.name, head, asdict(snapshot)], sort_keys=True)
        if investigation:
            data += json.dumps(investigation, sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    def source_proposal(
        self, head: str, snapshot: SourceSnapshot
    ) -> SourceDecision | None:
        row = self.db.execute(
            "SELECT decision FROM source_proposals WHERE memory=? AND fingerprint=?",
            (snapshot.memory, self.source_fingerprint(head, snapshot)),
        ).fetchone()
        return cast(SourceDecision, json.loads(row[0])) if row else None

    def latest_source_decision(self, memory: int) -> SourceDecision | None:
        """Return the decision that was saved last, at any commit."""
        row = self.db.execute(
            "SELECT decision FROM source_proposals WHERE memory=? ORDER BY rowid DESC LIMIT 1",
            (memory,),
        ).fetchone()
        return cast(SourceDecision, json.loads(row[0])) if row else None

    def earlier_investigation(self, memory: int) -> SourceDecision | None:
        """Return the latest saved decision of an investigation that the user did not finish.

        A later commit or check makes it outdated. A recommendation can continue an investigation.
        """
        decision = self.latest_source_decision(memory)
        if decision and decision.get("continues"):
            return decision
        return unfinished(decision)

    def propose_sources(
        self, head: str, snapshot: SourceSnapshot, decision: SourceDecision
    ) -> bool:
        """Keep the first recommendation for this version until the user decides."""
        with self.db:
            self._begin_at_head(head)
            self.require_source_snapshots([snapshot])
            if self.earlier_investigation(snapshot.memory):
                raise RecordChangedError(INVESTIGATION_CHANGED)
            inserted = self.db.execute(
                """INSERT INTO source_proposals(memory,fingerprint,decision) VALUES(?,?,?)
                ON CONFLICT(memory,fingerprint) DO NOTHING""",
                (
                    snapshot.memory,
                    self.source_fingerprint(head, snapshot),
                    json.dumps(decision),
                ),
            )
        return inserted.rowcount == 1

    def open_source_reviews(self) -> list[int]:
        """List the active records with a source decision that waits for the user.

        A removed source line alone only warns agents.
        """
        head = self.head()
        proposed = self.db.execute(
            """SELECT DISTINCT p.memory FROM source_proposals p
            JOIN memories m ON m.id=p.memory WHERE m.status='active' ORDER BY p.memory"""
        ).fetchall()
        lines = self.all_source_lines([row[0] for row in proposed])
        return [
            memory
            for memory, sources in lines.items()
            if removed_source(sources)
            and (
                self.source_proposal(head, self.source_snapshot(memory))
                or self.earlier_investigation(memory)
            )
        ]

    def save_investigations(
        self,
        head: str,
        snapshots: list[SourceSnapshot],
        latest: dict[int, SourceDecision],
        updates: dict[int, SourceDecision],
    ) -> None:
        """Save unresolved findings and follow-up results without changing recall.

        The judge already finished, so a short lock of another writer must not lose its answer.
        Refuse when another review saved a decision after this one read the latest decisions.
        """
        for attempt in range(1, SAVE_ATTEMPTS + 1):
            try:
                return self._write_investigations(head, snapshots, latest, updates)
            except sqlite3.OperationalError as exc:
                if (
                    exc.sqlite_errorcode != sqlite3.SQLITE_BUSY
                    or attempt == SAVE_ATTEMPTS
                ):
                    raise
                time.sleep(SAVE_RETRY_SECONDS)

    def _write_investigations(
        self,
        head: str,
        snapshots: list[SourceSnapshot],
        latest: dict[int, SourceDecision],
        updates: dict[int, SourceDecision],
    ) -> None:
        with self.db:
            self._begin_at_head(head)
            self.require_source_snapshots(snapshots)
            for snapshot in snapshots:
                memory = snapshot.memory
                if memory not in updates:
                    continue
                if self.latest_source_decision(memory) != latest.get(memory):
                    raise RecordChangedError(INVESTIGATION_CHANGED)
                # A replaced row moves to the end, so the latest save has the highest rowid.
                self.db.execute(
                    """INSERT OR REPLACE INTO source_proposals(memory,fingerprint,decision)
                    VALUES(?,?,?)""",
                    (
                        memory,
                        self.source_fingerprint(head, snapshot),
                        json.dumps(updates[memory]),
                    ),
                )

    def require_source_snapshots(self, snapshots: list[SourceSnapshot]) -> None:
        for snapshot in snapshots:
            if self.source_snapshot(snapshot.memory) != snapshot:
                raise RecordChangedError(
                    "A reviewed memory changed. Prepare another review."
                )

    def current_replacements(self, head: str, lines: list[SavedLine]) -> bool:
        return all(
            state == "current"
            for state, _ in source_line_states(self.root, head, lines)
        )

    def _draft_disputed(self, memory: int, version: str) -> bool:
        return (
            self.db.execute(
                """SELECT 1 FROM proposed_reviews WHERE memory=?
            AND (record_version IS NULL OR record_version=?)
            AND (accept=0 OR needs_verification=1)""",
                (memory, version),
            ).fetchone()
            is not None
        )

    def revision_conflict(self, memory: int, text: str) -> str | None:
        # A rephrased claim cannot resolve an objection to a pending revision.
        for row in self.db.execute(
            "SELECT id FROM memories WHERE revision_of=? AND status='candidate'",
            (memory,),
        ):
            draft = self.inspect(row["id"])
            if self._draft_disputed(draft["id"], draft["record_version"]):
                return f"Draft #{draft['id']} has an unresolved objection. Supply independent proof before replacing the original."
        for other in self.related_memories(memory, text):
            if other["relation"] == "conflict":
                return f"The proposed revision may conflict with active memory #{other['id']}. Compare the claims before approval."
        return None

    def _begin_at_head(self, head: str) -> None:
        # Do not wait behind another writer after checking HEAD. A retry checks Git again.
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        try:
            if head != self.head():
                raise RecordChangedError(
                    "The repository changed. Prepare another review."
                )
            self.db.execute("BEGIN IMMEDIATE")
        finally:
            self.db.execute(f"PRAGMA busy_timeout={timeout}")

    def apply_source_decisions(
        self,
        head: str,
        snapshots: list[SourceSnapshot],
        decisions: list[SourceDecision],
        latest: dict[int, SourceDecision] | None = None,
    ) -> dict[str, int]:
        """Apply the decisions that the user approved in one transaction."""
        selected = [item["memory"] for item in decisions]
        if (
            not selected
            or len(set(selected)) != len(selected)
            or selected != [s.memory for s in snapshots]
        ):
            raise ValueError("Select each reviewed memory once.")
        self.require_source_snapshots(snapshots)
        replacements = {}
        indexes = {}
        for item in decisions:
            if item["action"] not in ("keep", "revise", "archive", "contradict"):
                raise ValueError("Select an actionable recommendation.")
            if item["action"] in ("keep", "revise") and not item["lines"]:
                raise ValueError("Supply the replacement source lines.")
            if item["lines"]:
                lines = self.existing_source_lines(item["lines"])
                saved = [SavedLine(line["path"], line["line"], head) for line in lines]
                if not self.current_replacements(head, saved):
                    raise RecordChangedError(
                        "A replacement line is missing from the reviewed commit."
                    )
                replacements[item["memory"]] = saved

            draft = item["revision"]
            if draft:
                text = vector_text(
                    {
                        "text": draft["text"].strip(),
                        "example": (draft["example"] or "").strip(),
                    }
                )
                vectors = embed([text])
                if vectors:
                    indexes[item["memory"]] = (text, vectors[0])

        result = {}
        with self.db:
            self._begin_at_head(head)
            self.require_source_snapshots(snapshots)
            for snapshot, item in zip(snapshots, decisions, strict=True):
                memory = item["memory"]
                if latest is not None and (
                    self.latest_source_decision(memory) != latest.get(memory)
                ):
                    raise RecordChangedError(INVESTIGATION_CHANGED)
                record = self.inspect(memory)
                if record["status"] != "active":
                    raise RecordChangedError(
                        "Only active memories qualify for a group decision."
                    )
                if item["revision"]:
                    conflict = self.revision_conflict(memory, item["revision"]["text"])
                    if conflict:
                        raise RecordChangedError(conflict)
                for linked in snapshot.drafts:
                    self._edit_record(
                        linked.memory,
                        "forget",
                        f"Resolved with memory #{memory}. {item['reason']}",
                        expect="candidate",
                    )
                target = self._apply_source_decision(
                    record, item, head, snapshot, replacements.get(memory)
                )
                if memory in indexes:
                    self._put_vector(target, *indexes[memory])
                self.db.execute(
                    "DELETE FROM source_proposals WHERE memory=?", (memory,)
                )
                result[str(memory)] = target
        return result

    def _apply_source_decision(
        self,
        record: dict,
        item: SourceDecision,
        head: str,
        snapshot: SourceSnapshot,
        lines: list[SavedLine] | None,
    ) -> int:
        memory, action = item["memory"], item["action"]
        target = memory
        if action == "keep":
            assert lines
            self._replace_source_lines(memory, lines)
        elif action == "revise":
            draft = item["revision"]
            if draft is None:
                raise ValueError("Supply a revision candidate.")
            command = (
                checked_command(draft["check"]) if draft["check"] is not None else None
            )
            assert lines
            target = self._create_revision(
                memory,
                record["record_version"],
                head,
                draft["text"],
                draft["evidence"],
                draft["example"],
                command,
                lines,
                require_new=True,
            )["id"]
            self._edit_record(
                target,
                "verify",
                "User approved the revised claim and evidence. " + draft["evidence"],
                example=draft["example"],
                expect="candidate",
            )
        else:
            self._retire_record(memory, action == "contradict")
        evidence = [item["verification"], "Previous source lines"]
        evidence.extend(f"{line.path}: {line.line}" for line in snapshot.lines)
        evidence.extend(
            f"Closed revision candidate #{draft.memory}" for draft in snapshot.drafts
        )
        if lines:
            evidence.append("Replacement source lines")
            evidence.extend(f"{line.path}: {line.line}" for line in lines)
        if action == "revise":
            evidence.append(f"Approved revision #{target}")
        self.db.execute(
            """INSERT INTO record_review_history(memory,event,reason,evidence,record_version,record_snapshot,review_head)
            VALUES(?,?,?,?,?,?,?)""",
            (
                memory,
                "revision_approved" if action == "revise" else action,
                item["reason"],
                "\n".join(evidence),
                record["record_version"],
                json.dumps(_record_snapshot(record)),
                head,
            ),
        )
        return target

    def _replace_source_lines(self, memory: int, lines: list[SavedLine]) -> None:
        self.db.execute("DELETE FROM record_source_lines WHERE memory=?", (memory,))
        self._insert_source_lines(memory, lines)

    def save_source_lines(
        self,
        memory: int,
        lines: object,
        previous: object = None,
        *,
        expected_head: str | None = None,
        expected_version: str | None = None,
    ) -> list[SourceLineStatus]:
        """Replace the source lines of a record. The claim and its verification stay unchanged.

        A line that stays keeps its revision, so a removed line keeps its flag. With
        previous, refuse when another process changed the lines.
        """
        stored, replacements = self._prepare_source_lines(
            memory, lines, previous, expected_head
        )
        states = source_line_states(self.root, self.head(), replacements)
        resolved = all(state != "removed" for state, _ in states)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if record["status"] not in VERIFIABLE_STATUSES:
                raise RecordChangedError("Select a candidate or an active record.")
            if (
                expected_version is not None
                and record["record_version"] != expected_version
            ):
                raise RecordChangedError(
                    "The memory changed. Reload it before saving the source lines."
                )
            if self._saved_lines(memory) != stored:
                raise RecordChangedError(LINES_CHANGED)
            self._replace_source_lines(memory, replacements)
            if resolved:
                # The new lines finish the review, so a later change starts without old findings.
                self.db.execute(
                    "DELETE FROM source_proposals WHERE memory=?", (memory,)
                )
        return self.source_lines(memory)

    def save_recall_note(
        self, memory: int, note: str, previous: str, expected_version: str
    ) -> str:
        """Save local context separately from the verified claim and its proof."""
        if len(note) > NOTE_MAX_CHARS or any(
            not c.isprintable() and c != "\n" for c in note
        ):
            raise ValueError(
                f"Use at most {NOTE_MAX_CHARS} printable characters or line breaks."
            )
        note = note.strip()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if (
                record["status"] not in VERIFIABLE_STATUSES
                or record["record_version"] != expected_version
            ):
                raise RecordChangedError(
                    "The memory changed. Reload it before saving the note."
                )
            current = record["user_note"] or ""
            if current == note:
                return note
            if current != previous:
                raise RecordChangedError("The note changed. Reload it before saving.")
            if note:
                self.db.execute(
                    """INSERT INTO recall_notes(memory,note) VALUES(?,?)
                    ON CONFLICT(memory) DO UPDATE SET note=excluded.note""",
                    (memory, note),
                )
            else:
                self.db.execute("DELETE FROM recall_notes WHERE memory=?", (memory,))
            return note

    def _claim_domains(self, text: str, example: str | None) -> list[str]:
        ids = rule_labels(text, self.nodes)[1]
        if ids == ["unknown"] and example:
            ids = rule_labels(example, self.nodes)[1]
        return scope_ids(self.nodes, ids)

    def _suggest_missing_domains(self, record: dict[str, Any]) -> None:
        if record["status"] not in VERIFIABLE_STATUSES or json.loads(
            record["scopes"]
        ) != ["unknown"]:
            return
        ids = self._claim_domains(
            record["text"], record["example"] or record["proposed_example"]
        )
        if ids != ["unknown"]:
            record["suggested_domains"] = ids

    def _find_record(self, memory: int) -> dict[str, Any] | None:
        row = self.db.execute(
            """SELECT m.*, n.note AS user_note, x.proposed AS proposed_example, x.verified AS example,
            c.command AS proposed_check FROM memories m
            LEFT JOIN recall_notes n ON n.memory=m.id
            LEFT JOIN examples x ON x.memory=m.id
            LEFT JOIN proposed_checks c ON c.memory=m.id WHERE m.id=?""",
            (memory,),
        ).fetchone()
        if row is None:
            return None
        record = dict(row)
        _decode_proposed_check(record)
        record["record_version"] = _record_version(record)
        return record

    def _stamp_record_scopes(self, memory: int, version: str | None = None) -> None:
        """Note the catalog version of new record scopes. Run it in the write transaction."""
        self.db.execute(
            """INSERT OR REPLACE INTO record_scope_catalogs(memory,catalog_version)
            VALUES(?,?)""",
            (memory, version or self.current_catalog_version()),
        )

    def check_catalog_change(
        self, judge: bool, *, at_once: bool = False
    ) -> CatalogCheck:
        """Settle a catalog change once the catalog file stays unchanged.

        Each judged catalog version is settled once. With judge, the result also names the
        affected memories, the nearest first, for one automatic judge run of that version. A run that
        stops early, for example when the page closes, is claimed again after
        CATALOG_CLAIM_SECONDS with the memories that the judge did not finish.
        A missing worker leaves the version open for a later call.
        With at_once, the user asks for the check now. It then does not wait for a quiet
        file, and it takes each affected memory, also one of an earlier claim.
        """
        wait = self.catalog_quiet_wait()
        if wait is None:
            return CatalogCheck(ids=[], cleared=0, wait=0)
        if wait > 0 and not at_once:
            return CatalogCheck(ids=[], cleared=0, wait=wait)
        version = judged_catalog_version(self.nodes)
        row = None
        if not at_once:
            row = self.db.execute(
                "SELECT judged FROM catalog_checks WHERE judged_version=?", (version,)
            ).fetchone()
        if row and row[0]:
            return CatalogCheck(
                ids=self._reclaim_catalog_check(version) if judge else [],
                cleared=0,
                wait=0,
            )
        if row and not judge:
            return CatalogCheck(ids=[], cleared=0, wait=0)
        ranked, cleared, complete = self.settle_catalog_change()
        if not complete:
            return CatalogCheck(ids=[], cleared=cleared, wait=0)
        # Another request can settle the same version meanwhile. Only one claims its judge run.
        ids = ranked if judge else []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT judged FROM catalog_checks WHERE judged_version=?", (version,)
            ).fetchone()
            # A memory that left the queue after the settle is not claimed.
            ids = (
                []
                if row and row[0] and not at_once
                else self._still_outdated(ids, self.equivalent_catalog_versions())
            )
            self.db.execute(
                """INSERT INTO catalog_checks VALUES(?,?) ON CONFLICT(judged_version)
                DO UPDATE SET judged=max(judged,excluded.judged)""",
                (version, time.time() if judge else 0),
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO catalog_check_claims VALUES(?,?)",
                [(version, memory) for memory in ids],
            )
        return CatalogCheck(ids=ids, cleared=cleared, wait=0)

    def catalog_check_wait(self) -> float | None:
        """Return the seconds until a catalog check can run, or None when no memory waits."""
        return self.catalog_quiet_wait() if self.outdated_memories() else None

    def outdated_memories(self) -> list[int]:
        """List the active memories that wait for a check of the current catalog."""
        equivalent = self.equivalent_catalog_versions()
        return [
            row["id"]
            for row in self.db.execute(OUTDATED_CANDIDATES)
            if row["catalog_version"] not in equivalent
            and row["reviewed"] not in equivalent
        ]

    def awaits_domain_check(self, memory: int) -> bool:
        """Whether an active memory waits for a check, or its last check gave no answer."""
        return memory in self.outdated_memories() or memory in (
            self.open_domain_reviews("failed")
        )

    def apply_domain_suggestion(self, memory: int) -> bool:
        """Save the domains that the judge suggests, and keep the earlier ones for one Undo.

        Only a difference of the current catalog applies, and only to an active memory.
        A suggestion without a catalog domain waits for the user.
        """
        with self.db:
            # One transaction reads the suggestion, saves the domains and keeps the Undo.
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                """SELECT m.scopes,r.suggestions,r.catalog_version FROM memories m
                JOIN record_domain_reviews r ON r.memory=m.id
                WHERE m.id=? AND m.status='active' AND r.status='differs'""",
                (memory,),
            ).fetchone()
            if row is None or row["catalog_version"] not in (
                self.equivalent_catalog_versions()
            ):
                return False
            reasons = {
                item["id"]: item["reason"]
                for item in json.loads(row["suggestions"])
                if item["id"] in self.nodes
            }
            if not reasons:
                return False
            saved = self._edit_record(memory, "scope", "", scopes=list(reasons))
            self.db.execute(
                """INSERT OR REPLACE INTO automatic_domain_changes
                (memory,previous,applied,changed,reasons) VALUES(?,?,?,?,?)""",
                (
                    memory,
                    row["scopes"],
                    saved["scopes"],
                    time.time(),
                    json.dumps(reasons),
                ),
            )
        return True

    def automatic_domain_changes(self) -> dict[int, AutomaticDomains]:
        """Return the change of each memory that still has its automatic domains."""
        return {
            row[0]: AutomaticDomains(
                previous=json.loads(row[1]), reasons=json.loads(row[2] or "{}")
            )
            for row in self.db.execute(
                """SELECT c.memory,c.previous,c.reasons FROM automatic_domain_changes c
                JOIN memories m ON m.id=c.memory AND m.scopes=c.applied"""
            )
        }

    def count_active_domain_changes(self) -> int:
        """Count the active memories that still have their automatic domains.

        An archived memory keeps its change, because a restore can make it active again.
        """
        return self.db.execute(
            """SELECT count(*) FROM automatic_domain_changes c
            JOIN memories m ON m.id=c.memory AND m.scopes=c.applied
            WHERE m.status='active'"""
        ).fetchone()[0]

    def undo_domain_change(self, memory: int) -> None:
        """Restore the domains that an automatic judge check replaced.

        A domain that left the catalog cannot return, so the memory gets the other ones.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            change = self.automatic_domain_changes().get(memory)
            if change is None:
                raise ValueError("The domains of this memory changed again.")
            previous = [
                key
                for key in change["previous"]
                if key in self.nodes or key in FALLBACK_SCOPES
            ]
            self._edit_record(memory, "scope", "", scopes=previous or ["unknown"])
            self.db.execute(
                "DELETE FROM automatic_domain_changes WHERE memory=?", (memory,)
            )

    def _check_hint(self, memory: int, evidence: str) -> str | None:
        """Ask for a check when the evidence names a test file and the memory has none.

        A memory without a check needs a typed proof, and no recheck covers it.
        """
        tests = [p for p in named_test_files(evidence) if (self.root / p).is_file()]
        has_check = self.db.execute(
            "SELECT 1 FROM proposed_checks WHERE memory=?", (memory,)
        ).fetchone()
        if not tests or has_check:
            return None
        return (
            f"The evidence names {', '.join(tests)}. Submit the same text again "
            "with a check that runs the test that proves the claim."
        )

    def keep_domain_change(self, memory: int) -> None:
        """Keep the domains that an automatic judge check saved, and drop its Undo."""
        with self.db:
            self.db.execute(
                "DELETE FROM automatic_domain_changes WHERE memory=?", (memory,)
            )

    def _reclaim_catalog_check(self, version: str) -> list[int]:
        """Claim again the picked memories that the judge did not finish, once the claim is old.

        A finished memory has a domain review of the current catalog, or its flag is gone.
        """
        equivalent = self.equivalent_catalog_versions()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            (claimed_at,) = self.db.execute(
                "SELECT judged FROM catalog_checks WHERE judged_version=?", (version,)
            ).fetchone()
            if time.time() - claimed_at < CATALOG_CLAIM_SECONDS:
                return []
            claims = {
                row[0]
                for row in self.db.execute(
                    "SELECT memory FROM catalog_check_claims WHERE judged_version=?",
                    (version,),
                )
            }
            ids = self._still_outdated(sorted(claims), equivalent)
            if ids:
                self.db.execute(
                    "UPDATE catalog_checks SET judged=? WHERE judged_version=?",
                    (time.time(), version),
                )
        return ids

    def _still_outdated(self, ids: list[int], equivalent: set[str]) -> list[int]:
        """Keep the memories that still wait for a check of the current catalog, in order."""
        if not ids:
            return []
        waiting = {
            row["id"]
            for row in self.db.execute(
                OUTDATED_CANDIDATES + " AND m.id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            )
            if row["catalog_version"] not in equivalent
            and row["reviewed"] not in equivalent
        }
        return [memory for memory in ids if memory in waiting]

    def settle_catalog_change(self) -> tuple[list[int], int, bool]:
        """Clear the catalog flag of each memory that a catalog change cannot affect.

        The domains are embedded, so call it outside a write transaction.
        Return the affected memories, the nearest first, the number of cleared flags,
        and whether every memory was decided.
        """
        equivalent = self.equivalent_catalog_versions()
        # A review of the current catalog waits for the user. A review of an earlier one is stale.
        outdated = [
            row
            for row in self.db.execute(OUTDATED_CANDIDATES)
            if row["catalog_version"] not in equivalent
            and row["reviewed"] not in equivalent
        ]
        if not outdated:
            return [], 0, True
        memories = self._outdated_memories(outdated)
        keys = sorted({key for memory in memories for key in memory.widened})
        ranked, unaffected, complete = rank_affected_memories(
            memories, self._domain_similarity(keys), vector_min_similarity()
        )

        # A memory can change or leave while the domains are embedded. Its decision then waits.
        decided = {row["id"]: _settled_state(row) for row in outdated}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            unchanged = {
                row["id"]
                for row in self.db.execute(OUTDATED_CANDIDATES)
                if row["id"] in decided and decided[row["id"]] == _settled_state(row)
            }
            current = [memory for memory in unaffected if memory in unchanged]
            for memory in current:
                self._stamp_record_scopes(memory)
        affected = [memory for memory in ranked if memory in unchanged]
        complete = complete and len(unchanged) == len(decided)
        return affected, len(current), complete

    def _outdated_memories(self, rows: list[sqlite3.Row]) -> list[OutdatedMemory]:
        """Compare the earlier catalog of each memory with the current catalog."""
        earlier = self._earlier_catalogs({row["catalog_version"] for row in rows})
        changed = {
            version: tuple(
                changed_domains(nodes, self.nodes)
                + [key for key in nodes if key not in self.nodes]
            )
            for version, nodes in earlier.items()
        }
        widened = {
            version: tuple(widened_domains(nodes, self.nodes))
            for version, nodes in earlier.items()
        }
        return [
            OutdatedMemory(
                id=row["id"],
                scopes=frozenset(json.loads(row["scopes"])),
                changed=changed.get(row["catalog_version"]),
                widened=widened.get(row["catalog_version"], ()),
                embedded=row["vector"] is not None,
            )
            for row in rows
        ]

    def _earlier_catalogs(self, versions: set[str]) -> dict[str, dict[str, Any]]:
        """Read the domains of earlier catalog versions from the store, then from Git."""
        found = {
            version: json.loads(nodes)
            for version, nodes in self.db.execute(
                """SELECT catalog_version,nodes FROM catalog_nodes
                WHERE catalog_version IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(versions - {None})),),
            )
        }
        if versions - {None} - found.keys():
            for nodes in committed_catalogs(self.root):
                found.setdefault(catalog_version(nodes), nodes)
        return found

    def _domain_similarity(
        self, keys: list[str]
    ) -> dict[tuple[str, int], float] | None:
        """Return the similarity of each domain to every memory vector, or None without a worker."""
        similarity: dict[tuple[str, int], float] = {}
        for start in range(0, len(keys), EMBED_BATCH):
            batch = keys[start : start + EMBED_BATCH]
            vectors = embed([domain_text(self.nodes[key]) for key in batch])
            if vectors is None:
                return None
            for key, vector in zip(batch, vectors):
                # A full scan has no neighbor limit, so no memory far down the list is missed.
                for memory, distance in self.db.execute(
                    "SELECT memory,vec_distance_cosine(embedding,?) FROM vectors",
                    (pack(vector),),
                ):
                    similarity[key, memory] = 1 - distance
        return similarity

    def save_record_domain_review(
        self,
        memory: int,
        checked_version: str,
        suggestions: list[DomainSuggestion] | None,
        error: str | None = None,
        *,
        read_scopes: str | None = None,
    ) -> DomainReview:
        """Keep a judge domain check of a record until the user decides on it.

        A failure or a difference stays. When the judge agrees, nothing waits for
        the user, and the scopes count as set for the current catalog, if the judge
        would read it like the checked catalog. read_scopes has the scopes that the judge
        read. Raise RecordChanged when the record has others now.
        """
        if (suggestions is None) == (error is None):
            raise ValueError("Supply domain suggestions or the judge error.")
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT scopes FROM memories WHERE id=?", (memory,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Record {memory} does not exist.")
            if read_scopes is not None and row["scopes"] != read_scopes:
                raise RecordChanged(
                    "The domains of this memory changed during the check. Check it again."
                )
            review = DomainReview(
                status="failed", suggestions=suggestions or [], error=error, checked=now
            )
            # A failed run returns its error, but keeps a difference of the current catalog
            # that waits for the user, such as one that another run saved meanwhile.
            if error is not None and self._waiting_domain_difference(memory):
                return review
            if suggestions is not None:
                review["status"] = domain_review_status(
                    json.loads(row["scopes"]),
                    [suggestion["id"] for suggestion in suggestions],
                )
            if review["status"] != "agrees":
                self.db.execute(
                    """INSERT OR REPLACE INTO record_domain_reviews
                    (memory,status,suggestions,error,catalog_version,checked)
                    VALUES (?,?,?,?,?,?)""",
                    (
                        memory,
                        review["status"],
                        json.dumps(review["suggestions"], ensure_ascii=False),
                        error,
                        checked_version,
                        now,
                    ),
                )
                return review
            self.db.execute(
                "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
            )
            if checked_version in self.equivalent_catalog_versions():
                self._stamp_record_scopes(memory)
        return review

    def _waiting_domain_difference(self, memory: int) -> bool:
        """Tell whether a judge difference of the current catalog waits for the user."""
        row = self.db.execute(
            """SELECT catalog_version FROM record_domain_reviews
            WHERE memory=? AND status='differs'""",
            (memory,),
        ).fetchone()
        return row is not None and row[0] in self.equivalent_catalog_versions()

    def keep_record_scopes(self, memory: int) -> None:
        """Keep the scopes of a record for the current catalog, and drop its judge check."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM memories WHERE id=?", (memory,)
            ).fetchone():
                raise ValueError(f"Record {memory} does not exist.")
            self._stamp_record_scopes(memory)
            self.db.execute(
                "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
            )

    def records(self) -> list[dict]:
        """Return each record like inspect, oldest first.

        Each record also has the check that verified it, and the number of lookups that
        delivered it. A candidate also has the review that a judge proposed for it, or None.
        """
        records = []
        current_head = self.head()
        proposals = {
            row[0] for row in self.db.execute("SELECT memory FROM source_proposals")
        }
        check_reviews = set(self.open_check_reviews())
        equivalent = self.equivalent_catalog_versions()
        source_lines = self.all_source_lines()
        automatic = self.automatic_domain_changes()
        for row in self.db.execute(
            # One pass on the events counts the deliveries of all records.
            f"""WITH delivered AS (SELECT j.value AS memory, count(*) AS n, max(e.seq) AS last_recall
            FROM events e, json_each(e.records) j GROUP BY j.value),
            activity AS (SELECT memory,max(seq) AS last_update,
            max(CASE WHEN action IN ('verified','check saved','check passed') THEN seq END) AS last_verified,
            max(CASE WHEN action IN ({CHECK_RUN_ACTIONS}) THEN seq END) AS last_check
            FROM memory_activity GROUP BY memory)
            SELECT m.*, n.note AS user_note, x.proposed AS proposed_example, x.verified AS example,
            c.command AS proposed_check, k.command AS saved_check,
            k.revision AS saved_check_revision, s.catalog_version AS scope_catalog,
            dr.status AS review_status, dr.suggestions AS review_suggestions,
            dr.error AS review_error, dr.checked AS review_checked,
            dr.catalog_version AS review_catalog,
            coalesce(d.n, 0) AS deliveries,d.last_recall,ld.created AS last_recalled,a.last_update,a.last_verified,
            coalesce(last.action='check failed',0) AS check_failed,coalesce(a.last_check,0) AS last_check,
            e.exit_code AS check_exit_code,e.output AS check_output,
            cv.verdict AS verdict_name,cv.reason AS verdict_reason,
            cv.command AS verdict_command,cv.checked AS verdict_checked,
            EXISTS(SELECT 1 FROM team_heads th WHERE th.memory=m.id AND th.digest IS NOT NULL) AS shared
            FROM memories m
            LEFT JOIN activity a ON a.memory=m.id
            LEFT JOIN memory_activity last ON last.seq=a.last_check
            LEFT JOIN check_failures e ON e.seq=a.last_check
            LEFT JOIN check_verdicts cv ON cv.seq=a.last_check
            LEFT JOIN record_scope_catalogs s ON s.memory=m.id
            LEFT JOIN record_domain_reviews dr ON dr.memory=m.id
            LEFT JOIN recall_notes n ON n.memory=m.id
            LEFT JOIN examples x ON x.memory=m.id
            LEFT JOIN proposed_checks c ON c.memory=m.id
            LEFT JOIN checks k ON k.memory=m.id
            LEFT JOIN delivered d ON d.memory=m.id
            LEFT JOIN lookup_dates ld ON ld.lookup=d.last_recall ORDER BY m.id"""
        ):
            record = dict(row)
            # The domains that an automatic judge check replaced, while Undo can restore them.
            record["automatic_domains"] = automatic.get(record["id"])
            _decode_proposed_check(record)
            if record["saved_check"]:
                record["saved_check"] = json.loads(record["saved_check"])
            # A record whose scopes have no catalog version counts as changed.
            record["scopes_catalog_changed"] = (
                record.pop("scope_catalog") not in equivalent
            )
            # A judge domain check that waits for the user. A check of a different catalog is left out.
            review = {key: record.pop(f"review_{key}") for key in REVIEW_COLUMNS}
            record["domain_review"] = (
                DomainReview(
                    status=review["status"],
                    suggestions=json.loads(review["suggestions"]),
                    error=review["error"],
                    checked=review["checked"],
                )
                if review["catalog"] in equivalent
                else None
            )
            record["missing_domains"] = missing_domains(
                self.nodes, json.loads(record["scopes"])
            )
            record["record_version"] = _record_version(record)
            record["auto_approved"] = is_automatic_approval(
                record["status"], record["proof"]
            )
            _with_source_lines(record, source_lines.get(record["id"], []))
            # A later proof finishes the review of a failed check. Agents still receive the warning.
            last_check = record.pop("last_check")
            record["check_reviewed"] = bool(
                record["check_failed"] and (record["last_verified"] or 0) > last_check
            )
            verdict = {key: record.pop(f"verdict_{key}") for key in VERDICT_COLUMNS}
            record["check_verdict"] = (
                CheckVerdict(
                    verdict=verdict["name"],
                    reason=verdict["reason"],
                    command=json.loads(verdict["command"] or "null"),
                    checked=verdict["checked"],
                )
                if verdict["name"]
                else None
            )
            record["check_review_open"] = record["id"] in check_reviews
            # A saved check replaces the failure, so the saved command is the failed command.
            record["check_outdated"] = bool(
                record["check_failed"]
                and record["saved_check"]
                and record["check_exit_code"] is not None
                and is_check_out_of_date(
                    record["saved_check"], record["check_exit_code"]
                )
            )
            if (
                record["id"] in proposals
                and record["source_removed"]
                and record["status"] == "active"
            ):
                proposal = self.source_proposal(
                    current_head, self.source_snapshot(record["id"])
                )
                record["investigation_open"] = unfinished(proposal) is not None
                record["proposal_ready"] = bool(
                    proposal and not record["investigation_open"]
                )
                if not proposal:
                    record["earlier_investigation"] = self.earlier_investigation(
                        record["id"]
                    )
            if record["status"] == "candidate":
                record = self._include_candidate_review(record, current_head)
            else:
                self._suggest_missing_domains(record)
                record["chat"] = (
                    self.task_chat(record["task"]) if record["task"] else None
                )
                record["review_history"] = self.record_review_history(record["id"])
            records.append(record)

        return records

    def candidates(self) -> list[dict]:
        """Return the records that wait for review, oldest first.

        Each record also has the review that a judge proposed for it, or None.
        """
        ids = [
            row[0]
            for row in self.db.execute(
                "SELECT id FROM memories WHERE status='candidate' ORDER BY id"
            )
        ]
        current_head = self.head()
        # Compare the lines of all candidates in one Git process.
        source_lines = self.all_source_lines(ids)
        return [
            self._include_candidate_review(
                _with_source_lines(self.inspect(memory), source_lines.get(memory, [])),
                current_head,
            )
            for memory in ids
        ]

    def read_record_review(self, memory: int) -> dict[str, Any] | None:
        """Return the record, its preview, and any pending review for one ID."""
        record = self._find_record(memory)
        if record is None:
            return None
        record["preview"] = record_preview(record["text"])
        _with_source_lines(record, self.source_lines(memory))
        if record["status"] == "candidate":
            return self._include_candidate_review(record, self.head())
        if record["status"] == "active":
            record["related"] = self.related_memories(memory, record["text"])
        return record

    def _include_candidate_review(
        self, record: dict[str, Any], current_head: str
    ) -> dict[str, Any]:
        """Include the current recommendation and review history of a candidate."""
        memory = record["id"]
        self._suggest_missing_domains(record)
        record["missing_domains"] = missing_domains(
            self.nodes, json.loads(record["scopes"])
        )
        if "saved_check" not in record:
            # A restored candidate keeps the check that verified it.
            saved = self.db.execute(
                "SELECT command FROM checks WHERE memory=?", (memory,)
            ).fetchone()
            record["saved_check"] = json.loads(saved["command"]) if saved else None
        proposal = self.db.execute(
            "SELECT * FROM proposed_reviews WHERE memory=?", (memory,)
        ).fetchone()
        review = {
            **record,
            "proposed_review": self._proposed_review(proposal, record, current_head)
            if proposal
            else None,
            "review_history": self.record_review_history(memory),
            "possible_duplicate": self.read_possible_duplicate(memory),
            "related": self.related_memories(memory, record["text"]),
            "newer_claim": self.read_newer_claim(memory),
            "replaces": self.read_replacements(memory),
            "held_by": self.held_drafts().get(memory),
            "automatic_check": self.read_automatic_check(memory),
            "task_title": self.task_title(record["task"]) if record["task"] else None,
            "chat": self.task_chat(record["task"]) if record["task"] else None,
        }
        # The page adds each conflict with a memory that the user does not retire.
        review["approval_needs_proof"] = approval_needs_proof(
            review, [item["id"] for item in review["replaces"]]
        )
        return review

    def read_replacements(self, memory: int) -> list[ProposedReplacement]:
        """Return the memories that a candidate proposes to retire when the user approves it."""
        rows = self.db.execute(
            """SELECT r.replaced,r.reason,r.record_version FROM record_replacements r
            JOIN memories m ON m.id=r.memory JOIN memories o ON o.id=r.replaced
            WHERE r.memory=? AND m.status='candidate' AND o.status IN ('active','candidate')
            ORDER BY r.replaced""",
            (memory,),
        ).fetchall()
        replacements = []
        for row in rows:
            record = self.inspect(row["replaced"])
            replacements.append(
                ProposedReplacement(
                    id=record["id"],
                    text=record["text"],
                    status=record["status"],
                    reason=row["reason"],
                    record_version=record["record_version"],
                    changed=record["record_version"] != row["record_version"],
                )
            )
        return replacements

    def read_automatic_check(self, memory: int) -> AutomaticCheck | None:
        """Return the automatic run of the proposed check, or None before the run."""
        row = self.db.execute(
            "SELECT exit_code,output FROM automatic_checks WHERE memory=?", (memory,)
        ).fetchone()
        if row is None:
            return None
        return AutomaticCheck(exit_code=row["exit_code"], output=row["output"])

    def held_drafts(self) -> dict[int, int]:
        """Return each candidate that waits behind a newer draft, and that draft."""
        return dict(self.db.execute(HELD_DRAFTS).fetchall())

    def _propose_replacements(
        self, memory: int, replacements: list[Replacement]
    ) -> None:
        """Save the proposals inside the caller's transaction. The old memories stay unchanged."""
        for item in replacements:
            old = self.inspect(item["memory"])
            if old["id"] == memory or old["status"] not in ("active", "candidate"):
                raise ValueError(
                    f"Memory {old['id']} is not another active memory or candidate, "
                    "so do not list it in replaces."
                )
            # An identical retry keeps the version, so a changed memory stays marked.
            self.db.execute(
                """INSERT INTO record_replacements(memory,replaced,reason,record_version)
                VALUES(?,?,?,?) ON CONFLICT(memory,replaced) DO UPDATE
                SET reason=excluded.reason,record_version=excluded.record_version
                WHERE excluded.reason<>record_replacements.reason""",
                (memory, old["id"], item["reason"], old["record_version"]),
            )
            if old["status"] == "candidate":
                # The new draft takes over what the old draft proposed to replace.
                self.db.execute(
                    """INSERT OR IGNORE INTO record_replacements(memory,replaced,reason,record_version)
                    SELECT ?,replaced,reason,record_version FROM record_replacements
                    WHERE memory=? AND replaced<>?""",
                    (memory, old["id"], memory),
                )

    def read_possible_duplicate(self, memory: int) -> PossibleDuplicate | None:
        """Return the active record that a candidate can repeat, or None."""
        row = self.db.execute(
            """SELECT m.id,m.text,d.similarity FROM record_duplicates d
            JOIN memories m ON m.id=d.duplicate WHERE d.memory=? AND m.status='active'""",
            (memory,),
        ).fetchone()
        if row is None:
            return None
        return PossibleDuplicate(
            id=row["id"], text=row["text"], similarity=row["similarity"]
        )

    def read_newer_claim(self, memory: int) -> NewerClaim | None:
        """Return the latest open claim that can correct this candidate, or None.

        A later claim of the same task with the same subject and the same proposed check
        often corrects the first claim. Only the user decides which claim is correct.
        """
        rows = self.db.execute(
            """SELECT n.id,n.text,m.text AS claim FROM memories m
            JOIN proposed_checks c ON c.memory=m.id
            JOIN memories n ON n.task=m.task AND n.id>m.id AND n.status IN ('candidate','active')
            JOIN proposed_checks d ON d.memory=n.id AND d.command=c.command
            WHERE m.id=? ORDER BY n.id DESC""",
            (memory,),
        )
        for row in rows:
            if shares_subject(row["claim"], row["text"]):
                return NewerClaim(id=row["id"], text=row["text"])
        return None

    def _nearest_active_record(self, text: str) -> tuple[int, float] | None:
        """Return the most similar active record at the duplicate cutoff, and its score.

        The text is embedded, so call it outside a write transaction. A store without
        active vectors or a missing worker gives None.
        """
        if not self.db.execute("SELECT 1 FROM vector_sources LIMIT 1").fetchone():
            return None
        vectors = embed([text])
        if vectors is None:
            return None
        row = self.db.execute(
            """SELECT v.memory,v.distance FROM vectors v JOIN memories m ON m.id=v.memory
            WHERE v.embedding MATCH ? AND v.k=1 AND v.distance <= ?
            AND m.status='active'""",
            (pack(vectors[0]), MAX_COSINE_DISTANCE),
        ).fetchone()
        if row is None:
            return None
        if 1 - row["distance"] < DUPLICATE_MIN_SIMILARITY:
            return None
        return row["memory"], round(1 - row["distance"], 4)

    def _proposed_review(
        self, proposal: sqlite3.Row, record: dict[str, Any], current_head: str
    ) -> ProposedReview:
        version = proposal["record_version"]
        result = ProposedReview(
            accept=bool(proposal["accept"]),
            reason=proposal["reason"],
            evidence=proposal["evidence"],
            record_version=version,
            stale=version is not None and version != record["record_version"],
        )

        if proposal["needs_verification"]:
            result["needs_verification"] = True
        if head := proposal["review_head"]:
            result["review_head"] = head
            if head != current_head:
                result["repository_changed"] = True
                result["stale"] = True
        return result

    def record_review_history(self, memory: int) -> list[dict[str, Any]]:
        return [
            {
                **dict(row),
                "accept": bool(row["accept"]) if row["accept"] is not None else None,
                "record_snapshot": json.loads(row["record_snapshot"])
                if row["record_snapshot"]
                else None,
            }
            for row in self.db.execute(
                "SELECT * FROM record_review_history WHERE memory=? ORDER BY seq",
                (memory,),
            )
        ]

    def _archive_legacy_review(self, memory: int) -> None:
        self.db.execute(
            """INSERT INTO record_review_history(memory,event,accept,evidence,record_version,record_snapshot,reason,needs_verification,review_head)
            SELECT memory,'recommendation',accept,evidence,record_version,record_snapshot,reason,needs_verification,review_head FROM proposed_reviews
            WHERE memory=? AND NOT EXISTS(SELECT 1 FROM record_review_history WHERE memory=? AND event='recommendation')""",
            (memory, memory),
        )

    def has_active_records(self) -> bool:
        """Stop at the first verified memory."""
        return (
            self.db.execute(
                "SELECT 1 FROM memories WHERE status='active' LIMIT 1"
            ).fetchone()
            is not None
        )

    def candidate_count(self) -> int:
        """Count the candidates that need a decision now."""
        return self.one(
            f"""SELECT count(*) AS n FROM memories WHERE status='candidate'
            AND id NOT IN (SELECT id FROM ({HELD_DRAFTS}))"""
        )["n"]

    def record_summaries(self) -> list[dict]:
        """Return the ID, task, claim, status, and domains of each record, oldest first."""
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id,task,text,status,scopes FROM memories ORDER BY id"
            )
        ]

    def _allocate_record_id(self) -> int:
        """Reserve a never-reused ID inside the caller's write transaction."""
        memory = self.db.execute(
            "SELECT max(value,(SELECT coalesce(max(id),0) FROM memories))+1 FROM record_id_sequence WHERE singleton=1"
        ).fetchone()[0]
        self.db.execute(
            "UPDATE record_id_sequence SET value=? WHERE singleton=1", (memory,)
        )
        return int(memory)

    def export_records(self, memories: list[int]) -> list[SharedRecord]:
        """Read the selected active records from one snapshot."""
        records: list[SharedRecord] = []
        with self.db:
            self.db.execute("BEGIN")
            for memory in dict.fromkeys(memories):
                row = self.inspect(memory)
                if row["status"] != "active":
                    raise ValueError(f"Record {memory} is not active.")
                records.append(
                    SharedRecord(
                        text=row["text"],
                        evidence=row["evidence"],
                        kind=row["kind"],
                        scopes=json.loads(row["scopes"]),
                        example=row["example"],
                    )
                )
        return records

    def _check_content(
        self, record: SharedRecord, *, report_missing: bool = True
    ) -> None:
        check_shared_record(record)
        missing = (
            missing_domains(self.nodes, record["scopes"]) if report_missing else []
        )
        if missing:
            raise ValueError(
                f"Add the missing domain IDs to the project catalog first. Missing IDs {json.dumps(missing)}."
            )
        if scope_ids(self.nodes, record["scopes"]) != record["scopes"]:
            raise ValueError("Supply unique scope IDs in sorted order.")

    def _unique_records(
        self, records: list[SharedRecord], *, report_missing: bool
    ) -> dict[str, SharedRecord]:
        unique: dict[str, SharedRecord] = {}
        for line, record in enumerate(records, 1):
            try:
                self._check_content(record, report_missing=report_missing)
            except ValueError as exc:
                raise ValueError(f"Line {line}: {exc}") from exc
            unique[record_digest(record)] = record
        return unique

    def _legacy_match(self, digest: str, record: SharedRecord) -> LegacyMatch:
        receipt = self.db.execute(
            "SELECT memory FROM record_imports WHERE digest=?", (digest,)
        ).fetchone()
        if receipt:
            return LegacyMatch(receipt["memory"], True)
        return LegacyMatch(self._matching_record(record), False)

    def import_records(self, records: list[SharedRecord]) -> ImportResult:
        """Import each new claim as a candidate without a local task."""
        unique = self._unique_records(records, report_missing=False)
        revision = self.head()
        imported = []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for digest, record in unique.items():
                match = self._legacy_match(digest, record)
                if match.has_receipt:
                    continue

                memory = match.memory
                if memory is None:
                    memory = self._insert_shared_candidate(record, revision)
                    imported.append(memory)
                # Record exact local matches too. A retry must respect later edits and rejections.
                self.db.execute(
                    "INSERT INTO record_imports(digest,memory) VALUES(?,?)",
                    (digest, memory),
                )
        return ImportResult(imported=imported, skipped=len(records) - len(imported))

    def _matching_record(self, record: SharedRecord) -> int | None:
        row = self.db.execute(
            """SELECT m.id FROM memories m LEFT JOIN examples x ON x.memory=m.id
            WHERE m.text=? AND m.evidence=? AND m.kind=? AND m.scopes=?
            AND CASE WHEN m.status='candidate' OR (m.status='forgotten' AND m.previous='candidate')
                THEN x.proposed ELSE x.verified END IS ?
            ORDER BY m.id LIMIT 1""",
            (
                record["text"],
                record["evidence"],
                record["kind"],
                json.dumps(record["scopes"]),
                record["example"],
            ),
        ).fetchone()
        return row["id"] if row else None

    def _insert_shared_candidate(
        self, record: SharedRecord, revision: str, task: str | None = None
    ) -> int:
        memory = self._allocate_record_id()
        self.db.execute(
            """INSERT INTO memories(id,task,text,evidence,revision,scopes,kind)
            VALUES(?,?,?,?,?,?,?)""",
            (
                memory,
                task,
                record["text"],
                record["evidence"],
                revision,
                json.dumps(record["scopes"]),
                record["kind"],
            ),
        )
        self._index_candidate(memory, record["text"], record["example"])
        return memory

    def _index_candidate(self, memory: int, text: str, example: str | None) -> None:
        self.db.execute("INSERT INTO search(rowid,text) VALUES(?,?)", (memory, text))
        self._stamp_record_scopes(memory)
        if example is not None:
            self.db.execute(
                "INSERT INTO examples(memory,proposed) VALUES(?,?)",
                (memory, example.strip()),
            )

    def submit_setup_fact(self, text: str, evidence: str) -> int:
        """Resume a pending setup fact when the user repeats both inputs."""
        check_submission(text, evidence, "fact", None)
        # The unique task and claim pair also protects overlapping wizard sessions.
        inputs = json.dumps([text.strip(), evidence]).encode()
        task = "init-" + hashlib.sha256(inputs).hexdigest()
        self.start(task, text)
        record = self.submit(task, text, evidence)
        if record["status"] != "candidate":
            raise ValueError(
                f"Memory {record['id']} already has status {record['status']}. "
                "Inspect it with memc ui."
            )
        return int(record["id"])

    def _confirm_push_candidate(
        self,
        memory: int,
        kind: str,
        evidence: str,
        example: str | None,
        scopes: list[str] | None,
    ) -> None:
        """Count a matching submission without changing the original proposal."""
        automatic = self.db.execute(
            """SELECT m.kind,m.evidence,m.scopes,x.proposed FROM push_candidates p
            JOIN memories m ON m.id=p.memory LEFT JOIN examples x ON x.memory=m.id
            WHERE p.memory=? AND NOT EXISTS
            (SELECT 1 FROM confirmed_submissions WHERE memory=p.memory)""",
            (memory,),
        ).fetchone()
        if not automatic:
            return

        conflicts = (
            automatic["kind"] != kind
            or automatic["evidence"] != evidence
            or automatic["proposed"] != (example.strip() if example else None)
            or (scopes is not None and json.loads(automatic["scopes"]) != scopes)
        )
        if conflicts:
            raise ValueError(
                f"Your submission differs from automatic memory {memory}. Review the existing memory first."
            )
        self.db.execute(
            "INSERT INTO confirmed_submissions(memory) VALUES(?)", (memory,)
        )

    def _submission_scopes(
        self, task: str, text: str, example: str | None, scopes: list[str] | None
    ) -> list[str]:
        """Return the supplied domains, or those of the task or the claim without them."""
        if scopes is None:
            # A record without scopes takes the domains of the task, so label it first.
            self.label_from_changes(task)
        # This read also refuses an unknown task.
        labels = json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )
        if scopes is not None:
            return foreground(self.nodes, scope_ids(self.nodes, scopes))

        # Another worktree can have a catalog with more domains than this one.
        missing = missing_domains(self.nodes, labels["scopes"])
        inherited = [scope for scope in labels["scopes"] if scope not in missing]
        ids = foreground(self.nodes, scope_ids(self.nodes, inherited))
        if ids == ["unknown"] and labels.get("scope_source") != "explicit_tag":
            return foreground(self.nodes, self._claim_domains(text, example))
        return ids

    def submit(
        self,
        task: str,
        text: str,
        evidence: str,
        scopes: list[str] | None = None,
        kind: str = "fact",
        example: str | None = None,
        check: list[str] | None = None,
        source: str | None = None,
        part: int | None = None,
        *,
        applies_when: str | None = None,
        exceptions: str | None = None,
        rationale: str | None = None,
        source_lines: list[dict[str, str]] | None = None,
        replaces: list[dict[str, int | str]] | None = None,
    ) -> dict[str, Any]:
        """Record a candidate. A proposed check is stored, and this method never runs it.

        The source lines are the lines of the project that the claim depends on. When a
        commit removes one, the review shows it.

        The memories in replaces stay unchanged until the approval of the candidate.

        A record with a source is one part of a longer document, for example a past
        conversation. A lookup that delivers one part then delivers the other parts too.
        """
        if applies_when or exceptions or rationale:
            check_submission(text, evidence, kind, example)
            text, evidence = compose_claim(
                text, evidence, applies_when, exceptions, rationale
            )
        check_submission(text, evidence, kind, example)
        check_source(source, part)

        command = checked_command(check) if check is not None else None
        if command is not None:
            self._check_portable_command(command)
        lines = self.existing_source_lines(source_lines or [])
        replacements = checked_replacements(replaces or [])
        unnamed = set(prose_replacements(text)) - {r["memory"] for r in replacements}
        if unnamed:
            # Approval retires only the memories in replaces. The others would stay active.
            raise ValueError(
                f"The text says that it replaces memory {', '.join(map(str, sorted(unnamed)))}. "
                "List each one in replaces with a reason, and remove the ID from the text."
            )
        ids = self._submission_scopes(task, text, example, scopes)
        revision = self.head()
        # The claim alone is compared, so a retry with another example scores the same.
        duplicate = self._nearest_active_record(text.strip())

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            allocated = self._allocate_record_id()
            cur = self.db.execute(
                """INSERT OR IGNORE INTO memories(id,task,text,evidence,revision,scopes,kind)
               VALUES(?,?,?,?,?,?,?)""",
                (
                    allocated,
                    task,
                    text.strip(),
                    evidence,
                    revision,
                    json.dumps(ids),
                    kind,
                ),
            )
            if cur.rowcount:
                self._index_candidate(allocated, text.strip(), example)

            row = self.one(
                "SELECT id,status FROM memories WHERE task=? AND text=? AND is_revision=0",
                (task, text.strip()),
            )
            if not cur.rowcount:
                self._confirm_push_candidate(
                    row["id"],
                    kind,
                    evidence,
                    example,
                    ids if scopes is not None else None,
                )
            if duplicate is not None and row["status"] == "candidate":
                # A retry after a worker outage adds the match. It keeps a stored match.
                # The matched record can stop being active after the lookup.
                self.db.execute(
                    """INSERT OR IGNORE INTO record_duplicates(memory,duplicate,similarity)
                    SELECT ?,id,? FROM memories WHERE id=? AND status='active'""",
                    (row["id"], duplicate[1], duplicate[0]),
                )
            if source is not None:
                # A retry keeps the source that the first call stored.
                self.db.execute(
                    "INSERT OR IGNORE INTO record_sources(memory,source,part) VALUES(?,?,?)",
                    (row["id"], source.strip(), part),
                )
            if (
                row["status"] == "candidate"
                and not self.db.execute(
                    "SELECT 1 FROM record_source_lines WHERE memory=?", (row["id"],)
                ).fetchone()
            ):
                # A retry can add the lines that the first call left out.
                self._insert_source_lines(
                    row["id"],
                    [SavedLine(x["path"], x["line"], revision) for x in lines],
                )
            if command is not None and row["status"] == "candidate":
                # A retry can add a check that the first call left out. It keeps an
                # existing check, and the reply shows the check that the store holds.
                self.db.execute(
                    "INSERT OR IGNORE INTO proposed_checks(memory,command) VALUES(?,?)",
                    (row["id"], json.dumps(command)),
                )

            if replacements:
                if row["status"] != "candidate":
                    raise ValueError(f"Memory {row['id']} is no longer a candidate.")
                self._propose_replacements(row["id"], replacements)
                row["replaces"] = [
                    item["id"] for item in self.read_replacements(row["id"])
                ]

            if command is not None:
                stored = self.db.execute(
                    "SELECT command FROM proposed_checks WHERE memory=?", (row["id"],)
                ).fetchone()
                row["proposed_check"] = stored[0] if stored else None
                _decode_proposed_check(row)
            hint = self._check_hint(row["id"], evidence)
            if hint and row["status"] == "candidate":
                row["check_hint"] = hint
            # The reply shows the match that the store holds.
            possible = self.read_possible_duplicate(row["id"])
            if possible is not None:
                row["possible_duplicate"] = possible
            return row

    def create_record_revision(
        self, memory: int, improvement: RecordImprovement, *, expected_version: str
    ) -> dict[str, Any]:
        """Create a linked candidate while leaving its verified source unchanged."""
        if not isinstance(expected_version, str) or not expected_version:
            raise ValueError("Supply the assessed record version.")
        if set(improvement) != {"text", "evidence", "example", "check"}:
            raise ValueError("Supply all record improvement fields.")
        text, evidence, example = (
            improvement["text"],
            improvement["evidence"],
            improvement["example"],
        )
        if (
            not isinstance(text, str)
            or not isinstance(evidence, str)
            or (example is not None and not isinstance(example, str))
        ):
            raise ValueError(
                "Supply text for the claim, evidence, and optional example."
            )
        command = (
            checked_command(improvement["check"])
            if improvement["check"] is not None
            else None
        )
        revision = self.head()
        sources = self._saved_lines(memory)
        states = (
            {state for state, _ in source_line_states(self.root, revision, sources)}
            if sources
            else set()
        )
        if "unknown" in states:
            raise RecordChangedError(
                "Git could not compare the source lines. Retry after checking the repository."
            )
        if "removed" in states:
            raise RecordChangedError(
                "The source lines need review. Select Verify against code before proposing a revision."
            )
        with self.db:
            self._begin_at_head(revision)
            if sources != self._saved_lines(memory):
                raise RecordChangedError(LINES_CHANGED)
            return self._create_revision(
                memory,
                expected_version,
                revision,
                text,
                evidence,
                example,
                command,
                sources,
            )

    def _create_revision(
        self,
        memory: int,
        expected_version: str,
        revision: str,
        text: str,
        evidence: str,
        example: str | None,
        command: list[str] | None,
        sources: list[SavedLine],
        *,
        require_new: bool = False,
    ) -> dict[str, Any]:
        original = self.inspect(memory)
        if original["status"] != "active":
            raise ValueError(f"Record {memory} is not active.")
        if original["record_version"] != expected_version:
            raise RecordChangedError(
                "The original record changed. Generate a new revision proposal."
            )
        check_submission(text, evidence, original["kind"], example)
        for row in self.db.execute(
            """SELECT id FROM memories WHERE revision_of=? AND revision_source_version=?
            AND status='candidate' AND text=? AND evidence=? AND kind=? AND scopes=?""",
            (
                memory,
                expected_version,
                text.strip(),
                evidence,
                original["kind"],
                original["scopes"],
            ),
        ):
            draft = self.inspect(row["id"])
            if (
                draft["proposed_example"]
                == (example.strip() if example is not None else None)
                and draft["proposed_check"] == command
            ):
                if require_new:
                    raise RecordChangedError(
                        "A matching revision exists outside this review. Review it separately."
                    )
                return draft
        inserted = self.db.execute(
            """INSERT INTO memories(id,task,text,evidence,revision,scopes,kind,pinned,revision_of,revision_source_version,is_revision)
            VALUES(?,?,?,?,?,?,?,?,?,?,1)""",
            (
                self._allocate_record_id(),
                original["task"],
                text.strip(),
                evidence,
                revision,
                original["scopes"],
                original["kind"],
                original["pinned"],
                memory,
                expected_version,
            ),
        )
        candidate = inserted.lastrowid
        assert candidate is not None
        self._index_candidate(candidate, text.strip(), example)
        if command is not None:
            self.db.execute(
                "INSERT INTO proposed_checks(memory,command) VALUES(?,?)",
                (candidate, json.dumps(command)),
            )
        self.db.execute(
            "INSERT INTO record_sources(memory,source,part) SELECT ?,source,part FROM record_sources WHERE memory=?",
            (candidate, memory),
        )
        self._insert_source_lines(candidate, sources)
        return self.inspect(candidate)

    def apply_record_improvement(
        self, memory: int, improvement: RecordImprovement, *, expected_version: str
    ) -> dict[str, Any]:
        """Apply reviewed edits to a candidate without verifying or activating it."""
        if not isinstance(expected_version, str) or not expected_version:
            raise ValueError("Supply the assessed record version.")
        if set(improvement) != {"text", "evidence", "example", "check"}:
            raise ValueError("Supply all record improvement fields.")
        text, evidence, example = (
            improvement["text"],
            improvement["evidence"],
            improvement["example"],
        )
        if (
            not isinstance(text, str)
            or not isinstance(evidence, str)
            or (example is not None and not isinstance(example, str))
        ):
            raise ValueError(
                "Supply text for the claim, evidence, and optional example."
            )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if record["status"] != "candidate":
                raise RecordChangedError(f"Record {memory} is not a candidate.")
            if record["record_version"] != expected_version:
                raise RecordChangedError(
                    "The record changed. Reload it before you apply changes."
                )
            check_submission(text, evidence, record["kind"], example)
            command = improvement["check"]
            if command is not None and command != record["proposed_check"]:
                command = checked_command(command)
            if text.strip() != record["text"]:
                # The match scored the old claim.
                self.db.execute(
                    "DELETE FROM record_duplicates WHERE memory=?", (memory,)
                )
            try:
                self.db.execute(
                    "UPDATE memories SET text=?,evidence=?,proof=NULL WHERE id=?",
                    (text.strip(), evidence, memory),
                )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
                raise ValueError(
                    "Another record from this task already has this claim."
                ) from exc
            if example is None:
                self.db.execute("DELETE FROM examples WHERE memory=?", (memory,))
            else:
                self.db.execute(
                    """INSERT INTO examples(memory,proposed) VALUES(?,?)
                    ON CONFLICT(memory) DO UPDATE SET proposed=excluded.proposed,verified=NULL""",
                    (memory, example.strip()),
                )
            if command is None:
                self.db.execute("DELETE FROM proposed_checks WHERE memory=?", (memory,))
            else:
                self.db.execute(
                    """INSERT INTO proposed_checks(memory,command) VALUES(?,?)
                    ON CONFLICT(memory) DO UPDATE SET command=excluded.command""",
                    (memory, json.dumps(command)),
                )
            self.db.execute("DELETE FROM checks WHERE memory=?", (memory,))
            self.db.execute(
                "UPDATE search SET text=? WHERE rowid=?", (text.strip(), memory)
            )
            return self.inspect(memory)

    def _advance_team_head(self, memory: int, superseded: list[int]) -> None:
        """Continue the shared lineage only after local verification."""
        pending = self.db.execute(
            "SELECT * FROM team_events WHERE memory=? AND action='candidate' ORDER BY seq DESC LIMIT 1",
            (memory,),
        ).fetchone()
        if pending:
            current = self.db.execute(
                "SELECT memory FROM team_heads WHERE lineage=?", (pending["lineage"],)
            ).fetchone()
            if (
                current
                and current["memory"] not in superseded
                and self.inspect(current["memory"])["status"] == "active"
            ):
                raise RecordChangedError(
                    "A different revision is active. Review the team file again."
                )
            self.db.execute(
                """INSERT INTO team_heads(lineage,memory,revision,parent,digest,local_digest)
                VALUES(?,?,?,?,?,?) ON CONFLICT(lineage) DO UPDATE SET memory=excluded.memory,
                revision=excluded.revision,parent=excluded.parent,digest=excluded.digest,local_digest=excluded.local_digest""",
                (
                    pending["lineage"],
                    memory,
                    pending["revision"],
                    pending["parent"],
                    pending["digest"],
                    pending["digest"],
                ),
            )
            self.db.execute(
                "UPDATE team_events SET action='verified' WHERE seq=?",
                (pending["seq"],),
            )
            return
        for old in superseded:
            self.db.execute(
                "UPDATE team_heads SET memory=? WHERE memory=? AND NOT EXISTS (SELECT 1 FROM team_heads WHERE memory=?)",
                (memory, old, memory),
            )

    def _retire_record(self, memory: int, contradicted: bool) -> None:
        if contradicted:
            self.db.execute(
                "UPDATE memories SET status='contradicted' WHERE id=?", (memory,)
            )
        else:
            self.db.execute(
                "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                (memory,),
            )
        self._drop_vector(memory)

    def edit(
        self,
        memory: int,
        operation: str,
        proof: str = "",
        replaces: int | None = None,
        scopes: list[str] | None = None,
        example: str | None = None,
        expect: str | None = None,
        expected_version: str | None = None,
        *,
        review_revision_sources: bool = False,
        retire: Mapping[int, str] | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """Change a record. With expect, refuse when another process changed its status.

        With verify, retire holds the proposed replacements that the user confirmed, and
        the version of each one that the user saw. guard can refuse the change with an
        exception, inside the write transaction.
        """
        if retire and operation != "verify":
            raise ValueError("Only a verification can retire replaced memories.")
        if expected_version is not None and (
            not isinstance(expected_version, str) or not expected_version
        ):
            raise ValueError("Supply the assessed record version.")
        indexed = None
        reviewed_head = None
        lines = None
        if operation in ("verify", "restore"):
            # Embed outside the write transaction. The record can only become active here.
            before = self.inspect(memory)
            if (
                review_revision_sources
                and operation == "verify"
                and before["status"] == "candidate"
                and before["revision_of"] is not None
            ):
                lines = self._saved_lines(memory)
                if lines:
                    reviewed_head = self.head()
                    if any(
                        state in ("removed", "unknown")
                        for state, _ in source_line_states(
                            self.root, reviewed_head, lines
                        )
                    ):
                        raise RecordChangedError(
                            "The revision needs a source review. Reload the candidate and inspect the source lines."
                        )
            if example is not None and example.strip():
                before = {**before, "example": example.strip()}
            text = vector_text(before)
            vectors = embed([text])
            indexed = (text, vectors[0]) if vectors else None

        with self.db:
            if reviewed_head is None:
                self.db.execute("BEGIN IMMEDIATE")
            else:
                self._begin_at_head(reviewed_head)
            if lines is not None and lines != self._saved_lines(memory):
                raise RecordChangedError(LINES_CHANGED)
            if guard is not None:
                guard(memory)
            result = self._edit_record(
                memory,
                operation,
                proof,
                replaces,
                scopes,
                example,
                expect,
                expected_version,
                retire or {},
            )
            if operation == "verify":
                # The proof finishes the review of the changed sources.
                self.db.execute(
                    "DELETE FROM source_proposals WHERE memory=?", (memory,)
                )
            if indexed is not None:
                self._put_vector(memory, *indexed)
            return result

    def _edit_record(
        self,
        memory: int,
        operation: str,
        proof: str,
        replaces: int | None = None,
        scopes: list[str] | None = None,
        example: str | None = None,
        expect: str | None = None,
        expected_version: str | None = None,
        retire: Mapping[int, str] | None = None,
    ) -> dict[str, Any]:
        """Apply one edit inside the caller's write transaction."""
        row = self.inspect(memory)
        if expect is not None and (row is None or row["status"] != expect):
            raise ValueError(f"The record is no longer {expect}.")
        if expected_version is not None and row["record_version"] != expected_version:
            raise RecordChangedError(
                "The record changed. Review its current content before deciding."
            )

        if operation == "verify":
            if row["status"] == "candidate" and row["revision_of"] is not None:
                if replaces is not None and replaces != row["revision_of"]:
                    raise ValueError(
                        "A revision can replace only its linked original record."
                    )
                original = self.inspect(row["revision_of"])
                if (
                    original["status"] != "active"
                    or original["record_version"] != row["revision_source_version"]
                ):
                    raise RecordChangedError(
                        "The original record changed. Generate a new revision before verification."
                    )
                replaces = row["revision_of"]
            if example is not None:
                if not usable_example(example):
                    raise ValueError(
                        "Use a verified example of at most 320 characters."
                    )
                self.db.execute(
                    """INSERT INTO examples(memory,verified) VALUES(?,?)
                    ON CONFLICT(memory) DO UPDATE SET verified=excluded.verified""",
                    (memory, example.strip()),
                )
            elif row["kind"] == "rule" and row["example"] is None:
                raise ValueError(
                    "Confirm a concrete example when verifying a business rule."
                )

            if not proof.strip() or row["status"] not in VERIFIABLE_STATUSES:
                raise ValueError("Verification needs evidence and an eligible record.")
            superseded = self._retire_replaced(memory, replaces, retire or {})
            self.db.execute(
                "UPDATE memories SET status='active',proof=? WHERE id=?",
                (proof, memory),
            )
            if row["status"] == "candidate" or superseded:
                self._advance_team_head(memory, superseded)
        elif operation == "scope":
            normalized = foreground(self.nodes, scope_ids(self.nodes, scopes))
            self.db.execute(
                "UPDATE memories SET scopes=? WHERE id=?",
                (json.dumps(normalized), memory),
            )
            self._stamp_record_scopes(memory)
            self.db.execute(
                "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
            )
        elif operation in ("pin", "unpin"):
            self.db.execute(
                "UPDATE memories SET pinned=? WHERE id=?",
                (operation == "pin", memory),
            )
        elif operation == "forget" and row["status"] in VERIFIABLE_STATUSES:
            self._retire_record(memory, False)
        elif operation == "reopen" and is_automatic_approval(
            row["status"], row["proof"]
        ):
            self._reopen_automatic_approval(memory)
        elif operation == "restore" and row["status"] in (
            "forgotten",
            "superseded",
        ):
            restored = self._restored_record_status(row)
            self.db.execute(
                "UPDATE memories SET status=?,previous=NULL WHERE id=?",
                (restored, memory),
            )
            if restored == "candidate" and row["previous"] != "candidate":
                self.db.execute(
                    "UPDATE memories SET revision_of=NULL,revision_source_version=NULL WHERE id=?",
                    (memory,),
                )
        else:
            raise ValueError("Invalid operation for this record.")

        if row["status"] == "candidate" and operation in ("verify", "forget"):
            self._archive_legacy_review(memory)
            self.db.execute(
                """INSERT INTO record_review_history(memory,event,accept,evidence,record_version,record_snapshot)
                VALUES(?,?,?,?,?,?)""",
                (
                    memory,
                    "accepted" if operation == "verify" else "rejected",
                    operation == "verify",
                    proof,
                    row["record_version"],
                    json.dumps(
                        _record_snapshot(row), sort_keys=True, ensure_ascii=False
                    ),
                ),
            )
        return self.inspect(memory)

    def _retire_replaced(
        self, memory: int, replaces: int | None, retire: Mapping[int, str]
    ) -> list[int]:
        """Retire what an approved memory replaces. Return the superseded records."""
        if replaces is not None:
            if retire:
                raise ValueError("Supply a replaced record or proposals, not both.")
            if replaces == memory or self.inspect(replaces)["status"] != "active":
                raise ValueError("Select a different active record to supersede.")
            self._supersede(replaces, memory)
            return [replaces]

        superseded = []
        for item in self._confirmed_replacements(memory, retire):
            if item["status"] == "active":
                self._supersede(item["id"], memory)
                superseded.append(item["id"])
            else:
                self._edit_record(item["id"], "forget", replaced_draft_proof(memory))
        return superseded

    def _reopen_automatic_approval(self, memory: int) -> None:
        """Return a memory to the review queue, with the drafts that its approval retired."""
        if self.db.execute(
            "SELECT 1 FROM team_heads WHERE memory=? AND digest IS NOT NULL", (memory,)
        ).fetchone():
            raise ValueError("The team file contains this memory. Archive it instead.")
        self.db.execute(
            "UPDATE memories SET status='candidate',proof=NULL WHERE id=?", (memory,)
        )
        self._drop_vector(memory)
        self.db.execute(
            """UPDATE memories SET status='candidate',previous=NULL
            WHERE status='forgotten' AND previous='candidate' AND id IN
            (SELECT replaced FROM record_replacements WHERE memory=?)
            AND ?=(SELECT h.evidence FROM record_review_history h
            WHERE h.memory=memories.id ORDER BY h.seq DESC LIMIT 1)""",
            (memory, replaced_draft_proof(memory)),
        )

    def _supersede(self, old: int, memory: int) -> None:
        """Retire an active record in favor of the memory that replaces it."""
        self.db.execute(
            "UPDATE memories SET status='superseded',replaced_by=? WHERE id=?",
            (memory, old),
        )
        self._drop_vector(old)

    def _confirmed_replacements(
        self, memory: int, retire: Mapping[int, str]
    ) -> list[ProposedReplacement]:
        """Return the proposals that the user confirmed, in the versions that the user saw."""
        proposed = {item["id"]: item for item in self.read_replacements(memory)}
        for old, version in retire.items():
            if old not in proposed or proposed[old]["record_version"] != version:
                raise RecordChangedError(
                    f"Memory #{old} changed. Compare it again before you approve."
                )
        return [proposed[old] for old in retire]

    def _restored_record_status(self, record: dict[str, Any]) -> str:
        if record["previous"] == "contradicted":
            return "contradicted"
        if (
            record["status"] == "superseded"
            or record["previous"] != "active"
            or record["replaced_by"] is not None
        ):
            return "candidate"
        related = self.db.execute(
            """WITH RECURSIVE chain(id) AS (
            SELECT ? UNION SELECT m.replaced_by FROM memories m JOIN chain c ON m.id=c.id WHERE m.replaced_by IS NOT NULL
            UNION SELECT m.id FROM memories m JOIN chain c ON m.replaced_by=c.id
            UNION SELECT m.revision_of FROM memories m JOIN chain c ON m.id=c.id WHERE m.revision_of IS NOT NULL
            UNION SELECT m.id FROM memories m JOIN chain c ON m.revision_of=c.id)
            SELECT 1 FROM memories m JOIN chain c ON c.id=m.id WHERE m.status='active' AND m.id!=? LIMIT 1""",
            (record["id"], record["id"]),
        ).fetchone()
        return "candidate" if related else "active"

    def _replacement_reaches(self, start: int, wanted: int) -> bool:
        visited: set[int] = set()
        current: int | None = start
        while current is not None:
            if current == wanted or current in visited:
                return True
            visited.add(current)
            row = self.db.execute(
                "SELECT replaced_by FROM memories WHERE id=?", (current,)
            ).fetchone()
            if row is None:
                return True
            current = row["replaced_by"]
        return False

    def deletion_preview(self, memory: int) -> dict[str, Any]:
        """Describe exact owned data and relationship effects without changing them."""
        record = self.inspect(memory)
        dependencies = [
            dict(row)
            for row in self.db.execute(
                """SELECT id,status,previous,revision_of,revision_source_version,replaced_by
            FROM memories WHERE revision_of=? OR replaced_by=? ORDER BY id""",
                (memory, memory),
            )
        ]
        revisions = [row for row in dependencies if row["revision_of"] == memory]
        blockers = [
            row["id"]
            for row in revisions
            if row["status"] == "candidate"
            or (
                row["status"] == "forgotten"
                and row["previous"] not in ("active", "superseded", "contradicted")
            )
        ]
        detached = [row["id"] for row in revisions if row["id"] not in blockers]
        target = record["replaced_by"]
        if target is not None and self._replacement_reaches(target, memory):
            target = None
        redirected, cleared = [], []
        for row in dependencies:
            if row["replaced_by"] != memory:
                continue
            if target is not None and not self._replacement_reaches(target, row["id"]):
                redirected.append(row["id"])
            else:
                cleared.append(row["id"])
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        owned = {
            table: self.db.execute(
                f"SELECT count(*) FROM {table} WHERE memory=?", (memory,)
            ).fetchone()[0]
            if table in tables
            else 0
            for table in (
                "examples",
                "recall_notes",
                "checks",
                "proposed_checks",
                "proposed_reviews",
                "record_review_history",
                "verification_runs",
                "record_sources",
                "record_source_lines",
                "record_duplicates",
                "record_replacements",
                "automatic_checks",
                "vector_sources",
            )
        }
        events = [
            row[0]
            for row in self.db.execute(
                """SELECT DISTINCT e.seq FROM events e,json_each(e.result,'$.records') r
            WHERE json_extract(r.value,'$.id')=? ORDER BY e.seq""",
                (memory,),
            )
        ]
        eligible = record["status"] in ("forgotten", "superseded")
        effects = [
            "Permanently remove this record, its examples, checks, reviews, source links, and search/vector entries.",
            f"Remove its cached content from {len(events)} delivery {'event' if len(events) == 1 else 'events'}; keep the historical delivery IDs.",
        ]
        if owned["recall_notes"]:
            effects.append("Delete the local note for agents.")
        if detached:
            effects.append(
                f"Detach completed revision links from {record_list(detached)}; keep their content and status."
            )
        if redirected:
            effects.append(
                f"Redirect replacement links from {record_list(redirected)} to record #{target}."
            )
        if cleared:
            effects.append(f"Clear replacement links from {record_list(cleared)}.")
        if blockers:
            effects.append(
                f"Deletion is blocked by revision candidates {', '.join(map(str, blockers))}."
            )
        if not eligible:
            effects.append("Archive this record before permanent deletion.")
        plan = {
            "record_version": record["record_version"],
            "target_links": [
                record["previous"],
                record["replaced_by"],
                record["revision_of"],
                record["revision_source_version"],
            ],
            "dependencies": dependencies,
            "replacement_target": target,
            "redirected": redirected,
            "cleared": cleared,
            "owned": owned,
            "events": events,
        }
        return {
            "memory": memory,
            "text": record["text"],
            "status": record["status"],
            "record_version": record["record_version"],
            "effects_version": hashlib.sha256(
                json.dumps(plan, sort_keys=True).encode()
            ).hexdigest(),
            "allowed": eligible and not blockers,
            "blockers": blockers,
            "effects": effects,
            "detached_revision_ids": detached,
            "redirected_replacement_ids": redirected,
            "cleared_replacement_ids": cleared,
            "replacement_target": target,
            "owned_counts": owned,
            "cached_event_ids": events,
        }

    def delete_record(
        self, memory: int, *, expected_version: str, expected_effects_version: str
    ) -> dict[str, Any]:
        """Purge one archived record and its approved effects in one transaction."""
        if not expected_version or not expected_effects_version:
            raise ValueError(
                "Supply the confirmed record and deletion effect versions."
            )
        if self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='vectors' AND type='table'"
        ).fetchone():
            self._load_vector_extension()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            plan = self.deletion_preview(memory)
            if (
                plan["record_version"] != expected_version
                or plan["effects_version"] != expected_effects_version
            ):
                raise RecordChangedError(
                    "The record or deletion effects changed. Review a new deletion preview."
                )
            if not plan["allowed"]:
                raise ValueError(
                    "Only archived records without dependent revision candidates can be permanently deleted."
                )
            self.db.execute(
                "UPDATE record_id_sequence SET value=max(value,?) WHERE singleton=1",
                (memory,),
            )
            for child in plan["detached_revision_ids"]:
                self.db.execute(
                    "UPDATE memories SET revision_of=NULL,revision_source_version=NULL WHERE id=?",
                    (child,),
                )
            for parent in plan["redirected_replacement_ids"]:
                self.db.execute(
                    "UPDATE memories SET replaced_by=? WHERE id=?",
                    (plan["replacement_target"], parent),
                )
            for parent in plan["cleared_replacement_ids"]:
                self.db.execute(
                    "UPDATE memories SET replaced_by=NULL WHERE id=?", (parent,)
                )
            for seq in plan["cached_event_ids"]:
                row = self.db.execute(
                    "SELECT result FROM events WHERE seq=?", (seq,)
                ).fetchone()
                payload = json.loads(row["result"])
                payload["records"] = [
                    item for item in payload["records"] if item["id"] != memory
                ]
                payload.get("vector_scores", {}).pop(str(memory), None)
                self.db.execute(
                    "UPDATE events SET result=? WHERE seq=?", (json.dumps(payload), seq)
                )
            tables = {
                row[0]
                for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table in (
                "examples",
                "checks",
                "proposed_checks",
                "proposed_reviews",
                "record_review_history",
                "verification_runs",
                "record_sources",
                "record_source_lines",
                "record_duplicates",
                "record_replacements",
                "automatic_checks",
                "record_scope_catalogs",
                "record_domain_reviews",
                "automatic_domain_changes",
                "vectors",
                "vector_sources",
            ):
                if table in tables:
                    self.db.execute(f"DELETE FROM {table} WHERE memory=?", (memory,))
            self.db.execute(
                "DELETE FROM record_duplicates WHERE duplicate=?", (memory,)
            )
            self.db.execute("DELETE FROM search WHERE rowid=?", (memory,))
            self.db.execute("DELETE FROM memories WHERE id=?", (memory,))
        return {"memory": memory, "deleted": True}

    def _check_portable_command(self, command: list[str]) -> None:
        offending = non_portable_check_argument(command, self.root)
        if offending is not None:
            raise ValueError(
                f"Use repository-relative paths in check commands, not {offending!r}."
            )

    def narrow_background_scopes(self) -> list[BackgroundScopedRecord]:
        """Strip background domains from verifiable records that also have a foreground domain."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                f"""SELECT id,scopes FROM memories
                WHERE status IN ({",".join("?" * len(VERIFIABLE_STATUSES))})
                ORDER BY id""",
                VERIFIABLE_STATUSES,
            ).fetchall()
            records = [(int(r["id"]), list(json.loads(r["scopes"]))) for r in rows]
            narrowed = background_scoped_records(self.nodes, records)
            for item in narrowed:
                memory = item["memory"]
                self.db.execute(
                    "UPDATE memories SET scopes=? WHERE id=?",
                    (json.dumps(item["suggested_scopes"]), memory),
                )
                self._stamp_record_scopes(memory)
                self.db.execute(
                    "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
                )
            return narrowed

    def save_active_check(
        self, memory: int, command: list[str], *, expected_version: str
    ) -> dict[str, Any]:
        """Save a successful check without replacing an active record's proof."""
        checked = checked_arguments(command)
        self._check_portable_command(checked)
        revision = self.head()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if (
                record["status"] != "active"
                or record["record_version"] != expected_version
            ):
                raise RecordChangedError(
                    "The record changed while the check ran. Its result was not saved."
                )
            self.db.execute(
                """INSERT INTO checks(memory,command,revision) VALUES(?,?,?)
                ON CONFLICT(memory) DO UPDATE SET command=excluded.command,revision=excluded.revision""",
                (memory, json.dumps(checked), revision),
            )
            return self.inspect(memory)

    def save_check(self, memory: int, command: list[str]) -> None:
        """Keep the command that verified a record, so a later recheck can detect drift."""
        if not command or not all(isinstance(part, str) for part in command):
            raise ValueError("Supply the verification command as a list of strings.")
        self._check_portable_command(command)
        with self.db:
            self.db.execute(
                """INSERT INTO checks(memory,command,revision) VALUES(?,?,?)
                ON CONFLICT(memory) DO UPDATE SET command=excluded.command,revision=excluded.revision""",
                (memory, json.dumps(command), self.head()),
            )

    def record_recheck(
        self,
        memory: int,
        command: list[str],
        version: str,
        *,
        exit_code: int,
        output: str = "",
        revision: str | None = None,
    ) -> bool:
        """Keep a result only while the same active memory still uses the checked command.

        Return whether the store kept the result.
        """
        passed = exit_code == 0
        checked_revision = (
            revision if revision is not None else (self.head() if passed else None)
        )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self._find_record(memory)
            if (
                not record
                or record["status"] != "active"
                or record["record_version"] != version
            ):
                return False
            saved = self.db.execute(
                "SELECT command FROM checks WHERE memory=?", (memory,)
            ).fetchone()
            kept = bool(saved) and json.loads(saved["command"]) == command
            if kept:
                if passed and checked_revision is not None:
                    self.db.execute(
                        "UPDATE checks SET revision=? WHERE memory=?",
                        (checked_revision, memory),
                    )
                activity = self.db.execute(
                    "INSERT INTO memory_activity(memory,action) VALUES(?,?)",
                    (memory, "check passed" if passed else "check failed"),
                )
                if not passed:
                    # Only the latest failure is shown, so earlier output is not kept.
                    self.db.execute(
                        """UPDATE check_failures SET output='' WHERE seq IN
                        (SELECT seq FROM memory_activity WHERE memory=?)""",
                        (memory,),
                    )
                    self.db.execute(
                        "INSERT INTO check_failures(seq,exit_code,output) VALUES(?,?,?)",
                        (
                            activity.lastrowid,
                            exit_code,
                            SECRET.sub("[redacted]", output),
                        ),
                    )
        return kept

    def latest_check_failure(self, memory: int) -> CheckFailure | None:
        """Read the latest run of the saved check when it failed."""
        row = self.db.execute(
            f"""SELECT f.seq,k.command,f.exit_code,f.output FROM check_failures f
            JOIN memory_activity a ON a.seq=f.seq JOIN checks k ON k.memory=a.memory
            WHERE f.seq=({LATEST_CHECK_RUN})""",
            (memory,),
        ).fetchone()
        if row is None:
            return None
        return CheckFailure(
            seq=row["seq"],
            command=json.loads(row["command"]),
            exit_code=row["exit_code"],
            output=row["output"],
        )

    def save_check_verdict(
        self,
        memory: int,
        seq: int,
        verdict: CheckVerdict,
        previous_checked: float | None = None,
    ) -> None:
        """Keep the judge's reading of the latest failed check run of a memory.

        previous_checked names the verdict that was stored when the judge started.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute(LATEST_CHECK_RUN, (memory,)).fetchone()[0] != seq:
                raise ValueError(
                    "A newer run of the check replaced this failure. Ask again."
                )
            # A judge run that failed keeps a verdict that another request saved meanwhile.
            stored = self.db.execute(
                "SELECT checked FROM check_verdicts WHERE seq=?", (seq,)
            ).fetchone()
            if (
                verdict["verdict"] == CHECK_VERDICT_FAILED
                and stored
                and stored[0] != previous_checked
            ):
                return
            self.db.execute(
                """INSERT OR REPLACE INTO check_verdicts(seq,verdict,reason,command,checked)
                VALUES(?,?,?,?,?)""",
                (
                    seq,
                    verdict["verdict"],
                    verdict["reason"],
                    json.dumps(verdict["command"]) if verdict["command"] else None,
                    verdict["checked"],
                ),
            )

    def open_check_reviews(self) -> list[int]:
        """List the active records with a check verdict that waits for the user.

        A failed check alone only warns agents. A new proof finishes the review.
        """
        return [
            row[0]
            for row in self.db.execute(
                f"""SELECT m.id FROM memories m JOIN check_verdicts v ON v.seq=(
                SELECT max(seq) FROM memory_activity WHERE memory=m.id
                AND action IN ({CHECK_RUN_ACTIONS}))
                WHERE m.status='active' AND {OPEN_CHECK_REVIEW} ORDER BY m.id"""
            )
        ]

    def open_domain_reviews(self, status: str) -> list[int]:
        """List the active records with a judge domain review of this status for the current catalog.

        'differs' is a domain suggestion. 'failed' is a judge check that gave no answer.
        """
        versions = sorted(self.equivalent_catalog_versions())
        return [
            row[0]
            for row in self.db.execute(
                """SELECT m.id FROM memories m JOIN record_domain_reviews r ON r.memory=m.id
                WHERE m.status='active' AND r.status=?
                AND r.catalog_version IN (SELECT value FROM json_each(?)) ORDER BY m.id""",
                (status, json.dumps(versions)),
            )
        ]

    def records_with_removed_domains(self) -> list[int]:
        """List the active records that name a domain that the catalog no longer has."""
        return [
            row["id"]
            for row in self.db.execute(
                "SELECT id,scopes FROM memories WHERE status='active' ORDER BY id"
            )
            if missing_domains(self.nodes, json.loads(row["scopes"]))
        ]

    def contradict_disproved_check(
        self, memory: int, expected_version: str, verdict_checked: float
    ) -> None:
        """Suspend recall of an active record after the judge disproved it with its check.

        verdict_checked names the verdict that the user read. A newer verdict refuses the change.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self._find_record(memory)
            if not record or record["status"] != "active":
                raise ValueError(f"Record {memory} is not active.")
            if record["record_version"] != expected_version:
                raise RecordChangedError(
                    "The memory changed. Review its current version."
                )
            failure = self.latest_check_failure(memory)
            if failure is None:
                raise ValueError(NO_DISPROVING_VERDICT)
            verdict = self.db.execute(
                f"""SELECT v.verdict,v.reason,v.checked FROM check_verdicts v
                JOIN memories m ON m.id=? WHERE v.seq=? AND {OPEN_CHECK_REVIEW}""",
                (memory, failure["seq"]),
            ).fetchone()
            if verdict is None or verdict["verdict"] != "disproved":
                raise ValueError(NO_DISPROVING_VERDICT)
            if verdict["checked"] != verdict_checked:
                raise RecordChangedError(
                    "The judge gave a newer verdict. Review it before you contradict."
                )
            self._retire_record(memory, True)
            evidence = (
                f"Failed check: {shlex.join(failure['command'])}\n"
                f"Exit code: {failure['exit_code']}\n{failure['output']}"
            )
            self.db.execute(
                """INSERT INTO record_review_history(memory,event,reason,evidence,record_version,record_snapshot)
                VALUES(?,?,?,?,?,?)""",
                (
                    memory,
                    "contradict",
                    verdict["reason"],
                    evidence,
                    expected_version,
                    json.dumps(_record_snapshot(record)),
                ),
            )

    def stored_checks(self, memories: Iterable[int] = ()) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """SELECT c.memory,c.command,c.revision,m.scopes FROM checks c
            JOIN memories m ON m.id=c.memory WHERE m.status='active' ORDER BY c.memory"""
        ).fetchall()

        wanted = set(memories)
        if wanted - {r["memory"] for r in rows}:
            raise ValueError(
                "Each selected record must be active and have a stored check."
            )

        return [
            {
                "memory": r["memory"],
                "command": json.loads(r["command"]),
                "revision": r["revision"],
                "scopes": json.loads(r["scopes"]),
            }
            for r in rows
            if not wanted or r["memory"] in wanted
        ]

    def _is_old_revision(self, revision: str, head: str) -> bool:
        """Whether a check of this commit is old. A missing commit is old.

        Count from the commit of the check. A merge can bring in many commits at once,
        and a linked worktree can save the commit of another branch.
        """
        age = commits_since(self.root, revision, head)
        return age is None or age >= OLD_CHECK_COMMITS

    def stale_checks(
        self, memories: Iterable[int] | None = None
    ) -> list[dict[str, Any]]:
        """Return active saved checks whose covered files or domains changed since their last run."""
        checks = self.stored_checks()
        if memories is not None:
            wanted = set(memories)
            checks = [check for check in checks if check["memory"] in wanted]
        if not checks:
            return []
        head = self.head()
        # Without a commit, no check can be old.
        if head == "unborn":
            return []
        old_revisions = {
            revision
            for revision in {check["revision"] for check in checks} - {head}
            if self._is_old_revision(revision, head)
        }
        old_checks = [check for check in checks if check["revision"] in old_revisions]
        if not old_checks:
            return []

        lines_by_memory = self.source_line_paths(
            [check["memory"] for check in old_checks]
        )
        names = module_names(self.nodes) if self.nodes else {}
        changed_cache: dict[str, set[str] | None] = {}
        domains_cache: dict[str, set[str]] = {}
        stale: list[dict[str, Any]] = []

        for check in old_checks:
            lines = lines_by_memory.get(int(check["memory"]), set())
            domains = {s for s in check["scopes"] if s in self.nodes}
            cmd_paths = set(check_command_paths(check["command"]))
            if not lines and not domains and not cmd_paths:
                stale.append(check)
                continue

            rev = check["revision"]
            if rev not in changed_cache:
                changed = committed_changed_files(self.root, rev, head)
                changed_cache[rev] = changed
                domains_cache[rev] = {
                    domain
                    for path in changed or ()
                    for domain in path_domains(path, self.nodes, names)
                }

            changed = changed_cache[rev]
            if changed is None:
                stale.append(check)
                continue
            if lines:
                if (lines & changed) or (cmd_paths & changed):
                    stale.append(check)
            elif (cmd_paths & changed) or (domains & domains_cache[rev]):
                stale.append(check)
        return stale

    def propose_review(
        self,
        memory: int,
        accept: bool,
        evidence: str,
        *,
        reason: str | None = None,
        needs_verification: bool = False,
        review_head: str | None = None,
        expected_version: str | None = None,
        record_snapshot: RecordSnapshot | None = None,
    ) -> ProposedReview:
        """Archive recommendations without letting late results replace current advice."""
        if type(needs_verification) is not bool or (accept and needs_verification):
            raise ValueError("An uncertain recommendation cannot accept a memory.")
        if type(accept) is not bool or not evidence.strip():
            raise ValueError("Supply a decision and the evidence for it.")
        if expected_version is not None and (
            not isinstance(expected_version, str) or not expected_version
        ):
            raise ValueError("Supply the assessed record version.")
        if record_snapshot is not None and expected_version is None:
            raise ValueError("Supply the version captured with the assessed snapshot.")
        current_head = self.head()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if record["status"] != "candidate":
                raise ValueError(f"Record {memory} is not a candidate.")
            version = (
                expected_version
                if expected_version is not None
                else record["record_version"]
            )
            snapshot = record_snapshot
            if snapshot is None and version == record["record_version"]:
                snapshot = _record_snapshot(record)
            serialized = (
                _checked_record_snapshot(snapshot, version)
                if snapshot is not None
                else None
            )
            self._archive_legacy_review(memory)
            archived = self.db.execute(
                """SELECT 1 FROM record_review_history WHERE memory=? AND event='recommendation'
                AND accept=? AND needs_verification=? AND review_head IS ? AND evidence=? AND record_version IS ? AND record_snapshot IS ? LIMIT 1""",
                (
                    memory,
                    accept,
                    needs_verification,
                    review_head,
                    evidence,
                    version,
                    serialized,
                ),
            ).fetchone()
            if not archived:
                self.db.execute(
                    """INSERT INTO record_review_history(memory,event,accept,evidence,record_version,record_snapshot,reason,needs_verification,review_head)
                    VALUES(?,'recommendation',?,?,?,?,?,?,?)""",
                    (
                        memory,
                        accept,
                        evidence,
                        version,
                        serialized,
                        reason,
                        needs_verification,
                        review_head,
                    ),
                )
            previous = self.db.execute(
                "SELECT * FROM proposed_reviews WHERE memory=?", (memory,)
            ).fetchone()
            late = version != record["record_version"] or (
                review_head is not None and review_head != current_head
            )
            if (
                late
                and previous is not None
                and previous["record_version"] == record["record_version"]
                and (
                    not previous["review_head"]
                    or previous["review_head"] == current_head
                )
            ):
                retained = self._proposed_review(previous, record, current_head)
                retained["retained_current"] = True
                return retained
            self.db.execute(
                """INSERT INTO proposed_reviews(memory,accept,evidence,record_version,record_snapshot,reason,needs_verification,review_head)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(memory) DO UPDATE SET accept=excluded.accept,evidence=excluded.evidence,
                record_version=excluded.record_version,record_snapshot=excluded.record_snapshot,
                reason=excluded.reason,needs_verification=excluded.needs_verification,review_head=excluded.review_head""",
                (
                    memory,
                    accept,
                    evidence,
                    version,
                    serialized,
                    reason,
                    needs_verification,
                    review_head,
                ),
            )
            saved = self.db.execute(
                "SELECT * FROM proposed_reviews WHERE memory=?", (memory,)
            ).fetchone()
            return self._proposed_review(saved, record, current_head)
