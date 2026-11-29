"""Run the use cases of the memory context, and adapt the published MemCon bandit for coding tasks.

Store owns the transactions and the SQLite persistence of records, tasks, lookups, and verdicts.
"""

import array
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, NotRequired, TypedDict, cast

from mem_construct.classification.domain.catalog import (
    checked_catalog,
    KINDS as KIND_WORDS,
    classify,
    issue_key,
    label_words,
    overlapping_domain,
    path_scopes,
    rule_labels,
    scope_ids,
    scope_text,
    tagged_scopes,
    takes_lookup_domains,
    terms,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog,
    catalog_text,
    catalog_write_lock,
    format_catalog,
    read_catalog,
)
from mem_construct.embedding.infrastructure.embedder import (
    EMBED_BATCH,
    EMBEDDER_ID,
    embed,
)
from mem_construct.memory.domain.labels import (
    NO_SCOPE_SOURCE,
    PROVISIONAL_SCOPE_SOURCES,
    RECALL_SOURCE,
    RECALL_TAG_SOURCE,
    changed_files_label,
    prompt_named_domain,
)
from mem_construct.memory.domain.policy import RankKey, ucb_action, within_margin
from mem_construct.memory.domain.tasks import (
    AssessmentContext,
    TASK_SUMMARY_MAX_CHARS,
    TASK_COVERED_TURN_MAX_CHARS,
    VerdictHistoryItem,
    Milestone,
    TaskSummary,
    TaskSummaryContent,
    SummaryChangedError,
)
from mem_construct.memory.domain.records import (
    STATUSES,
    RecordImprovement,
    RecordSnapshot,
    RecordChangedError,
    VERIFIABLE_STATUSES,
    check_submission,
    checked_command,
    usable_example,
)
from mem_construct.memory.domain.sources import (
    SOURCE_DELIVERY_BYTES,
    check_source,
    linked_source,
)
from mem_construct.memory.infrastructure.database import (
    DISMISSED_TASKS,
    SCHEMA,
    VECTOR_SCHEMA,
    migrate_verdict_contexts,
    migrate_review_versions,
    migrate_record_revisions,
    migrate_record_ids,
)
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import (
    STORE_FILE,
    changed_files,
    code_snapshot,
    git,
    git_common_dir,
    is_ancestor,
    record_project,
    store_folder,
    worktree_content,
)
from mem_construct.workspace.infrastructure.settings import (
    FIRST_LOOKUP_MARGIN_SETTING,
    FIXED_SETTINGS,
    catalog_formatter_setting,
    catalog_setting,
    check_fixed_settings,
    recall_token_budget,
    vector_min_similarity,
)

# A task that changed more files than this gets no label from them. A large change,
# such as a rename across the project, names too many domains.
MAX_CHANGED_FILES = 50
# Every new task uses this mode. Older stores can hold tasks of other modes.
MODE = FIXED_SETTINGS["MEMORY_MODE"]
# With MEMORY_ADAPTIVE_INITIAL=fixed, the first lookup of a task with candidates picks
# up to three records. It keeps the records within FIRST_LOOKUP_MARGIN of the first one.
# frozen-config.json records the evidence.
FIRST_LOOKUP_ACTION = "recall3"
FIRST_LOOKUP_MARGIN = float(FIXED_SETTINGS[FIRST_LOOKUP_MARGIN_SETTING])
STOP_WORDS = frozenset(
    "a an and are as at by for from in into is it of on or that the this to with".split()
)
# These words describe a coding request but rarely identify a project contract on their own.
INSTRUCTION_WORDS = frozenset(
    "add apply current existing fix function given implement input integer original project required result rule specified supplied unchanged use value".split()
)
RECORDS = """SELECT m.id,m.text,m.kind,m.scopes,m.revision,x.verified AS example
 FROM memories m LEFT JOIN examples x ON x.memory=m.id"""
# The active records of each source, in part order. A delivery adds them.
SOURCE_RECORDS = """SELECT s.source,m.id,m.text,m.kind,m.scopes,m.revision,x.verified AS example
 FROM record_sources s JOIN memories m ON m.id=s.memory LEFT JOIN examples x ON x.memory=m.id
 WHERE m.status='active' ORDER BY s.part,m.id"""
# The fallback reads this many neighbors and keeps the first active record.
VECTOR_NEIGHBORS = 8
# The trace command prints these tables.
TRACE_TABLES = ("tasks", "events", "outcomes", "policy", "costs")


# Older versions added these lines to a stored query. The rest is the words of the user.
PROMPT_SUFFIXES = ("\nMatching verified rule: ", "\nVerified example reference: ")
# An alias is a short phrase that a task uses for a domain.
ALIAS_MAX_WORDS, ALIAS_MAX_CHARS, ALIASES_PER_PROPOSAL = 3, 40, 3
# Words that occur in tasks of every domain. An alias of only these words labels any task.
GENERIC_ALIAS_WORDS = frozenset(
    terms(" ".join(KIND_WORDS.values()))
    + """a an and or the for to of in on at by with from into is are be this that it
    code bug error issue task change update test tests file files function class module
    project service data value values new old""".split()
)


def informative_words(text: str) -> set[str]:
    """Return the words of a request that can tie it to a record, with plural and singular.

    Stop words, instruction words, file names, and one-letter words carry no evidence.
    """
    words: set[str] = set()
    for word in terms(scope_text(text)):
        if len(word) > 1 and word not in STOP_WORDS and word not in INSTRUCTION_WORDS:
            words.update((word, word[:-1] if word.endswith("s") else word + "s"))
    return words


def vector_text(record: Mapping[str, Any]) -> str:
    """Return the text that a record's vector encodes: the claim and its verified example."""
    return record["text"] + ("\n" + record["example"] if record["example"] else "")


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pack(vector: list[float]) -> bytes:
    """Store a unit-length float32 vector. Float16 embedders return norms near 1."""
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array.array("f", (x / norm for x in vector)).tobytes()


def reference_ids(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[^\W_]+(?:[-_][^\W_]+)*", text.casefold())
        if len(word) >= 4
        and any(c.isalpha() for c in word)
        and any(c.isdigit() for c in word)
    }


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
        checked_command(snapshot["proposed_check"])
    if _record_version(snapshot) != version:
        raise ValueError("The assessed record snapshot does not match its version.")
    return json.dumps(snapshot, sort_keys=True, ensure_ascii=False)


class RecallResult(TypedDict):
    task: str
    event: str
    action: str
    query: str
    scopes: list[str]
    records: list[dict[str, Any]]
    mode: str
    guidance: NotRequired[str]
    # The cosine similarity of each record that the vector fallback delivered.
    vector_scores: NotRequired[dict[str, float]]


class TaskVerdict(TypedDict):
    success: bool
    evidence: str


class ProposedVerdict(TypedDict):
    snapshot_unavailable: bool
    stale: bool
    summary_revision: int | None
    code_snapshot: str | None
    turn_revision: int | None
    success: bool
    evidence: str
    check: list[str] | None
    status: str


class ProposedReview(TypedDict):
    retained_current: NotRequired[bool]
    record_version: str | None
    stale: bool
    accept: bool
    evidence: str


# What the user can do with a verdict that an agent proposed.
VERDICT_DECISIONS = ("confirm", "change", "reject")


class ProducedMemory(TypedDict):
    id: int
    status: str
    preview: str


class TaskListItem(TypedDict):
    id: str
    kind: str
    scopes: list[str]
    scope_source: str | None
    confirmed_domains: list[str] | None
    original_lookup_domains: list[str] | None
    first_query: str | None
    lookups: int
    delivered: list[int]
    verdict: TaskVerdict | None
    proposed_verdict: ProposedVerdict | None
    summary: TaskSummary | None
    milestones: list[Milestone]
    verdict_history: list[VerdictHistoryItem]
    # The task needs no verdict, so the Tasks page hides it. The data stays.
    dismissed: bool
    # The stop hook saw the task end turns, and it never changed or committed files.
    chat_only: bool


class TaskDeletionPreview(TypedDict):
    task: str
    title: str
    dismissed: bool
    allowed: bool
    preserved_records: list[int]
    effects: list[str]
    owned_counts: dict[str, int]
    effects_version: str


# The task list shows the start of the first query. The full text stays in the store.
FIRST_QUERY_PREVIEW = 300
PRODUCED_MEMORY_PREVIEW = 180
# Claude Code wraps pasted text in these tags. The preview shows only the pasted text.
PASTED_CONTENT_TAG = re.compile(r"</?pasted_content\b[^>]*>")


def query_preview(query: str) -> str:
    """Return the start of a query without the wrapper tags of pasted text."""
    return PASTED_CONTENT_TAG.sub("", query).strip()[:FIRST_QUERY_PREVIEW]


def record_list(ids: list[int]) -> str:
    """Name the records of a deletion effect, for example "records #5 and #7"."""
    names = [f"#{memory}" for memory in ids]
    if len(names) == 1:
        return f"record {names[0]}"
    return f"records {', '.join(names[:-1])} and {names[-1]}"


def delivery_cost(record: dict[str, Any]) -> int:
    """Return the bytes that one record adds to a delivered record list.

    UTF-8 bytes conservatively bound byte-tokenized text without a tokenizer download.
    Each record adds its serialized size and two bytes of list separator. The sum over a
    list equals the size of the serialized list, because the brackets take the place of
    the last separator.
    """
    return len(json.dumps(record, ensure_ascii=True).encode()) + 2


def delivery_bytes(records: list[dict[str, Any]]) -> int:
    """Return the size of a delivered record list, as the recall budget counts it."""
    return sum(delivery_cost(record) for record in records)


def add_fitting_parts(
    delivered: list[dict[str, Any]], parts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return the delivery with each new part that fits SOURCE_DELIVERY_BYTES, in order.

    A part that does not fit is skipped, and a smaller later part can still fit.
    """
    kept = list(delivered)
    ids = {record["id"] for record in kept}
    used = delivery_bytes(kept)
    for part in parts:
        cost = delivery_cost(part)
        if part["id"] in ids or used + cost > SOURCE_DELIVERY_BYTES:
            continue
        kept.append(part)
        ids.add(part["id"])
        used += cost
    return kept


class Store:
    def __init__(
        self,
        cwd: str | Path = ".",
        state: str | Path | None = None,
        *,
        vectors: bool = True,
    ) -> None:
        """Open the store of the repository at cwd.

        vectors=False skips the vector index. Use it only when no record changes, as the
        Git reminder hook and the stop hook do.
        """
        check_fixed_settings()
        self.root = Path(git(cwd, "rev-parse", "--show-toplevel"))
        folder = store_folder(cwd, state)
        self.folder = folder
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

        self.db = sqlite3.connect(
            folder / STORE_FILE, timeout=15, isolation_level="IMMEDIATE"
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        migrate_verdict_contexts(self.db)
        migrate_review_versions(self.db)
        migrate_record_revisions(self.db)
        migrate_record_ids(self.db)

        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    # Apply the same indexing trigger to verified examples from older stores.
                    self.db.execute(
                        "UPDATE examples SET verified=verified WHERE verified IS NOT NULL"
                    )
                    self.db.execute("PRAGMA user_version=1")

        self.nodes = catalog(self.root)
        if vectors:
            self._open_vectors()
            self.index_vectors()

    def _load_vector_extension(self) -> None:
        try:
            import sqlite_vec
        except ImportError as exc:
            raise RuntimeError("Install sqlite-vec. The store needs it.") from exc

        if not hasattr(self.db, "enable_load_extension"):
            raise RuntimeError(
                "This Python cannot load SQLite extensions. Use a build that can, such as Homebrew Python."
            )

        self.db.enable_load_extension(True)
        try:
            sqlite_vec.load(self.db)
        finally:
            self.db.enable_load_extension(False)

    def _open_vectors(self) -> None:
        self._load_vector_extension()

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for statement in VECTOR_SCHEMA:
                self.db.execute(statement)
            row = self.db.execute("SELECT model FROM vector_model").fetchone()
            if row is None or row[0] != EMBEDDER_ID:
                # Vectors from another embedder are not comparable. Index again.
                for (memory,) in self.db.execute(
                    "SELECT memory FROM vectors"
                ).fetchall():
                    self._drop_vector(memory)
                self.db.execute(
                    "INSERT OR REPLACE INTO vector_model(id,model) VALUES(1,?)",
                    (EMBEDDER_ID,),
                )

    def _drop_vector(self, memory: int) -> None:
        self.db.execute("DELETE FROM vectors WHERE memory=?", (memory,))
        self.db.execute("DELETE FROM vector_sources WHERE memory=?", (memory,))

    def _put_vector(self, memory: int, text: str, vector: list[float]) -> bool:
        """Write the vector inside the caller's transaction if the record still has this text."""
        row = self.db.execute(
            RECORDS + " WHERE m.id=? AND m.status='active'", (memory,)
        ).fetchone()
        if row is None or vector_text(row) != text:
            return False
        self._drop_vector(memory)
        self.db.execute(
            "INSERT INTO vectors(memory,embedding) VALUES(?,?)", (memory, pack(vector))
        )
        self.db.execute(
            "INSERT INTO vector_sources(memory,digest) VALUES(?,?)",
            (memory, text_digest(text)),
        )
        return True

    def index_vectors(self) -> None:
        """Index active records that lack a current vector. Drop vectors of other records.

        Embedding runs outside the write transactions. A missing worker leaves the remaining
        records for the next open, and a repeated call writes nothing new.
        """
        sources = dict(
            self.db.execute("SELECT memory,digest FROM vector_sources").fetchall()
        )
        active = {
            r["id"]: vector_text(r)
            for r in self.db.execute(RECORDS + " WHERE m.status='active'")
        }

        stale = [m for m in sources if m not in active]
        stale += [
            m
            for (m,) in self.db.execute("SELECT memory FROM vectors").fetchall()
            if m not in sources and m not in stale
        ]
        if stale:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for memory in stale:
                    self._drop_vector(memory)

        missing = [
            (memory, text)
            for memory, text in sorted(active.items())
            if sources.get(memory) != text_digest(text)
        ]

        for start in range(0, len(missing), EMBED_BATCH):
            batch = missing[start : start + EMBED_BATCH]
            vectors = embed([text for _, text in batch])
            if vectors is None:
                return
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for (memory, text), vector in zip(batch, vectors):
                    self._put_vector(memory, text, vector)

    def _shares_informative_word(self, query: str) -> bool:
        """Whether an informative query word occurs in an active record or its example.

        The shipped ranking rejects such a word when it is too common. The task is then
        most likely a related task that needs no memory, so the guard skips the fallback.
        """
        words = sorted(informative_words(query))
        if not words:
            return False
        match = " OR ".join('"' + w + '"' for w in words)
        row = self.db.execute(
            """SELECT 1 FROM search JOIN memories ON id=search.rowid
            WHERE search MATCH ? AND status='active' LIMIT 1""",
            (match,),
        ).fetchone()
        return row is not None

    def _vector_fallback(
        self, query_vector: list[float]
    ) -> tuple[list[dict[str, Any]], dict[str, float]]:
        """Return the nearest active record above the similarity cutoff, and its score."""
        neighbors = self.db.execute(
            """SELECT memory,distance FROM vectors WHERE embedding MATCH ? AND k=?
            ORDER BY distance""",
            (pack(query_vector), VECTOR_NEIGHBORS),
        ).fetchall()

        # A KNN query accepts one ORDER BY term. Break equal distances by record ID.
        for memory, distance in sorted(neighbors, key=lambda n: (n[1], n[0])):
            row = self.db.execute(
                RECORDS + " WHERE m.id=? AND m.status='active'", (memory,)
            ).fetchone()
            if row is None:
                continue
            similarity = 1 - distance
            if similarity < vector_min_similarity():
                break
            records = self._select([dict(row)], 1, [])
            return records, {str(memory): round(similarity, 4)} if records else {}
        return [], {}

    def one(self, sql: str, args: Sequence[object] = ()) -> dict[str, Any]:
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError("Record does not exist.")
        return dict(row)

    def catalog_path(self) -> Path:
        return self.root / catalog_setting()

    def create_domain(
        self, domain: str, name: str, description: str | None = None
    ) -> dict[str, str]:
        path = self.catalog_path()
        entry = {"id": domain, "name": name}
        if description:
            entry["description"] = description
        while True:
            previous = catalog_text(path)
            data: dict[str, Any] = (
                json.loads(previous)
                if previous is not None
                else {"version": 1, "domains": []}
            )
            nodes = checked_catalog(data)
            if domain in nodes:
                if nodes[domain]["name"] == name and (
                    description is None
                    or nodes[domain].get("description", "") == description
                ):
                    self.nodes = nodes
                    return entry
                raise ValueError(f"The domain ID {domain} already exists.")
            data["domains"].append(entry)
            nodes = checked_catalog(data)
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            text = format_catalog(self.root, path, text, catalog_formatter_setting())
            with catalog_write_lock(self.folder):
                if catalog_text(path) != previous:
                    continue
                atomic(path.resolve(), text)
                self.nodes = nodes
                return entry

    def confirm_task_domains(self, task: str, domains: list[str]) -> list[str]:
        """Save the user's classification independently of lookup labels."""
        selected = list(dict.fromkeys(domains))
        with catalog_write_lock(self.folder), self.db:
            nodes = read_catalog(self.catalog_path())
            unknown = sorted(set(selected) - nodes.keys())
            if unknown:
                raise ValueError(f"Unknown domain IDs: {', '.join(unknown)}.")
            self.db.execute("BEGIN IMMEDIATE")
            if (
                self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
                is None
            ):
                raise ValueError(f"Task {task} does not exist.")
            self.db.execute(
                """INSERT INTO task_domains VALUES (?, ?)
                ON CONFLICT(task) DO UPDATE SET domains=excluded.domains""",
                (task, json.dumps(selected)),
            )
        return selected

    @staticmethod
    def alias_conflict(
        nodes: dict[str, dict[str, Any]], domain: str, words: frozenset[str]
    ) -> str | None:
        """Return why an alias cannot name the domain, or None."""
        if words <= GENERIC_ALIAS_WORDS:
            return "it holds only generic words"
        if words in label_words(nodes[domain]):
            return "the domain already has it"
        other = overlapping_domain(nodes, domain, words)
        return f"it overlaps domain {other}" if other else None

    def recent_prompts(self, limit: int) -> list[str]:
        """Return the first prompt of each recent task, newest first."""
        # Only the hook writes host_turns, and its event ID is the turn. An MCP search
        # can come first, and its query is the wording of the agent.
        rows = self.db.execute(
            """SELECT e.result FROM events e JOIN (
                SELECT e2.task, min(e2.seq) AS seq FROM events e2
                JOIN host_turns h ON h.task=e2.task AND h.turn=e2.event GROUP BY e2.task
            ) f ON e.seq=f.seq ORDER BY e.seq DESC LIMIT ?""",
            (limit,),
        )

        prompts = []
        for (result,) in rows:
            query = json.loads(result).get("query")
            if isinstance(query, str) and query.strip():
                # The hook can add a matching rule or an example reference to the query.
                for suffix in PROMPT_SUFFIXES:
                    query = query.split(suffix)[0]
                prompts.append(query)
        return prompts

    def propose_aliases(self, task: str, domain: str, aliases: list[str]) -> dict:
        """Record aliases for a catalog domain. They change no retrieval until accepted."""
        if domain not in self.nodes:
            raise ValueError("Select a domain ID from the catalog.")
        if not 1 <= len(aliases) <= ALIASES_PER_PROPOSAL:
            raise ValueError(f"Propose 1 to {ALIASES_PER_PROPOSAL} aliases.")

        phrases = []
        for alias in aliases:
            # Store the words that the rules compare, so case and punctuation do not
            # make a second proposal.
            words = terms(alias)
            if not 1 <= len(words) <= ALIAS_MAX_WORDS or len(alias) > ALIAS_MAX_CHARS:
                raise ValueError(
                    f"Use aliases of 1 to {ALIAS_MAX_WORDS} words and at most "
                    f"{ALIAS_MAX_CHARS} characters."
                )
            phrases.append(" ".join(words))

        pending, skipped = [], []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if (
                self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
                is None
            ):
                raise ValueError("Use the task ID from the prompt hook.")

            for phrase in dict.fromkeys(phrases):
                reason = self.alias_conflict(
                    self.nodes, domain, frozenset(phrase.split())
                )
                row = self.db.execute(
                    "SELECT status FROM alias_proposals WHERE domain=? AND alias=?",
                    (domain, phrase),
                ).fetchone()
                if row is not None:
                    reason = f"it is already {row[0]}"
                if reason:
                    skipped.append({"alias": phrase, "reason": reason})
                    continue
                self.db.execute(
                    "INSERT INTO alias_proposals(task,domain,alias) VALUES(?,?,?)",
                    (task, domain, phrase),
                )
                pending.append(phrase)

        return {"domain": domain, "pending": pending, "skipped": skipped}

    def alias_proposals(self, status: str = "pending") -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id,task,domain,alias,status FROM alias_proposals WHERE status=? ORDER BY id",
                (status,),
            )
        ]

    def _pending_alias(self, proposal: int) -> dict[str, Any]:
        row = self.one("SELECT * FROM alias_proposals WHERE id=?", (proposal,))
        if row is None or row["status"] != "pending":
            raise ValueError("Select a pending alias proposal.")
        return row

    def _prepare_alias(
        self, path: Path, old: str, row: dict[str, Any]
    ) -> tuple[str, dict[str, dict[str, Any]]]:
        data = json.loads(old)
        nodes = checked_catalog(data)
        node = nodes.get(row["domain"])
        if node is None:
            raise ValueError(f"The catalog has no domain {row['domain']}.")
        if row["alias"] in node.get("aliases", []):
            return old, nodes
        reason = self.alias_conflict(
            nodes, row["domain"], frozenset(row["alias"].split())
        )
        if reason:
            raise ValueError(f"Reject this proposal: {reason}.")
        node.setdefault("aliases", []).append(row["alias"])
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        return format_catalog(self.root, path, text, catalog_formatter_setting()), nodes

    def decide_alias(self, proposal: int, accept: bool) -> dict:
        """Accept a proposal into the catalog file in effect, or reject it."""
        path = self.catalog_path()
        status = "accepted" if accept else "rejected"
        while True:
            old = text = ""
            nodes = None
            if accept:
                row = self._pending_alias(proposal)
                previous = catalog_text(path)
                if previous is None:
                    raise ValueError(f"The catalog {path} does not exist.")
                old = previous
                text, nodes = self._prepare_alias(path, old, row)

            with catalog_write_lock(self.folder), self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self._pending_alias(proposal)
                if accept:
                    # Format outside the write lock. Retry if another acceptance changed the file.
                    if catalog_text(path) != old:
                        continue
                    if text != old:
                        atomic(path.resolve(), text)
                self.db.execute(
                    "UPDATE alias_proposals SET status=? WHERE id=?", (status, proposal)
                )
            if nodes is not None:
                self.nodes = nodes
            return {**row, "status": status}

    def inspect(self, memory: int) -> dict[str, Any]:
        record = self.one(
            """SELECT m.*, x.proposed AS proposed_example, x.verified AS example,
            c.command AS proposed_check FROM memories m
            LEFT JOIN examples x ON x.memory=m.id
            LEFT JOIN proposed_checks c ON c.memory=m.id WHERE m.id=?""",
            (memory,),
        )
        if record and record["proposed_check"]:
            record["proposed_check"] = json.loads(record["proposed_check"])
        record["record_version"] = _record_version(record)
        return record

    def records(self) -> list[dict]:
        """Return each record like inspect, oldest first.

        Each record also has the check that verified it, and the number of lookups that
        delivered it.
        """
        records = []
        for row in self.db.execute(
            # One pass on the events counts the deliveries of all records.
            """WITH delivered AS (SELECT j.value AS memory, count(*) AS n
            FROM events e, json_each(e.records) j GROUP BY j.value)
            SELECT m.*, x.proposed AS proposed_example, x.verified AS example,
            c.command AS proposed_check, k.command AS saved_check,
            k.revision AS saved_check_revision,
            coalesce(d.n, 0) AS deliveries FROM memories m
            LEFT JOIN examples x ON x.memory=m.id
            LEFT JOIN proposed_checks c ON c.memory=m.id
            LEFT JOIN checks k ON k.memory=m.id
            LEFT JOIN delivered d ON d.memory=m.id ORDER BY m.id"""
        ):
            record = dict(row)
            for key in ("proposed_check", "saved_check"):
                if record[key]:
                    record[key] = json.loads(record[key])
            record["record_version"] = _record_version(record)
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
        candidates = []
        for memory in ids:
            record = self.inspect(memory)
            proposal = self.db.execute(
                "SELECT * FROM proposed_reviews WHERE memory=?", (memory,)
            ).fetchone()
            candidates.append(
                {
                    **record,
                    "proposed_review": self._proposed_review(proposal, record)
                    if proposal
                    else None,
                    "review_history": self.record_review_history(memory),
                }
            )
        return candidates

    def _proposed_review(
        self, proposal: sqlite3.Row, record: dict[str, Any]
    ) -> ProposedReview:
        version = proposal["record_version"]
        return ProposedReview(
            accept=bool(proposal["accept"]),
            evidence=proposal["evidence"],
            record_version=version,
            stale=version is not None and version != record["record_version"],
        )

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
            """INSERT INTO record_review_history(memory,event,accept,evidence,record_version,record_snapshot)
            SELECT memory,'recommendation',accept,evidence,record_version,record_snapshot FROM proposed_reviews
            WHERE memory=? AND NOT EXISTS(SELECT 1 FROM record_review_history WHERE memory=? AND event='recommendation')""",
            (memory, memory),
        )

    def candidate_count(self) -> int:
        """Count the records that wait for review."""
        return self.one("SELECT count(*) AS n FROM memories WHERE status='candidate'")[
            "n"
        ]

    def record_summaries(self) -> list[dict]:
        """Return the ID, task, claim, status, and domains of each record, oldest first."""
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id,task,text,status,scopes FROM memories ORDER BY id"
            )
        ]

    def trace_tables(self) -> dict[str, list[dict]]:
        """Return the rows of the tables that record tasks, lookups, and verdicts."""
        return {
            table: [dict(row) for row in self.db.execute("SELECT * FROM " + table)]
            for table in TRACE_TABLES
        }

    def record_host_turn(
        self, task: str, session: str, turn: str, transcript: str | None
    ) -> None:
        """Record the prompt turn of a host session. A retried turn writes nothing."""
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO host_turns(task,session,turn,transcript)
                VALUES(?,?,?,?)""",
                (task, session, turn, transcript),
            )

    def host_turns(self, task: str) -> list[tuple[str, str, str | None]]:
        """Return the session, turn, and transcript path of each hook turn of the task."""
        return [
            (row["session"], row["turn"], row["transcript"])
            for row in self.db.execute(
                "SELECT session,turn,transcript FROM host_turns WHERE task=?", (task,)
            )
        ]

    def close(self) -> None:
        self.db.close()

    def start(
        self, task: str, prompt: str, *, scopes: list[str] | None = None
    ) -> dict[str, Any]:
        if not task or not prompt.strip():
            raise ValueError("Supply a task and a prompt.")

        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            labels = classify(prompt, self.nodes, explicit=scopes)
            # Read Git before the write transaction.
            head = self.head()
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO tasks VALUES(?,?,?)",
                    (task, json.dumps(labels), MODE),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO task_heads(task,head) VALUES(?,?)",
                    (task, head),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO task_worktrees VALUES(?,?)",
                    (task, str(self.root)),
                )
            try:
                record_project(self.root, self.folder)
            except (OSError, ValueError, subprocess.CalledProcessError):
                # The record only names the store in the UI. Recall works without it.
                pass

        return self.task_labels(task)

    def task_labels(self, task: str) -> dict[str, Any]:
        """Return the stored labels of a task."""
        return json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )

    def has_task_commits(self, task: str) -> bool:
        """Return whether HEAD has new commits on top of the HEAD where the task started.

        A task from a store older than the task_heads table has no start, so it has no
        known commits. A checkout of an unrelated branch is not a commit of the task.
        """
        row = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return False

        start, current = row["head"], self.head()
        if current in (start, "unborn"):
            return False
        if start == "unborn":
            return True
        try:
            git(self.root, "merge-base", "--is-ancestor", start, current)
        except subprocess.CalledProcessError:
            return False
        return True

    def label_from_changes(self, task: str) -> None:
        """Label the task from the files that it changed.

        Write nothing for an unknown task, when the task changed more than
        MAX_CHANGED_FILES files, when the files name no domain, or when the label
        does not change. A task from a store without its start HEAD uses only the
        worktree changes.
        """
        row = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        # Read Git before the write transaction.
        paths = changed_files(self.root, row["head"] if row else None)
        if len(paths) > MAX_CHANGED_FILES:
            return
        scopes = path_scopes(paths, self.nodes)
        if not scopes:
            return

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT labels FROM tasks WHERE id=?", (task,)
            ).fetchone()
            if row is None:
                return
            labels = json.loads(row["labels"])
            updated = changed_files_label(labels, scopes)
            if updated != labels:
                self.db.execute(
                    "UPDATE tasks SET labels=? WHERE id=?", (json.dumps(updated), task)
                )

    def claim_submit_reminder(self, task: str) -> bool:
        """Record one submit reminder for the task, and return whether to send it.

        Send no reminder for an unknown task, for a task that submitted a record, or for
        a task that already got one. A retry of the same stop event sends nothing.
        """
        with self.db:
            if (
                self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
                is None
            ):
                return False
            if self.db.execute(
                "SELECT 1 FROM memories WHERE task=?", (task,)
            ).fetchone():
                return False
            added = self.db.execute(
                "INSERT OR IGNORE INTO submit_reminders(task) VALUES(?)", (task,)
            )
            return added.rowcount == 1

    def claim_verdict_reminder(self, task: str) -> bool:
        """Record one verdict request for the task, and return whether to send it.

        Send no request for an unknown task, for a task with a verdict or a proposed
        verdict, or for a task that already got one.
        """
        with self.db:
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                return False
            judged = self.db.execute(
                """SELECT 1 FROM outcomes WHERE task=?
                UNION SELECT 1 FROM proposed_outcomes WHERE task=?""",
                (task, task),
            ).fetchone()
            if judged:
                return False
            added = self.db.execute(
                "INSERT OR IGNORE INTO verdict_reminders(task) VALUES(?)", (task,)
            )
            return added.rowcount == 1

    def record_review_turn(self, task: str, session: str, turn: str) -> None:
        """Capture the contents that precede a prompt, once per turn."""
        if self.db.execute(
            "SELECT 1 FROM review_turns WHERE session=? AND turn=?", (session, turn)
        ).fetchone():
            return
        content = worktree_content(self.root)
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO review_turns(task,session,turn,head,committed_tree,tree)
                VALUES(?,?,?,?,?,?)""",
                (
                    task,
                    session,
                    turn,
                    content.head,
                    content.committed_tree,
                    content.tree,
                ),
            )

    def _latest_review_turn(self, task: str, session: str) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT h.rowid AS revision,h.turn,r.head,r.committed_tree,r.tree,r.requested
            FROM host_turns h LEFT JOIN review_turns r ON r.session=h.session AND r.turn=h.turn
            WHERE h.task=? AND h.session=? ORDER BY h.rowid DESC LIMIT 1""",
            (task, session),
        ).fetchone()

    def claim_change_review(
        self, task: str, session: str, turn: str | None
    ) -> str | None:
        """Request one assessment for a changed tree at the end of a turn."""
        before = self._latest_review_turn(task, session)
        if before is not None and turn is not None and before["turn"] != turn:
            return None
        if before is None or before["tree"] is None:
            return task if self.claim_verdict_reminder(task) else None
        if before["requested"]:
            return None

        after = worktree_content(self.root)
        if before["head"] not in (after.head, "unborn") and not is_ancestor(
            self.root, before["head"], after.head
        ):
            return None

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self._latest_review_turn(task, session)
            if current != before:
                return None
            latest = self.db.execute(
                """SELECT r.*,p.status,o.task IS NOT NULL AS decided
                FROM change_reviews r LEFT JOIN proposed_outcomes p ON p.task=r.task
                LEFT JOIN outcomes o ON o.task=r.task
                WHERE r.source_task=? ORDER BY r.rowid DESC LIMIT 1""",
                (task,),
            ).fetchone()

            if latest and latest["turn_revision"] >= before["revision"]:
                return None
            committed = None
            if latest:
                committed = latest["commit_hash"]
                if not committed:
                    if latest["tree"] == before["committed_tree"]:
                        committed = before["head"]
                    elif latest["tree"] == after.committed_tree:
                        committed = after.head
                    if committed:
                        self.db.execute(
                            "UPDATE change_reviews SET commit_hash=? WHERE task=?",
                            (committed, latest["task"]),
                        )

            if before["tree"] == after.tree or (
                latest and latest["tree"] == after.tree
            ):
                return None

            if latest:
                decided = latest["decided"] or latest["status"] not in (None, "pending")
                separate = (
                    committed or decided or before["tree"] == before["committed_tree"]
                )
                review = (
                    self._create_followup_review(task, before["head"])
                    if separate
                    else latest["task"]
                )
            else:
                proposal = self.db.execute(
                    """SELECT p.status,c.turn_revision FROM proposed_outcomes p
                    LEFT JOIN verdict_contexts c ON c.task=p.task WHERE p.task=?""",
                    (task,),
                ).fetchone()
                # An older client can propose before the stop hook asks.
                if proposal and proposal["turn_revision"] == before["revision"]:
                    return None
                decided = self.db.execute(
                    "SELECT 1 FROM outcomes WHERE task=?", (task,)
                ).fetchone()
                separate = decided or (
                    proposal
                    and (
                        proposal["status"] != "pending"
                        or before["tree"] == before["committed_tree"]
                    )
                )
                review = (
                    self._create_followup_review(task, before["head"])
                    if separate
                    else task
                )

            self.db.execute(
                """INSERT INTO change_reviews(task,source_task,tree,turn_revision,commit_hash)
                VALUES(?,?,?,?,?) ON CONFLICT(task) DO UPDATE SET
                tree=excluded.tree,turn_revision=excluded.turn_revision,commit_hash=excluded.commit_hash""",
                (
                    review,
                    task,
                    after.tree,
                    before["revision"],
                    after.head if after.tree == after.committed_tree else None,
                ),
            )
            self.db.execute(
                "UPDATE review_turns SET requested=1 WHERE session=? AND turn=?",
                (session, before["turn"]),
            )
        return review

    def _create_followup_review(self, task: str, head: str) -> str:
        """Create a review task inside the caller transaction."""
        review = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO tasks SELECT ?,labels,mode FROM tasks WHERE id=?",
            (review, task),
        )
        self.db.execute("INSERT INTO task_heads VALUES(?,?)", (review, head))
        self.db.execute(
            "INSERT INTO task_worktrees VALUES(?,?)", (review, str(self.root))
        )
        self.db.execute("INSERT INTO task_stops VALUES(?,1)", (review,))
        return review

    def _allocate_record_id(self) -> int:
        """Reserve a never-reused ID inside the caller's write transaction."""
        memory = self.db.execute(
            "SELECT max(value,(SELECT coalesce(max(id),0) FROM memories))+1 FROM record_id_sequence WHERE singleton=1"
        ).fetchone()[0]
        self.db.execute(
            "UPDATE record_id_sequence SET value=? WHERE singleton=1", (memory,)
        )
        return int(memory)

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
    ) -> dict[str, Any]:
        """Record a candidate. A proposed check is stored, and only the user runs it.

        A record with a source is one part of a longer document, for example a past
        conversation. A lookup that delivers one part then delivers the other parts too.
        """
        check_submission(text, evidence, kind, example)
        check_source(source, part)

        command = checked_command(check) if check is not None else None
        if scopes is None:
            # A record without scopes takes the domains of the task, so label it first.
            self.label_from_changes(task)
        labels = json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )
        ids = scope_ids(self.nodes, labels["scopes"] if scopes is None else scopes)
        revision = self.head()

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
                self.db.execute(
                    "INSERT INTO search(rowid,text) VALUES(?,?)",
                    (cur.lastrowid, text.strip()),
                )
                if example is not None:
                    self.db.execute(
                        "INSERT INTO examples(memory,proposed) VALUES(?,?)",
                        (cur.lastrowid, example.strip()),
                    )

            row = self.one(
                "SELECT id,status FROM memories WHERE task=? AND text=? AND is_revision=0",
                (task, text.strip()),
            )
            if source is not None:
                # A retry keeps the source that the first call stored.
                self.db.execute(
                    "INSERT OR IGNORE INTO record_sources(memory,source,part) VALUES(?,?,?)",
                    (row["id"], source.strip(), part),
                )
            if command is not None and row["status"] == "candidate":
                # A retry can add a check that the first call left out. It keeps an
                # existing check, and the reply shows the check that the store holds.
                self.db.execute(
                    "INSERT OR IGNORE INTO proposed_checks(memory,command) VALUES(?,?)",
                    (row["id"], json.dumps(command)),
                )

            if command is not None:
                stored = self.db.execute(
                    "SELECT command FROM proposed_checks WHERE memory=?", (row["id"],)
                ).fetchone()
                row["proposed_check"] = json.loads(stored[0]) if stored else None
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
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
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
            self.db.execute(
                "INSERT INTO search(rowid,text) VALUES(?,?)", (candidate, text.strip())
            )
            if example is not None:
                self.db.execute(
                    "INSERT INTO examples(memory,proposed) VALUES(?,?)",
                    (candidate, example.strip()),
                )
            if command is not None:
                self.db.execute(
                    "INSERT INTO proposed_checks(memory,command) VALUES(?,?)",
                    (candidate, json.dumps(command)),
                )
            self.db.execute(
                "INSERT INTO record_sources(memory,source,part) SELECT ?,source,part FROM record_sources WHERE memory=?",
                (candidate, memory),
            )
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
        command = (
            checked_command(improvement["check"])
            if improvement["check"] is not None
            else None
        )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.inspect(memory)
            if record["status"] != "candidate":
                raise ValueError(f"Record {memory} is not a candidate.")
            if record["record_version"] != expected_version:
                raise RecordChangedError(
                    "The record changed. Generate a new improvement proposal."
                )
            check_submission(text, evidence, record["kind"], example)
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
    ) -> dict[str, Any]:
        """Change a record. With expect, refuse when another process changed its status."""
        if expected_version is not None and (
            not isinstance(expected_version, str) or not expected_version
        ):
            raise ValueError("Supply the assessed record version.")
        indexed = None
        if operation in ("verify", "restore"):
            # Embed outside the write transaction. The record can only become active here.
            before = self.inspect(memory)
            if example is not None and example.strip():
                before = {**before, "example": example.strip()}
            text = vector_text(before)
            vectors = embed([text])
            indexed = (text, vectors[0]) if vectors else None

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.inspect(memory)
            if expect is not None and (row is None or row["status"] != expect):
                raise ValueError(f"The record is no longer {expect}.")
            if (
                expected_version is not None
                and row["record_version"] != expected_version
            ):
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
                    raise ValueError(
                        "Verification needs evidence and an eligible record."
                    )
                if replaces is not None:
                    old = self.inspect(replaces)
                    if replaces == memory or old["status"] != "active":
                        raise ValueError(
                            "Select a different active record to supersede."
                        )
                    self.db.execute(
                        "UPDATE memories SET status='superseded',replaced_by=? WHERE id=?",
                        (memory, replaces),
                    )

                self.db.execute(
                    "UPDATE memories SET status='active',proof=? WHERE id=?",
                    (proof, memory),
                )
            elif operation == "scope":
                self.db.execute(
                    "UPDATE memories SET scopes=? WHERE id=?",
                    (json.dumps(scope_ids(self.nodes, scopes)), memory),
                )
            elif operation in ("pin", "unpin"):
                self.db.execute(
                    "UPDATE memories SET pinned=? WHERE id=?",
                    (operation == "pin", memory),
                )
            elif operation == "forget" and row["status"] in ("active", "candidate"):
                self.db.execute(
                    "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                    (memory,),
                )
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
            if replaces is not None and operation == "verify":
                self._drop_vector(replaces)
            if operation == "forget":
                self._drop_vector(memory)
            elif indexed is not None:
                self._put_vector(memory, *indexed)

            return self.inspect(memory)

    def _restored_record_status(self, record: dict[str, Any]) -> str:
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
                and row["previous"] not in ("active", "superseded")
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
                "checks",
                "proposed_checks",
                "proposed_reviews",
                "record_review_history",
                "record_sources",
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
                "record_sources",
                "vectors",
                "vector_sources",
            ):
                if table in tables:
                    self.db.execute(f"DELETE FROM {table} WHERE memory=?", (memory,))
            self.db.execute("DELETE FROM search WHERE rowid=?", (memory,))
            self.db.execute("DELETE FROM memories WHERE id=?", (memory,))
        return {"memory": memory, "deleted": True}

    def _families(self, ids: Iterable[str]) -> set[str]:
        """Return the family of each domain: its parent, or the domain without a parent."""
        return {self.nodes.get(k, {}).get("parent") or k for k in ids}

    def _rank(
        self,
        query: str,
        scopes: Iterable[str],
        use_domains: bool,
        procedure: bool,
        focused: bool = False,
        requested: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        scored = self._scored_rank(
            query, scopes, use_domains, procedure, focused, requested
        )
        return [record for _, record in scored]

    def _scored_rank(
        self,
        query: str,
        scopes: Iterable[str],
        use_domains: bool,
        procedure: bool,
        focused: bool = False,
        requested: Collection[str] = (),
    ) -> list[tuple[RankKey, dict[str, Any]]]:
        """Return the ranked records, best first, each with its rank key."""
        tokens = terms(scope_text(query) if focused else query)
        references = reference_ids(query)
        tokens = [
            w for w in tokens if len(w) > 1 and (not focused or w not in STOP_WORDS)
        ][:160]

        # Include reference components even when a long request exceeds the prose limit.
        reference_terms = [w for ref in sorted(references) for w in terms(ref)]
        words = list(dict.fromkeys(reference_terms + tokens))[:80]
        wanted_words = set(words)

        # Group an English plural only when the query supplies its exact singular.
        roots = {
            w: w[:-1] if w.endswith("s") and w[:-1] in wanted_words else w
            for w in words
        }

        phrases = set(zip(tokens, tokens[1:]))
        hits = {}
        rows = {}

        if words:
            match = " OR ".join('"' + w + '"' for w in words)
            for i, r in enumerate(
                self.db.execute(
                    RECORDS
                    + """ JOIN search ON search.rowid=m.id
                       WHERE search MATCH ? AND m.status='active' ORDER BY rank,search.rowid""",
                    (match,),
                )
            ):
                hits[r["id"]] = 1 / (i + 1)
                rows[r["id"]] = r

        wanted = set(scopes) - {"unknown", "project"}
        eligible_scopes = set(requested)
        if eligible_scopes:
            eligible_scopes.update(self._families(requested))
            eligible_scopes.update(
                s for s, node in self.nodes.items() if node.get("parent") in requested
            )

        scoped = set(eligible_scopes)
        if use_domains and wanted:
            families = self._families(wanted)
            scoped.update(k for k in self.nodes if self._families([k]) & families)

        if scoped:
            for r in self.db.execute(
                RECORDS
                + """ WHERE m.status='active' AND EXISTS(
                SELECT 1 FROM json_each(m.scopes) WHERE value IN (SELECT value FROM json_each(?)))""",
                (json.dumps(sorted(scoped)),),
            ):
                rows[r["id"]] = r

        common = {}
        active_count = None
        ranked = []
        for r in rows.values():
            ids = set(json.loads(r["scopes"]))
            exact = wanted & ids
            related = self._families(wanted) & self._families(ids)
            score = hits.get(r["id"], 0)
            matched_refs = (
                references.intersection(reference_ids(r["example"]))
                if references and r["example"]
                else set()
            )

            if focused and score:
                content = [
                    w
                    for w in terms(r["text"] + " " + (r["example"] or ""))
                    if w not in STOP_WORDS and len(w) > 1
                ]
                shared = wanted_words.intersection(content)

                if (
                    not matched_refs
                    and len(words) > 2
                    and not ids & eligible_scopes
                    and not (use_domains and (exact or related))
                ):
                    informative = {roots[w] for w in shared - INSTRUCTION_WORDS}
                    if shared and not informative:
                        continue
                    if len(informative) == 1:
                        word = next(iter(informative))
                        if word not in common:
                            variants = [w for w in words if roots[w] == word]
                            n = self.db.execute(
                                """SELECT count(*) FROM search JOIN memories ON id=search.rowid
                            WHERE search MATCH ? AND status='active'""",
                                (" OR ".join('"' + w + '"' for w in variants),),
                            ).fetchone()[0]
                            if active_count is None:
                                active_count = self.db.execute(
                                    "SELECT count(*) FROM memories WHERE status='active'"
                                ).fetchone()[0]
                            common[word] = n >= 2 and n * 4 >= active_count
                        if common[word]:
                            continue

                coverage = len(shared) + len(
                    phrases.intersection(zip(content, content[1:]))
                )
                score = (coverage + score / 2) / len(words)

            if use_domains and (exact or related):
                score += 2 if exact else 0.65
            if score or ids & eligible_scopes:
                bonus = int(procedure and r["kind"] == "procedure")
                ranked.append((len(matched_refs), score + bonus, r["id"], dict(r)))

        # Identical evidence can enter the store from independent tasks.
        unique: dict[
            tuple[str, str, str, str | None], tuple[RankKey, dict[str, Any]]
        ] = {}
        for refs, score, _, record in sorted(ranked, reverse=True):
            key = (record["kind"], record["scopes"], record["text"], record["example"])
            unique.setdefault(key, ((refs, score), record))

        return list(unique.values())

    def _credited(
        self, task_state: str, available: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        # Attribute one verified outcome per task and action. Ignore searches after that verdict.
        rows = self.db.execute(
            """WITH credited AS (
            SELECT DISTINCT e.task,e.action,o.success,c.uncached FROM events e
            JOIN outcomes o ON o.task=e.task LEFT JOIN costs c ON c.task=e.task
            WHERE e.state=? AND (SELECT count(*) FROM events prev
                WHERE prev.task=e.task AND prev.seq<=e.seq)<=o.steps)
            SELECT action,count(*) AS n,avg(success) AS rate,
                CASE WHEN count(uncached)=count(*) THEN avg(uncached) END AS cost
            FROM credited GROUP BY action""",
            (task_state,),
        )
        return {r["action"]: dict(r) for r in rows if r["action"] in available}

    def _adaptive_action(self, task_state: str, available: Sequence[str]) -> str:
        return ucb_action(self._credited(task_state, available), available)

    def _select(
        self,
        ranked: list[dict[str, Any]],
        count: int,
        cover: Sequence[str],
        budget_bytes: int | None = None,
    ) -> list[dict[str, Any]]:
        budget = recall_token_budget() if budget_bytes is None else budget_bytes

        def fit(order: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
            kept: list[dict[str, Any]] = []
            remaining = budget
            for record in order:
                if len(kept) >= limit:
                    break
                cost = delivery_cost(record)
                if cost <= remaining:
                    kept.append(record)
                    remaining -= cost
            return kept

        if not cover:
            return fit(ranked, count)

        candidates: list[tuple[dict[str, Any], set[str], set[str], int]] = []
        for record in ranked:
            ids = set(json.loads(record["scopes"]))
            direct = ids.intersection(cover)
            related = {
                s
                for s in cover
                if (
                    self.nodes.get(s, {}).get("parent") in ids
                    and self.nodes[s]["parent"] not in cover
                )
                or any(
                    self.nodes.get(i, {}).get("parent") == s and i not in cover
                    for i in ids
                )
            }
            if direct or related:
                candidates.append(
                    (record, direct, direct | related, delivery_cost(record))
                )

        def select_scopes(
            options: list[tuple[dict[str, Any], set[str], set[str], int]],
        ) -> tuple[list[dict[str, Any]], set[str]]:
            selected = []
            covered: set[str] = set()
            remaining = budget

            for scope in cover:
                if scope in covered:
                    continue
                choices = [
                    item
                    for item in options
                    if scope in item[2] and item[3] <= remaining
                ]
                if choices:
                    record, _, applies, cost = next(
                        (item for item in choices if scope in item[1]), choices[0]
                    )
                    selected.append(record)
                    covered.update(applies)
                    remaining -= cost

            return selected, covered

        selected, covered = select_scopes(candidates)
        if selected and len(covered) < len(cover):
            # A long first rule can crowd out another domain. Try a smaller complete set.
            compact = sorted(candidates, key=lambda item: item[3] / len(item[2]))
            alternative, covered_alternative = select_scopes(compact)
            if len(covered_alternative) > len(covered):
                return alternative

        return selected or fit(ranked, count)

    def _replay(self, result: dict[str, Any], mode: str) -> RecallResult:
        # Preserve the historical event. A retried delivery must use current verified evidence.
        refreshed = []
        for previous in result["records"]:
            if not self.db.execute(
                "SELECT 1 FROM memories WHERE id=?", (previous["id"],)
            ).fetchone():
                continue
            record = self.inspect(previous["id"])
            while record["replaced_by"] and record["status"] in (
                "superseded",
                "forgotten",
            ):
                if not self.db.execute(
                    "SELECT 1 FROM memories WHERE id=?", (record["replaced_by"],)
                ).fetchone():
                    break
                record = self.inspect(record["replaced_by"])
            if record["status"] != "active":
                continue
            current = {
                k: record[k] for k in ("id", "text", "kind", "scopes", "revision")
            }
            if "example" in previous or record["example"] is not None:
                current["example"] = record["example"]
            if current not in refreshed:
                refreshed.append(current)

        # A delivery that holds source parts had the larger budget of a source delivery.
        sourced = self._record_sources([r["id"] for r in refreshed])
        budget = SOURCE_DELIVERY_BYTES if sourced else None
        refreshed = self._select(refreshed, len(refreshed), [], budget)
        result["mode"] = mode
        return cast(RecallResult, {**result, "records": refreshed})

    def _lookup_scopes(
        self, labels: dict[str, Any], query: str, seq: int
    ) -> tuple[list[str], list[str], list[str]]:
        """Return the scopes, the cover scopes, and the preferred scopes of one lookup."""
        scopes = labels["scopes"]
        requested = labels.get("requested_scopes", [])
        tagged = tagged_scopes(query, self.nodes)
        if seq:
            # Use the new search terms. A follow-up can cross the initial task boundary.
            scopes = tagged or rule_labels(query, self.nodes)[1]
            requested = scopes
        cover = requested if len(requested) > 1 else []
        prefer = cover or [s for s in tagged or () if s not in ("unknown", "project")]
        return scopes, cover, prefer

    def _fallback_can_run(self, labels: dict[str, Any], query: str) -> bool:
        """Whether the vector fallback can run on the first lookup of a domain-mode task.

        It runs only when the shipped ranking finds nothing and the guard does not block it.
        This check reads the store outside the write transaction, so the query is embedded
        only when the vector search can deliver a record.
        """
        scopes, _, prefer = self._lookup_scopes(labels, query, 0)
        if self._rank(query, scopes, True, False, True, prefer):
            return False
        return not self._shares_informative_word(query)

    def recall(
        self, task: str, query: str, event: str | None = None, stuck: bool = False
    ) -> RecallResult:
        if not query.strip():
            raise ValueError("Supply a recall query.")

        event = event or uuid.uuid4().hex
        query_vector = None

        if not stuck:
            # The vector fallback applies to the first lookup of a domain-mode task. Embed
            # outside the write transaction, and check the conditions again inside it. If
            # another process changes the records between the two checks, this lookup has
            # no query vector and delivers no fallback record.
            first = self.db.execute(
                """SELECT mode,labels FROM tasks WHERE id=? AND NOT EXISTS(
                SELECT 1 FROM events WHERE task=tasks.id)""",
                (task,),
            ).fetchone()
            if (
                first
                and first[0] == MODE
                and self._fallback_can_run(json.loads(first[1]), query)
            ):
                vectors = embed([query[:2000]])
                query_vector = vectors[0] if vectors else None

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            t = self.one("SELECT * FROM tasks WHERE id=?", (task,))
            prior = self.db.execute(
                "SELECT result FROM events WHERE task=? AND event=?", (task, event)
            ).fetchone()

            if t["mode"] != MODE:
                raise ValueError(
                    f"Task {task} uses the {t['mode']} mode, which mem-construct no longer "
                    "supports. Start a new task."
                )
            if prior:
                return self._replay(json.loads(prior[0]), t["mode"])

            labels, mode = json.loads(t["labels"]), t["mode"]
            seq = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))[
                "n"
            ]
            size = self.one("SELECT count(*) AS n FROM memories WHERE status='active'")[
                "n"
            ]
            scopes, cover, prefer = self._lookup_scopes(labels, query, seq)
            parts = [labels["kind"], min(seq, 2), bool(stuck), min(size // 10, 5)]
            state = json.dumps(parts + [mode, bool(cover)])

            scored = self._scored_rank(query, scopes, True, False, True, prefer)
            candidates = [record for _, record in scored]
            available = ["recall1", "recall2", "recall3"]
            if any(r["kind"] == "procedure" for r in candidates):
                available.append("procedure")
            if stuck:
                available.append("retry")
            if not cover and (seq or stuck):
                dup = self.db.execute("""SELECT min(id) AS keep,max(id) AS drop_id FROM memories
                     LEFT JOIN examples ON memory=id WHERE status='active' AND pinned=0
                     GROUP BY text,scopes,kind,verified HAVING count(*)>1 LIMIT 1""").fetchone()
                if dup:
                    available.append("consolidate")
                stale = self.db.execute(
                    "SELECT id FROM memories WHERE status='superseded' AND pinned=0 LIMIT 1"
                ).fetchone()
                if stale:
                    available.append("forget")
            available.append("skip")

            if cover:
                action = "cover"
            elif not seq and not stuck and candidates:
                # The first lookup sends the best ranked record and the records within
                # the margin, with no policy choice. It skips only when the shipped
                # ranking finds no record.
                action = FIRST_LOOKUP_ACTION
            elif not seq and not stuck:
                action = "skip"
            else:
                if stuck:
                    available.remove("retry")
                    available.insert(0, "retry")
                action = self._adaptive_action(state, available)

            if action == "consolidate":
                self.db.execute(
                    "UPDATE memories SET status='superseded',replaced_by=? WHERE id=?",
                    tuple(dup),
                )
                self._drop_vector(dup[1])
            if action == "forget":
                self.db.execute(
                    "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                    (stale[0],),
                )
                self._drop_vector(stale[0])

            ranked = candidates
            if action == "retry" and not candidates:
                initial = self.db.execute(
                    "SELECT result FROM events WHERE task=? ORDER BY seq LIMIT 1",
                    (task,),
                ).fetchone()
                if initial:
                    retry_query = query + " " + json.loads(initial[0]).get("query", "")
                    ranked = self._rank(retry_query, scopes, True, False, True)
            if action in ("procedure", "forget", "consolidate"):
                ranked = self._rank(query, scopes, True, action == "procedure", True)
            if action == "retry" and seq and ranked:
                seen = {
                    r[0]
                    for r in self.db.execute(
                        """SELECT DISTINCT value FROM events,json_each(events.records)
                    WHERE task=?""",
                        (task,),
                    )
                }
                fresh = [r for r in ranked if r["id"] not in seen]
                last = json.loads(
                    self.one(
                        "SELECT result FROM events WHERE task=? ORDER BY seq DESC LIMIT 1",
                        (task,),
                    )["result"]
                )
                if terms(last["query"]) == terms(query):
                    ranked = fresh or ranked
                elif ranked[0]["id"] in seen and fresh:
                    ranked = [ranked[0], *fresh]

            count = {"recall1": 1, "recall3": 3, "cover": 1, "skip": 0}.get(action, 2)
            records = self._select(ranked, count, prefer) if count else []
            if not seq and action == FIRST_LOOKUP_ACTION:
                keys = {record["id"]: key for key, record in scored}
                kept = within_margin([keys[r["id"]] for r in records], FIRST_LOOKUP_MARGIN)
                records = [records[i] for i in kept]

            vector_scores: dict[str, float] = {}
            if (
                query_vector is not None
                and not seq
                and not candidates
                and not self._shares_informative_word(query)
            ):
                # The shipped ranking found nothing. Deliver the nearest record above the cutoff.
                records, vector_scores = self._vector_fallback(query_vector)
            records = self._deliver_sources(records)

            result: RecallResult = {
                "task": task,
                "event": event,
                "action": action,
                "query": query[:2000],
                "scopes": scopes,
                "records": records,
                "mode": mode,
            }
            if vector_scores:
                result["vector_scores"] = vector_scores

            # The hook records its turn before its lookup. A later prompt of a long
            # session can change the topic, so only an agent recall relabels a task.
            from_hook = self.db.execute(
                "SELECT 1 FROM host_turns WHERE task=? AND turn=?", (task, event)
            ).fetchone()
            if seq and not from_hook and takes_lookup_domains(labels, scopes):
                # A first prompt such as an issue key names no domain. The task takes the
                # domains of the first agent recall that names them, with words or a tag.
                tagged = tagged_scopes(query, self.nodes) is not None
                source = RECALL_TAG_SOURCE if tagged else RECALL_SOURCE
                relabeled = {**labels, "scopes": scopes, "scope_source": source}
                self.db.execute(
                    "UPDATE tasks SET labels=? WHERE id=?",
                    (json.dumps(relabeled), task),
                )

            # The report separates a miss from a lookup that had no record to find.
            self.db.execute(
                "INSERT INTO lookup_coverage(task,event,in_scope_records) VALUES(?,?,?)",
                (task, event, self._count_in_scope_records(scopes)),
            )
            self.db.execute(
                "INSERT INTO events(task,event,state,action,records,result) VALUES(?,?,?,?,?,?)",
                (
                    task,
                    event,
                    state,
                    action,
                    json.dumps([r["id"] for r in records]),
                    json.dumps(result),
                ),
            )

            return result

    def _record_sources(self, memories: Sequence[int]) -> dict[int, str]:
        """Return the source of each record that has one."""
        found = self.db.execute(
            """SELECT memory,source FROM record_sources
            WHERE memory IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(memories)),),
        )
        return {memory: source for memory, source in found}

    def _deliver_sources(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add the other parts of each delivered source, and the parts of a linked source.

        The delivered records stay first. Then each source adds its other active parts, in
        part order, while the delivery fits SOURCE_DELIVERY_BYTES. A part that does not fit
        is skipped, and a smaller later part can still fit. Then the source that the first
        source links to, for example a later conversation that amends it, adds its parts.
        """
        placed = self._record_sources([r["id"] for r in records])
        if not placed:
            return records

        parts: dict[str, list[dict[str, Any]]] = {}
        for row in self.db.execute(SOURCE_RECORDS):
            record = dict(row)
            parts.setdefault(record.pop("source"), []).append(record)

        delivered = list(records)
        sources = list(
            dict.fromkeys(placed[r["id"]] for r in records if r["id"] in placed)
        )
        for source in sources:
            delivered = add_fitting_parts(delivered, parts.get(source, []))

        first = placed.get(records[0]["id"])
        if first is not None:
            texts = {
                source: "\n".join(record["text"] for record in pieces)
                for source, pieces in parts.items()
            }
            linked = linked_source(first, texts)
            if linked is not None:
                delivered = add_fitting_parts(delivered, parts[linked])
        return delivered

    def _count_in_scope_records(self, scopes: Sequence[str]) -> int:
        """Count the active records that the lookup can find by its scopes.

        A lookup with domains can find the records of their families. A lookup without a
        domain searches the whole store, so it can find each active record.
        """
        wanted = self._families(set(scopes) - {"unknown", "project"})
        if not wanted:
            return self.one("SELECT count(*) AS n FROM memories WHERE status='active'")[
                "n"
            ]

        in_family = wanted | {k for k in self.nodes if self._families([k]) & wanted}
        return self.db.execute(
            """SELECT count(*) FROM memories m WHERE m.status='active' AND EXISTS(
            SELECT 1 FROM json_each(m.scopes) WHERE value IN (SELECT value FROM json_each(?)))""",
            (json.dumps(sorted(in_family)),),
        ).fetchone()[0]

    def head(self) -> str:
        try:
            return git(self.root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            return "unborn"

    def save_active_check(
        self, memory: int, command: list[str], *, expected_version: str
    ) -> dict[str, Any]:
        """Save a successful check without replacing an active record's proof."""
        checked = checked_command(command)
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
        with self.db:
            self.db.execute(
                """INSERT INTO checks(memory,command,revision) VALUES(?,?,?)
                ON CONFLICT(memory) DO UPDATE SET command=excluded.command,revision=excluded.revision""",
                (memory, json.dumps(command), self.head()),
            )

    def stored_checks(self, memories: Iterable[int] = ()) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """SELECT c.memory,c.command,c.revision FROM checks c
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
            }
            for r in rows
            if not wanted or r["memory"] in wanted
        ]

    def report(self) -> dict[str, dict[str, object]]:
        """Summarize how the agents used this store, from the first task to now."""
        # One read transaction gives all counts from the same snapshot.
        with self.db:
            self.db.execute("BEGIN")
            return self._report()

    def _verdict_proposal_counts(self) -> dict[str, object]:
        """Count proposed verdicts by status, and how often the user agreed."""
        counts = dict(
            self.db.execute(
                "SELECT status,count(*) FROM proposed_outcomes GROUP BY status"
            ).fetchall()
        )
        decided = sum(counts.get(s, 0) for s in ("confirmed", "changed", "rejected"))
        return {
            "pending": counts.get("pending", 0),
            "confirmed": counts.get("confirmed", 0),
            "changed": counts.get("changed", 0),
            "rejected": counts.get("rejected", 0),
            "agreement_rate": round(counts.get("confirmed", 0) / decided, 3)
            if decided
            else None,
        }

    def _report(self) -> dict[str, dict[str, object]]:
        def count(sql: str) -> int:
            return self.db.execute(sql).fetchone()[0]

        task_rows = self.db.execute("SELECT id,labels FROM tasks").fetchall()
        task_ids = [row[0] for row in task_rows]
        labels = [json.loads(row[1]) for row in task_rows]

        domains: dict[str, int] = {}
        for label in labels:
            for scope in label.get("scopes", []):
                domains[scope] = domains.get(scope, 0) + 1

        # The hook writes host_turns, and its event ID is the turn. The agent writes
        # the other events through the recall tool of the MCP server.
        events = self.db.execute(
            # Two sessions of one MEMORY_TASK can send the same turn ID, and they
            # share one event. EXISTS counts that event once.
            """SELECT e.task,e.records,EXISTS(SELECT 1 FROM host_turns h
            WHERE h.task=e.task AND h.turn=e.event) AS hook,
            l.in_scope_records FROM events e
            LEFT JOIN lookup_coverage l ON l.task=e.task AND l.event=e.event"""
        ).fetchall()
        hook = [row for row in events if row["hook"]]
        searches = [row for row in events if not row["hook"]]
        # A lookup from a store older than lookup_coverage has no count.
        covered = [row for row in hook if row["in_scope_records"] is not None]
        in_scope = [row for row in covered if row["in_scope_records"]]
        misses = [row for row in in_scope if not json.loads(row["records"])]

        first_queries = dict(
            self.db.execute(
                """SELECT task,json_extract(result,'$.query') FROM events
                WHERE seq IN (SELECT min(seq) FROM events GROUP BY task)"""
            ).fetchall()
        )
        no_domain_tasks = [
            task
            for task, label in zip(task_ids, labels)
            if label.get("scopes") == ["unknown"]
        ]
        by_scope_source: dict[str, int] = {}
        for label in labels:
            source = label.get("scope_source") or NO_SCOPE_SOURCE
            by_scope_source[source] = by_scope_source.get(source, 0) + 1
        issue_tasks = {
            task for task in task_ids if issue_key(first_queries.get(task) or "")
        }
        # The hook asks for the issue text when the first prompt named no domain.
        issue_requests = [
            task
            for task, label in zip(task_ids, labels)
            if task in issue_tasks and not prompt_named_domain(label)
        ]
        worked = {
            row[0]
            for row in self.db.execute("SELECT task FROM task_stops WHERE worked=1")
        }
        worked_with_issue_key = (worked - self._dismissed_tasks()) & issue_tasks

        # A changed-files label confirms a provisional label in the same family.
        provisional_confirmed = dict.fromkeys(PROVISIONAL_SCOPE_SOURCES, 0)
        provisional_replaced = dict.fromkeys(PROVISIONAL_SCOPE_SOURCES, 0)
        prompt_label_disagreed = 0
        for label in labels:
            families = self._families(label["scopes"])
            if "provisional_scopes" in label:
                shared = families & self._families(label["provisional_scopes"])
                counts = provisional_confirmed if shared else provisional_replaced
                source = label["provisional_source"]
                counts[source] += 1
            changed = label.get("changed_scopes")
            if changed and not families & self._families(changed):
                prompt_label_disagreed += 1

        delivered: set[int] = set()
        for row in events:
            delivered.update(json.loads(row["records"]))

        per_task: dict[str, int] = {}
        for row in searches:
            per_task[row["task"]] = per_task.get(row["task"], 0) + 1

        statuses = dict(
            self.db.execute(
                "SELECT status,count(*) FROM memories GROUP BY status"
            ).fetchall()
        )

        active = {
            row[0]
            for row in self.db.execute("SELECT id FROM memories WHERE status='active'")
        }

        accepted = count("SELECT count(*) FROM memories WHERE proof IS NOT NULL")
        rejected = count(
            "SELECT count(*) FROM memories WHERE status='forgotten' AND previous='candidate'"
        )

        verdicts = dict(
            self.db.execute(
                "SELECT success,count(*) FROM outcomes GROUP BY success"
            ).fetchall()
        )
        aliases = dict(
            self.db.execute(
                "SELECT status,count(*) FROM alias_proposals GROUP BY status"
            ).fetchall()
        )

        return {
            "tasks": {
                "total": len(labels),
                "from_hook": count("SELECT count(DISTINCT task) FROM host_turns"),
                "prompts": count("SELECT count(*) FROM host_turns"),
                "no_domain": domains.get("unknown", 0),
                "no_domain_with_issue_key": len(
                    issue_tasks.intersection(no_domain_tasks)
                ),
                "domains_from_recall": sum(
                    1
                    for label in labels
                    if label.get("scope_source") in PROVISIONAL_SCOPE_SOURCES
                ),
                "by_scope_source": dict(sorted(by_scope_source.items())),
                "issue_requests_sent": len(issue_requests),
                "issue_requests_followed": sum(
                    1 for task in issue_requests if per_task.get(task)
                ),
                "worked_with_issue_key": len(worked_with_issue_key),
                "worked_with_issue_key_no_domain": len(
                    worked_with_issue_key.intersection(no_domain_tasks)
                ),
                "provisional_confirmed": provisional_confirmed,
                "provisional_replaced": provisional_replaced,
                "prompt_label_disagreed": prompt_label_disagreed,
                "by_domain": dict(
                    sorted(domains.items(), key=lambda item: (-item[1], item[0]))
                ),
            },
            "retrieval": {
                "hook_lookups": len(hook),
                "hook_lookups_with_records": sum(
                    1 for row in hook if json.loads(row["records"])
                ),
                "hook_lookups_counted": len(covered),
                "hook_lookups_with_in_scope_records": len(in_scope),
                "hook_misses": len(misses),
                "agent_searches": len(searches),
                "tasks_with_repeat_searches": sum(
                    1 for n in per_task.values() if n > 1
                ),
                "active_records_never_delivered": len(active - delivered),
            },
            "records": {
                "by_status": {status: statuses.get(status, 0) for status in STATUSES},
                "accepted": accepted,
                "rejected": rejected,
                "acceptance_rate": round(accepted / (accepted + rejected), 3)
                if accepted + rejected
                else None,
                "without_domain": count(
                    """SELECT count(*) FROM memories
                    WHERE status IN ('candidate','active') AND scopes='["unknown"]'"""
                ),
                "active_with_check": count(
                    """SELECT count(*) FROM checks c JOIN memories m ON m.id=c.memory
                    WHERE m.status='active'"""
                ),
            },
            "reminders": {
                "sent": count("SELECT count(*) FROM submit_reminders"),
                # The hook sends a reminder only to a task without a record, so each
                # record of such a task came after its reminder.
                "with_submission": count(
                    """SELECT count(*) FROM submit_reminders r
                    WHERE EXISTS(SELECT 1 FROM memories m WHERE m.task=r.task)"""
                ),
            },
            "verdict_proposals": self._verdict_proposal_counts(),
            "outcomes": {
                "judged": sum(verdicts.values()),
                "passed": verdicts.get(1, 0),
                "failed": verdicts.get(0, 0),
            },
            "aliases": {
                status: aliases.get(status, 0)
                for status in ("pending", "accepted", "rejected")
            },
        }

    def utility(self) -> list[dict[str, Any]]:
        """Count the judged tasks that received each record before their verdict."""
        verdicts = {
            r["task"]: (bool(r["success"]), r["steps"])
            for r in self.db.execute("SELECT task,success,steps FROM outcomes")
        }

        delivered: dict[int, set[str]] = {}
        position: dict[str, int] = {}
        for r in self.db.execute("SELECT task,records FROM events ORDER BY task,seq"):
            position[r["task"]] = position.get(r["task"], 0) + 1
            verdict = verdicts.get(r["task"])
            # A search after the verdict did not influence that verdict.
            if verdict and position[r["task"]] > verdict[1]:
                continue
            for memory in json.loads(r["records"]):
                delivered.setdefault(memory, set()).add(r["task"])

        result = []
        for r in self.db.execute(
            "SELECT id,kind,status,text FROM memories ORDER BY id"
        ):
            tasks = delivered.get(r["id"], set())
            passed = sum(1 for t in tasks if verdicts.get(t, (None,))[0] is True)
            failed = sum(1 for t in tasks if verdicts.get(t, (None,))[0] is False)
            result.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "status": r["status"],
                    "text": r["text"][:120],
                    "tasks": len(tasks),
                    "passed": passed,
                    "failed": failed,
                    "unjudged": len(tasks) - passed - failed,
                    "pass_rate": round(passed / (passed + failed), 3)
                    if passed + failed
                    else None,
                }
            )

        return result

    def _dismissed_tasks(self) -> set[str]:
        """Return the tasks that need no verdict.

        The user dismissed them, or they are chat-only. A chat-only task is dismissed
        until the user restores it.
        """
        return {row[0] for row in self.db.execute(DISMISSED_TASKS)}

    def _chat_only_tasks(self) -> set[str]:
        """Return the tasks that ended turns and never changed or committed files."""
        return {
            row[0]
            for row in self.db.execute("SELECT task FROM task_stops WHERE worked=0")
        }

    def task_summary(self, task: str) -> TaskSummary | None:
        row = self.db.execute(
            "SELECT * FROM task_summaries WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            return None
        return cast(
            TaskSummary,
            {
                **json.loads(row["content"]),
                "revision": row["revision"],
                "covered_turn": row["covered_turn"],
            },
        )

    def update_task_summary(
        self,
        task: str,
        summary: TaskSummaryContent,
        covered_turn: str | None = None,
        *,
        expected_revision: int | None = None,
        supersede_pending: bool = False,
    ) -> TaskSummary:
        """Replace the task summary without creating a retrieval record."""
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("Supply a nonnegative expected summary revision.")
        if type(supersede_pending) is not bool:
            raise ValueError("Supply a boolean pending-assessment option.")
        reassessment_root = self._task_worktree(task) if supersede_pending else None
        if reassessment_root is not None:
            try:
                self._validate_worktree(reassessment_root)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ValueError("The assessment worktree is unavailable.") from exc
        text_fields = ("title", "goal", "current_state")
        list_fields = ("decisions", "changes", "validation", "remaining")
        if set(summary) != {*text_fields, *list_fields}:
            raise ValueError("Supply all task summary fields.")
        for key in text_fields:
            value = summary[key]  # type: ignore[literal-required]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Supply nonempty text for {key}.")
        for key in list_fields:
            value = summary[key]  # type: ignore[literal-required]
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise ValueError(f"Supply a list of nonempty strings for {key}.")
        if covered_turn is not None and (
            not isinstance(covered_turn, str) or not covered_turn.strip()
        ):
            raise ValueError("Supply a nonempty covered turn identifier.")
        if covered_turn is not None and len(covered_turn) > TASK_COVERED_TURN_MAX_CHARS:
            raise ValueError(
                f"Limit the covered turn identifier to {TASK_COVERED_TURN_MAX_CHARS} characters."
            )
        content = json.dumps(summary, sort_keys=True)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            previous = self.task_summary(task)
            revision = previous["revision"] if previous else 0
            if expected_revision is not None and expected_revision != revision:
                raise SummaryChangedError(
                    "The task summary changed. Generate a new summary proposal."
                )
            if supersede_pending:
                if self.db.execute(
                    "SELECT 1 FROM outcomes WHERE task=?", (task,)
                ).fetchone():
                    raise ValueError(f"Task {task} already has a verdict.")
                if self._task_worktree(task) != reassessment_root:
                    raise ValueError(
                        "The assessment worktree changed. Generate a new summary proposal."
                    )
            unchanged = (
                previous is not None
                and all(previous.get(key) == value for key, value in summary.items())
                and previous["covered_turn"] == covered_turn
            )
            next_revision = previous["revision"] + int(not unchanged) if previous else 1
            serialized = json.dumps(
                {**summary, "revision": next_revision, "covered_turn": covered_turn},
                sort_keys=True,
                ensure_ascii=False,
            )
            if len(serialized) > TASK_SUMMARY_MAX_CHARS:
                raise ValueError(
                    f"Limit the serialized task summary to {TASK_SUMMARY_MAX_CHARS} characters."
                )
            self.db.execute(
                """INSERT INTO task_summaries VALUES(?,1,?,?) ON CONFLICT(task)
                DO UPDATE SET revision=task_summaries.revision+1, content=excluded.content,
                covered_turn=excluded.covered_turn
                WHERE task_summaries.content!=excluded.content
                OR task_summaries.covered_turn IS NOT excluded.covered_turn""",
                (task, content, covered_turn),
            )
            if supersede_pending:
                self._supersede_pending_verdict(task)
            result = self.task_summary(task)
            assert result is not None
        return result

    def _supersede_pending_verdict(self, task: str) -> None:
        """Archive a pending assessment inside the summary transaction."""
        pending = self.db.execute(
            "SELECT 1 FROM proposed_outcomes WHERE task=? AND status='pending'", (task,)
        ).fetchone()
        if not pending:
            return
        self._archive_verdict(
            task, "Superseded by an applied task summary.", status="superseded"
        )
        self.db.execute(
            "INSERT OR IGNORE INTO task_worktrees VALUES(?,?)",
            (task, str(self._task_worktree(task))),
        )
        self.db.execute("DELETE FROM verdict_contexts WHERE task=?", (task,))
        self.db.execute("DELETE FROM proposed_outcomes WHERE task=?", (task,))

    def _task_worktree(self, task: str) -> Path:
        row = self.db.execute(
            "SELECT root FROM task_worktrees WHERE task=?", (task,)
        ).fetchone()
        if row is None:
            row = self.db.execute(
                "SELECT root FROM verdict_contexts WHERE task=? AND root IS NOT NULL",
                (task,),
            ).fetchone()
        return Path(row["root"]) if row else self.root

    def _validate_worktree(self, root: Path) -> None:
        if not root.is_absolute() or git_common_dir(root) != git_common_dir(self.root):
            raise ValueError("The assessment worktree belongs to another repository.")

    def assessment_context(self, task: str) -> AssessmentContext:
        return self._assessment_context(task, self.task_summary(task))

    def _assessment_context(
        self, task: str, summary: TaskSummary | None
    ) -> AssessmentContext:
        root = self._task_worktree(task)
        self._validate_worktree(root)
        review = self.db.execute(
            "SELECT turn_revision,commit_hash FROM change_reviews WHERE task=?", (task,)
        ).fetchone()
        if review:
            turn = review["turn_revision"]
            tree = (
                git(root, "rev-parse", f"{review['commit_hash']}^{{tree}}")
                if review["commit_hash"]
                else worktree_content(root).tree
            )
            snapshot = f"tree:{tree}"
        else:
            turn = self.db.execute(
                "SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?", (task,)
            ).fetchone()[0]
            snapshot = code_snapshot(root)
        return AssessmentContext(
            summary_revision=summary["revision"] if summary else 0,
            code_snapshot=snapshot,
            turn_revision=turn,
            worktree_root=str(root),
        )

    def _verdict_snapshots(self, task: str | None = None) -> dict[str, str | None]:
        snapshots: dict[str, str | None] = {}
        cache: dict[tuple[str, bool, str | None], str | None] = {}
        rows = self.db.execute(
            """SELECT c.task,c.code_snapshot,coalesce(c.root,?) AS root,r.commit_hash
            FROM verdict_contexts c JOIN proposed_outcomes p ON p.task=c.task
            LEFT JOIN change_reviews r ON r.task=c.task
            WHERE p.status='pending' AND (? IS NULL OR c.task=?)""",
            (str(self.root), task, task),
        )
        for row in rows:
            tree = row["code_snapshot"].startswith("tree:")
            commit = row["commit_hash"] if tree else None
            key = (row["root"], tree, commit)
            if key not in cache:
                try:
                    root = Path(row["root"])
                    self._validate_worktree(root)
                    if commit:
                        cache[key] = "tree:" + git(
                            root, "rev-parse", f"{commit}^{{tree}}"
                        )
                    elif tree:
                        cache[key] = "tree:" + worktree_content(root).tree
                    else:
                        cache[key] = code_snapshot(root)
                except (OSError, ValueError, subprocess.CalledProcessError):
                    cache[key] = None
            snapshots[row["task"]] = cache[key]
        return snapshots

    def task_milestones(self, task: str) -> list[Milestone]:
        return [
            cast(Milestone, dict(row))
            for row in self.db.execute(
                "SELECT * FROM milestone_assessments WHERE task=? ORDER BY id", (task,)
            )
        ]

    def record_milestone(
        self, task: str, title: str, evidence: str, status: str
    ) -> Milestone:
        """Record an immutable assessment without training the recall policy."""
        if (
            not title.strip()
            or not evidence.strip()
            or status not in ("passed", "partial", "blocked")
        ):
            raise ValueError(
                "Supply a title, evidence, and a passed, partial, or blocked status."
            )
        context = self.assessment_context(task)
        values = (
            task,
            title,
            evidence,
            status,
            context["summary_revision"],
            context["code_snapshot"],
            context["turn_revision"],
        )
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            self.db.execute(
                """INSERT OR IGNORE INTO milestone_assessments
                (task,title,evidence,status,summary_revision,code_snapshot,turn_revision) VALUES(?,?,?,?,?,?,?)""",
                values,
            )
            row = self.db.execute(
                """SELECT * FROM milestone_assessments WHERE
                task=? AND title=? AND evidence=? AND status=? AND summary_revision=? AND code_snapshot=? AND turn_revision=?""",
                values,
            ).fetchone()
        return cast(Milestone, dict(row))

    def _proposed_verdict(
        self, row: sqlite3.Row, snapshots: dict[str, str | None] | None = None
    ) -> ProposedVerdict:
        context = self.db.execute(
            """SELECT c.task,c.summary_revision,c.code_snapshot,c.turn_revision,coalesce(c.root,?) AS root,
            r.turn_revision AS review_revision
            FROM verdict_contexts c LEFT JOIN change_reviews r ON r.task=c.task WHERE c.task=?""",
            (str(self.root), row["task"]),
        ).fetchone()
        stale = False
        unavailable = False
        if context is not None and row["status"] == "rejected":
            root = Path(context["root"])
            unavailable = not root.is_dir() or not (root / ".git").exists()
        if context is not None and row["status"] == "pending":
            if snapshots is None:
                snapshots = self._verdict_snapshots(row["task"])
            snapshot = snapshots.get(row["task"])
            unavailable = snapshot is None
            stale = unavailable or context["code_snapshot"] != snapshot
            if context["code_snapshot"].startswith("tree:"):
                stale = stale or context["turn_revision"] != context["review_revision"]
            else:
                summary = self.task_summary(row["task"])
                turn = self.db.execute(
                    "SELECT coalesce(max(rowid),0) FROM host_turns WHERE task=?",
                    (row["task"],),
                ).fetchone()[0]
                stale = (
                    stale
                    or context["summary_revision"]
                    != (summary["revision"] if summary else 0)
                    or context["turn_revision"] != turn
                )
        return ProposedVerdict(
            success=bool(row["success"]),
            evidence=row["evidence"],
            check=json.loads(row["check_command"]) if row["check_command"] else None,
            status=row["status"],
            stale=stale,
            snapshot_unavailable=unavailable,
            summary_revision=context["summary_revision"] if context else None,
            code_snapshot=context["code_snapshot"] if context else None,
            turn_revision=context["turn_revision"] if context else None,
        )

    def list_produced_memories(self, task: str) -> list[ProducedMemory]:
        """Return previews of the memories submitted by a task."""
        produced = []
        for memory, status, text in self.db.execute(
            "SELECT id,status,substr(text,1,?) FROM memories WHERE task=? ORDER BY id",
            (PRODUCED_MEMORY_PREVIEW + 1, task),
        ):
            preview = text
            if len(text) > PRODUCED_MEMORY_PREVIEW:
                preview = text[:PRODUCED_MEMORY_PREVIEW].rstrip() + "…"
            produced.append(ProducedMemory(id=memory, status=status, preview=preview))
        return produced

    def task_list(self) -> list[TaskListItem]:
        """Return each task with its first query, lookups, deliveries, and verdict.

        The task with the latest lookup comes first. A task without a lookup comes last.
        """
        delivered: dict[str, set[int]] = {}
        for task, memory in self.db.execute(
            "SELECT e.task,j.value FROM events e,json_each(e.records) j"
        ):
            delivered.setdefault(task, set()).add(memory)

        snapshots = self._verdict_snapshots()
        proposals = {
            row["task"]: self._proposed_verdict(row, snapshots)
            for row in self.db.execute("SELECT * FROM proposed_outcomes")
        }

        dismissed = self._dismissed_tasks()
        chat_only = self._chat_only_tasks()

        items = []
        for row in self.db.execute(
            """SELECT t.id,t.labels,o.success,o.evidence,d.domains AS confirmed_domains,
            (SELECT json_object('query',json_extract(result,'$.query'),
                                'scopes',json_extract(result,'$.scopes')) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)
             ORDER BY seq LIMIT 1) AS first_lookup,
            (SELECT count(*) FROM events WHERE task=t.id) AS lookups,
            (SELECT max(seq) FROM events
             WHERE task=coalesce(h.task,t.id) AND (h.turn IS NULL OR event=h.turn)) AS last_seq
            FROM tasks t LEFT JOIN outcomes o ON o.task=t.id
            LEFT JOIN task_domains d ON d.task=t.id
            LEFT JOIN change_reviews r ON r.task=t.id AND r.source_task!=t.id
            LEFT JOIN host_turns h ON h.rowid=r.turn_revision AND h.task=r.source_task
            ORDER BY last_seq IS NULL,last_seq DESC,t.id"""
        ):
            labels = json.loads(row["labels"])
            first_lookup = (
                json.loads(row["first_lookup"]) if row["first_lookup"] else {}
            )
            first_query = first_lookup.get("query")
            verdict = (
                None
                if row["success"] is None
                else TaskVerdict(success=bool(row["success"]), evidence=row["evidence"])
            )
            items.append(
                TaskListItem(
                    id=row["id"],
                    kind=labels["kind"],
                    scopes=labels["scopes"],
                    scope_source=labels.get("scope_source"),
                    confirmed_domains=json.loads(row["confirmed_domains"])
                    if row["confirmed_domains"] is not None
                    else None,
                    original_lookup_domains=first_lookup.get("scopes"),
                    first_query=query_preview(first_query) if first_query else None,
                    lookups=row["lookups"],
                    delivered=sorted(delivered.get(row["id"], ())),
                    verdict=verdict,
                    proposed_verdict=proposals.get(row["id"]),
                    summary=self.task_summary(row["id"]),
                    milestones=self.task_milestones(row["id"]),
                    verdict_history=self.task_verdict_history(row["id"]),
                    dismissed=row["id"] in dismissed,
                    chat_only=row["id"] in chat_only,
                )
            )
        return items

    def judge_evidence(self, task: str) -> dict[str, Any]:
        """Return what a judge reads for a task: its queries, labels, transcripts, and start.

        Refuse a task that has a verdict or a pending proposed verdict.
        """
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        if self.db.execute("SELECT 1 FROM outcomes WHERE task=?", (task,)).fetchone():
            raise ValueError(f"Task {task} already has a verdict.")
        pending = self.db.execute(
            "SELECT * FROM proposed_outcomes WHERE task=? AND status='pending'", (task,)
        ).fetchone()
        if pending and not self._proposed_verdict(pending)["stale"]:
            raise ValueError(f"Task {task} already has a pending proposed verdict.")

        summary = self.task_summary(task)
        context = self._assessment_context(task, summary)
        evidence = self._task_evidence(task, json.loads(row["labels"]), summary)
        evidence["assessment_context"] = context
        return evidence

    def summary_evidence(self, task: str) -> dict[str, Any]:
        """Return summary inputs without judging the task or accessing its worktree."""
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        return self._task_evidence(
            task, json.loads(row["labels"]), self.task_summary(task)
        )

    def _task_evidence(
        self, task: str, labels: dict[str, Any], summary: TaskSummary | None
    ) -> dict[str, Any]:
        turn = self.db.execute(
            "SELECT turn FROM host_turns WHERE task=? ORDER BY rowid DESC LIMIT 1",
            (task,),
        ).fetchone()
        queries = [
            row[0]
            for row in self.db.execute(
                "SELECT json_extract(result,'$.query') FROM events WHERE task=? ORDER BY seq",
                (task,),
            )
        ]
        source = self.db.execute(
            "SELECT source_task,turn_revision,commit_hash FROM change_reviews WHERE task=?",
            (task,),
        ).fetchone()
        transcript_task = task
        if source and source["source_task"]:
            transcript_task = source["source_task"]
            turn = self.db.execute(
                "SELECT turn FROM host_turns WHERE task=? AND rowid=?",
                (transcript_task, source["turn_revision"]),
            ).fetchone()
            if turn:
                queries = [
                    row[0]
                    for row in self.db.execute(
                        "SELECT json_extract(result,'$.query') FROM events WHERE task=? AND event=?",
                        (transcript_task, turn["turn"]),
                    )
                ]
        return {
            "task": task,
            "summary": summary,
            "worktree_root": str(self._task_worktree(task)),
            "covered_turn": turn["turn"]
            if turn
            else summary["covered_turn"]
            if summary
            else None,
            "milestones": self.task_milestones(task),
            "labels": labels,
            "queries": queries,
            "transcripts": self._task_transcripts(transcript_task),
            "transcript_task": transcript_task,
            "start_head": self._task_start_head(task),
            "review_commit": source["commit_hash"] if source else None,
        }

    def _task_transcripts(self, task: str | None) -> list[str]:
        """Return the transcript paths of a task, in the order of their first turn."""
        return [
            r[0]
            for r in self.db.execute(
                """SELECT transcript FROM host_turns WHERE task=? AND transcript IS NOT NULL
                GROUP BY transcript ORDER BY min(rowid)""",
                (task,),
            )
        ]

    def _task_start_head(self, task: str | None) -> str | None:
        head = self.db.execute(
            "SELECT head FROM task_heads WHERE task=?", (task,)
        ).fetchone()
        return head["head"] if head else None

    def review_evidence(
        self, memory: int, *, allow_active: bool = False
    ) -> dict[str, Any]:
        """Return current candidate evidence for an initial or repeated recommendation."""
        record = self.inspect(memory)
        if record["status"] != "candidate" and not (
            allow_active and record["status"] == "active"
        ):
            raise ValueError(f"Record {memory} is not a candidate.")
        task = record["task"]
        return {
            "record": record,
            "record_version": record["record_version"],
            "record_snapshot": _record_snapshot(record),
            "task_summary": self.task_summary(task) if task else None,
            "transcripts": self._task_transcripts(task),
            "start_head": self._task_start_head(task),
            "worktree_root": str(self._task_worktree(task)) if task else str(self.root),
        }

    def propose_review(
        self,
        memory: int,
        accept: bool,
        evidence: str,
        *,
        expected_version: str | None = None,
        record_snapshot: RecordSnapshot | None = None,
    ) -> ProposedReview:
        """Archive recommendations without letting late results replace current advice."""
        if type(accept) is not bool or not evidence.strip():
            raise ValueError("Supply a decision and the evidence for it.")
        if expected_version is not None and (
            not isinstance(expected_version, str) or not expected_version
        ):
            raise ValueError("Supply the assessed record version.")
        if record_snapshot is not None and expected_version is None:
            raise ValueError("Supply the version captured with the assessed snapshot.")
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
                AND accept=? AND evidence=? AND record_version IS ? AND record_snapshot IS ? LIMIT 1""",
                (memory, accept, evidence, version, serialized),
            ).fetchone()
            if not archived:
                self.db.execute(
                    """INSERT INTO record_review_history(memory,event,accept,evidence,record_version,record_snapshot)
                    VALUES(?,'recommendation',?,?,?,?)""",
                    (memory, accept, evidence, version, serialized),
                )
            previous = self.db.execute(
                "SELECT * FROM proposed_reviews WHERE memory=?", (memory,)
            ).fetchone()
            late = version != record["record_version"]
            if (
                late
                and previous is not None
                and previous["record_version"] == record["record_version"]
            ):
                retained = self._proposed_review(previous, record)
                retained["retained_current"] = True
                return retained
            self.db.execute(
                """INSERT INTO proposed_reviews(memory,accept,evidence,record_version,record_snapshot) VALUES(?,?,?,?,?)
                ON CONFLICT(memory) DO UPDATE SET accept=excluded.accept,evidence=excluded.evidence,
                record_version=excluded.record_version,record_snapshot=excluded.record_snapshot""",
                (memory, accept, evidence, version, serialized),
            )
            return ProposedReview(
                accept=accept, evidence=evidence, record_version=version, stale=late
            )

    def commits_since(
        self, start: str, *, worktree_root: str | None = None, end: str = "HEAD"
    ) -> str:
        """Return the subjects and changed files of the commits on top of start."""
        root = Path(worktree_root) if worktree_root else self.root
        self._validate_worktree(root)
        try:
            return git(root, "log", "--stat", "--format=%h %s", f"{start}..{end}")
        except subprocess.CalledProcessError:
            return ""

    def record_stop(self, task: str, worked: bool) -> None:
        """Record that a turn of the task ended, and whether the task changed files.

        A task that worked once stays a task that worked. An unknown task is ignored.
        """
        with self.db:
            self.db.execute(
                """INSERT INTO task_stops(task,worked)
                SELECT id,? FROM tasks WHERE id=?
                ON CONFLICT(task) DO UPDATE SET worked=max(worked,excluded.worked)""",
                (int(worked), task),
            )

    def dismiss_task(self, task: str, dismissed: bool) -> None:
        """Hide a task that needs no verdict, or show it again. Its data stays.

        A restore also shows a chat-only task, which is dismissed by default.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            if dismissed:
                self.db.execute(
                    "INSERT OR IGNORE INTO dismissed_tasks(task) VALUES(?)", (task,)
                )
                self.db.execute("DELETE FROM restored_tasks WHERE task=?", (task,))
            else:
                self.db.execute("DELETE FROM dismissed_tasks WHERE task=?", (task,))
                self.db.execute(
                    "INSERT OR IGNORE INTO restored_tasks(task) VALUES(?)", (task,)
                )

    def task_deletion_preview(self, task: str) -> TaskDeletionPreview:
        """Describe permanent deletion without changing the task or its records."""
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"Task {task} does not exist.")
        owned = {}
        for table in (
            "verdict_contexts",
            "change_reviews",
            "review_turns",
            "verdict_history",
            "proposed_outcomes",
            "outcomes",
            "events",
            "lookup_coverage",
            "costs",
            "host_turns",
            "alias_proposals",
            "submit_reminders",
            "verdict_reminders",
            "dismissed_tasks",
            "restored_tasks",
            "task_stops",
            "task_worktrees",
            "task_summaries",
            "task_domains",
            "milestone_assessments",
            "task_heads",
        ):
            owned[table] = sorted(
                (
                    dict(item)
                    for item in self.db.execute(
                        f"SELECT * FROM {table} WHERE task=?", (task,)
                    )
                ),
                key=lambda item: json.dumps(item, sort_keys=True),
            )
        memories = [
            dict(item)
            for item in self.db.execute(
                "SELECT * FROM memories WHERE task=? ORDER BY id", (task,)
            )
        ]
        title = task
        if owned["events"]:
            first = min(owned["events"], key=lambda item: item["seq"])
            title = query_preview(json.loads(first["result"]).get("query", "")) or task
        if owned["task_summaries"]:
            title = (
                json.loads(owned["task_summaries"][0]["content"]).get("title") or title
            )
        dismissed = task in self._dismissed_tasks()
        preserved_records = [item["id"] for item in memories]
        counts = {table: len(rows) for table, rows in owned.items()}
        bound = {"task": dict(row), "owned": owned, "memories": memories}
        version = hashlib.sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
        effects = ["Permanently delete this task and its stored task data."]
        if not dismissed:
            effects.append("Dismiss this task before permanent deletion.")
        if preserved_records:
            effects.append(
                "Keep the memory records and remove their links to this task."
            )
        effects.append("Keep other tasks and the trained recall policy.")
        effects.append("External transcripts, files, and backups remain unchanged.")
        return {
            "task": task,
            "title": title,
            "dismissed": dismissed,
            "allowed": dismissed,
            "preserved_records": preserved_records,
            "effects": effects,
            "owned_counts": counts,
            "effects_version": version,
        }

    def delete_task(
        self, task: str, *, expected_effects_version: str
    ) -> dict[str, Any]:
        """Delete a dismissed task and keep its memory records."""
        if not expected_effects_version:
            raise ValueError("Supply the confirmed task deletion effect version.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            preview = self.task_deletion_preview(task)
            if preview["effects_version"] != expected_effects_version:
                raise ValueError(
                    "The task or deletion effects changed. Review a new deletion preview."
                )
            if not preview["allowed"]:
                raise ValueError("Dismiss this task before permanent deletion.")
            self.db.execute("UPDATE memories SET task=NULL WHERE task=?", (task,))
            for table in preview["owned_counts"]:
                self.db.execute(f"DELETE FROM {table} WHERE task=?", (task,))
            self.db.execute("DELETE FROM tasks WHERE id=?", (task,))
        return {"task": task, "deleted": True}

    def propose_outcome(
        self,
        task: str,
        success: bool,
        evidence: str,
        check: list[str] | None = None,
        *,
        assessment_context: AssessmentContext | None = None,
    ) -> dict[str, object]:
        """Record the verdict that an agent proposes for a task.

        The proposal trains no recall policy. The user confirms, changes, or rejects it.
        An agent can replace its proposal until the user decides.
        """
        if not evidence.strip() or type(success) is not bool:
            raise ValueError("Supply a verdict and the evidence for it.")
        if check is not None and (
            not check or not all(isinstance(part, str) for part in check)
        ):
            raise ValueError("Supply the check command as a list of strings.")

        context = assessment_context or self.assessment_context(task)
        assessment_root = Path(context.get("worktree_root", str(self.root)))
        self._validate_worktree(assessment_root)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                "SELECT 1 FROM tasks WHERE id=?", (task,)
            ).fetchone():
                raise ValueError(f"Task {task} does not exist.")
            review = self.db.execute(
                "SELECT tree,turn_revision,commit_hash FROM change_reviews WHERE task=?",
                (task,),
            ).fetchone()
            if review:
                snapshot = context["code_snapshot"]
                if (
                    not snapshot.startswith("tree:")
                    or context["turn_revision"] != review["turn_revision"]
                ):
                    raise ValueError(
                        "The change set changed. Review the current files again."
                    )
                if snapshot != f"tree:{review['tree']}":
                    if review["commit_hash"]:
                        raise ValueError("The assessment must use the reviewed commit.")
                    self.db.execute(
                        "UPDATE change_reviews SET tree=? WHERE task=?",
                        (snapshot.removeprefix("tree:"), task),
                    )
            previous = self.db.execute(
                "SELECT status FROM proposed_outcomes WHERE task=?", (task,)
            ).fetchone()
            if previous and previous["status"] == "rejected":
                archived = self.db.execute(
                    "SELECT 1 FROM verdict_history WHERE task=? LIMIT 1", (task,)
                ).fetchone()
                if not archived:
                    self._archive_verdict(task, None)
            written = self.db.execute(
                """INSERT INTO proposed_outcomes(task,success,evidence,check_command)
                VALUES(?,?,?,?) ON CONFLICT(task) DO UPDATE SET success=excluded.success,
                evidence=excluded.evidence,check_command=excluded.check_command,status='pending'
                WHERE proposed_outcomes.status IN ('pending','rejected')""",
                (task, success, evidence, json.dumps(check) if check else None),
            )
            if written.rowcount != 1:
                raise ValueError(
                    f"The user already decided the verdict of task {task}."
                )
            self.db.execute(
                """INSERT INTO verdict_contexts(task,summary_revision,code_snapshot,turn_revision,root)
                VALUES(?,?,?,?,?) ON CONFLICT(task)
                DO UPDATE SET summary_revision=excluded.summary_revision,
                code_snapshot=excluded.code_snapshot,turn_revision=excluded.turn_revision,root=excluded.root""",
                (
                    task,
                    context["summary_revision"],
                    context["code_snapshot"],
                    context["turn_revision"],
                    str(assessment_root),
                ),
            )
        return {"task": task, "success": success, "status": "pending"}

    def _archive_verdict(
        self, task: str, decision_evidence: str | None, *, status: str | None = None
    ) -> None:
        """Preserve an assessment and decision inside the caller transaction."""
        self.db.execute(
            """INSERT INTO verdict_history
            (task,success,evidence,check_command,status,decision_evidence,summary_revision,code_snapshot,turn_revision,root)
            SELECT p.task,p.success,p.evidence,p.check_command,coalesce(?,p.status),?,c.summary_revision,c.code_snapshot,c.turn_revision,c.root
            FROM proposed_outcomes p LEFT JOIN verdict_contexts c ON c.task=p.task WHERE p.task=?""",
            (status, decision_evidence, task),
        )

    def task_verdict_history(self, task: str) -> list[VerdictHistoryItem]:
        history = []
        for row in self.db.execute(
            "SELECT * FROM verdict_history WHERE task=? ORDER BY seq", (task,)
        ):
            item = dict(row)
            item["success"] = bool(item["success"])
            command = item.pop("check_command")
            item["check"] = json.loads(command) if command else None
            history.append(cast(VerdictHistoryItem, item))
        return history

    def verdict_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        snapshots = self._verdict_snapshots() if status == "pending" else {}
        return [
            {"task": row["task"], **self._proposed_verdict(row, snapshots)}
            for row in self.db.execute(
                "SELECT * FROM proposed_outcomes WHERE status=? ORDER BY task",
                (status,),
            )
        ]

    def decide_verdict(
        self, task: str, decision: str, evidence: str | None = None
    ) -> dict[str, object]:
        """Confirm, change, or reject the verdict that an agent proposed.

        Confirm records the proposed verdict. Change records the opposite verdict and
        needs the evidence of the user. Reject records no verdict.
        The outcome and proposal decision commit in one transaction.
        """
        if decision not in VERDICT_DECISIONS:
            raise ValueError(f"Select one of {', '.join(VERDICT_DECISIONS)}.")
        if decision == "change" and not (evidence and evidence.strip()):
            raise ValueError("Give your evidence for the changed verdict.")

        snapshots = self._verdict_snapshots(task) if decision != "reject" else {}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM proposed_outcomes WHERE task=?",
                (task,),
            ).fetchone()
            if row is None or row["status"] != "pending":
                raise ValueError(f"Task {task} has no pending proposed verdict.")

            if decision != "reject" and self._proposed_verdict(row, snapshots)["stale"]:
                raise ValueError(
                    "The proposed verdict is stale. Request a new assessment."
                )

            success = bool(row["success"])
            if decision == "confirm":
                self._write_outcome(
                    task, success, (evidence or "").strip() or row["evidence"]
                )
            if decision == "change":
                success = not success
                self._write_outcome(task, success, evidence or "")

            status = {"confirm": "confirmed", "change": "changed", "reject": "rejected"}
            self.db.execute(
                "UPDATE proposed_outcomes SET status=? WHERE task=? AND status='pending'",
                (status[decision], task),
            )
            self._archive_verdict(task, evidence)

        return {"task": task, "decision": decision, "success": success}

    def outcome(
        self,
        task: str,
        success: bool,
        evidence: str,
        uncached_tokens: int | None = None,
    ) -> dict[str, object]:
        if not evidence.strip() or type(success) is not bool:
            raise ValueError("Supply a verified verdict and evidence.")
        if uncached_tokens is not None and (
            type(uncached_tokens) is not int or uncached_tokens < 0
        ):
            raise ValueError("Uncached input tokens must be a nonnegative integer.")

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if uncached_tokens is not None:
                self.db.execute(
                    """INSERT INTO costs(task,uncached) VALUES(?,?)
                    ON CONFLICT(task) DO UPDATE SET uncached=excluded.uncached""",
                    (task, uncached_tokens),
                )

            self._write_outcome(task, success, evidence)

        return {"task": task, "success": success}

    def _write_outcome(self, task: str, success: bool, evidence: str) -> None:
        """Write an outcome inside the caller transaction."""
        steps = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))["n"]
        self.db.execute(
            """INSERT INTO outcomes(task,success,evidence,steps) VALUES(?,?,?,?)
            ON CONFLICT(task) DO UPDATE SET success=excluded.success,evidence=excluded.evidence""",
            (task, success, evidence, steps),
        )
