"""Open the SQLite store of a repository and keep its vector index current."""

import array
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any

from mem_construct.classification.infrastructure.catalog_files import (
    catalog,
    catalog_version,
    committed_catalogs,
    judged_catalog_version,
)
from mem_construct.embedding.infrastructure.embedder import (
    EMBED_BATCH,
    EMBEDDER_ID,
    embed,
)
from mem_construct.memory.infrastructure.database import (
    SCHEMA,
    VECTOR_SCHEMA,
    has_judged_catalogs,
    migrate_record_scope_catalogs,
    migrate_summary_drafts,
    migrate_task_domains,
    migrate_summary_pushes,
    migrate_host_agents,
    migrate_review_turns,
    migrate_task_summaries,
    migrate_judge_reasons,
    migrate_automatic_domain_reasons,
    remove_task_verdicts,
    migrate_review_versions,
    migrate_record_revisions,
    migrate_memory_activity,
    migrate_accepted_aliases,
    migrate_check_verdicts,
    migrate_record_duplicates,
    migrate_record_ids,
    note_judged_catalogs,
)
from mem_construct.workspace.infrastructure.project import (
    STORE_FILE,
    git,
    store_folder,
)
from mem_construct.workspace.infrastructure.settings import (
    catalog_setting,
    check_fixed_settings,
)


RECORDS = """SELECT m.id,m.text,m.kind,m.scopes,m.revision,x.verified AS example
 FROM memories m LEFT JOIN examples x ON x.memory=m.id"""


# The largest cosine distance. A KNN query bounded by it skips zero vectors, which have
# no distance, so they cannot take the place of a record.
MAX_COSINE_DISTANCE = 2.0


def vector_text(record: Mapping[str, Any]) -> str:
    """Return the text that a record's vector encodes: the claim and its verified example."""
    return record["text"] + ("\n" + record["example"] if record["example"] else "")


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pack(vector: list[float]) -> bytes:
    """Store a unit-length float32 vector. Float16 embedders return norms near 1."""
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array.array("f", (x / norm for x in vector)).tobytes()


# Increment this generation when the cached migration steps change.
MIGRATION_GENERATION = 8


class StoreConnection:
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
        # An older writer can recreate retired tables. Any DDL invalidates this check.
        cookie = self.db.execute("PRAGMA schema_version").fetchone()[0]
        checked = self.db.execute(
            "SELECT cookie FROM schema_checks WHERE id=?", (MIGRATION_GENERATION,)
        ).fetchone()
        if checked is None or checked[0] != cookie:
            remove_task_verdicts(self.db)
            migrate_summary_pushes(self.db)
            migrate_summary_drafts(self.db)
            migrate_task_domains(self.db)
            migrate_host_agents(self.db)
            migrate_review_turns(self.db)
            migrate_task_summaries(self.db)
            migrate_judge_reasons(self.db)
            migrate_automatic_domain_reasons(self.db)
            migrate_review_versions(self.db)
            migrate_record_revisions(self.db)
            migrate_memory_activity(self.db)
            migrate_record_duplicates(self.db)
            migrate_check_verdicts(self.db)
            migrate_accepted_aliases(self.db, lambda: catalog(self.root))
            # Cache only a stable schema. Retry after concurrent DDL or a migration.
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO schema_checks(id,cookie) VALUES(?,?)",
                    (MIGRATION_GENERATION, cookie),
                )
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

        disk_nodes = catalog(self.root)
        self._file_catalog_version = catalog_version(disk_nodes)
        self.nodes = self._merge_local_aliases(disk_nodes)
        migrate_record_scope_catalogs(self.db, self._file_catalog_version)
        self._note_judged_catalog(disk_nodes)
        if vectors:
            self._open_vectors()
            self.index_vectors()

    def _merge_local_aliases(
        self, disk_nodes: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Return catalog nodes merged with locally accepted aliases from SQLite."""
        merged: dict[str, dict[str, Any]] = {
            key: {**node, "aliases": list(node["aliases"])}
            if "aliases" in node
            else dict(node)
            for key, node in disk_nodes.items()
        }
        rows = self.db.execute(
            "SELECT domain,alias FROM alias_proposals WHERE status='accepted' ORDER BY id"
        ).fetchall()
        for row in rows:
            node = merged.get(row["domain"])
            if node is None:
                continue
            aliases = node.setdefault("aliases", [])
            if row["alias"] not in aliases:
                aliases.append(row["alias"])
        return merged

    def _note_judged_catalog(self, disk_nodes: dict[str, dict[str, Any]]) -> None:
        """Keep the judged version and the domains of the current catalog.

        The first call also reads the committed catalogs, so earlier alias edits flag no record.
        A later catalog change compares the memories with the kept domains.
        """
        version = self._file_catalog_version
        if not self.db.execute(
            "SELECT 1 FROM catalog_nodes WHERE catalog_version=?", (version,)
        ).fetchone():
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO catalog_nodes VALUES(?,?)",
                    (version, json.dumps(disk_nodes, sort_keys=True)),
                )
        judged = judged_catalog_version(self.nodes)
        known = {}
        if not has_judged_catalogs(self.db):
            known = {
                catalog_version(nodes): judged_catalog_version(nodes)
                for nodes in committed_catalogs(self.root)
            }
        elif self.db.execute(
            "SELECT 1 FROM judged_catalogs WHERE catalog_version=? AND judged_version=?",
            (version, judged),
        ).fetchone():
            return
        note_judged_catalogs(self.db, {**known, version: judged})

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

    def one(self, sql: str, args: Sequence[object] = ()) -> dict[str, Any]:
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError("Record does not exist.")
        return dict(row)

    def catalog_path(self) -> Path:
        return self.root / catalog_setting()

    def close(self) -> None:
        self.db.close()
