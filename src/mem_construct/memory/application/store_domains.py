"""Edit, merge and remove a catalog domain together with the stored data that names it."""

import json
from typing import Any, TypedDict

from mem_construct.classification.domain.catalog import (
    DOMAIN_FIELD_LIMITS,
    checked_catalog,
    foreground,
    path_domains,
    module_names,
    terms,
)
from mem_construct.classification.domain.changes import (
    DomainChange,
    DomainEdit,
    DomainMerge,
    DomainRemoval,
    alias_key,
    changed_catalog,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_text,
    catalog_version,
    module_coverage,
    shared_modules,
    tracked_code_files,
)
from mem_construct.memory.application.store_records import RecordStore
from mem_construct.memory.domain.records import VERIFIABLE_STATUSES

CATALOG_CHANGED = "The catalog changed. Reload the page."
# The lists of domain IDs in the label of a task.
LABEL_SCOPES = ("scopes", "requested_scopes", "provisional_scopes", "changed_scopes")


class DomainMemories(TypedDict):
    active: int
    waiting: int
    # The active memories that the team file holds. The next export sends their new domain.
    shared: int


class DomainPlan(TypedDict):
    nodes: dict[str, dict[str, Any]]
    memories: DomainMemories
    # The modules that no domain names after the change.
    uncovered_modules: list[str]


class DomainStore(RecordStore):
    def plan_domain_change(self, change: DomainChange, version: str) -> DomainPlan:
        """Return the effect of a change without saving it."""
        self._check_domain_change(change, version)
        nodes = changed_catalog(self.nodes, change)
        files = tracked_code_files(self.root)
        shared = shared_modules(self.catalog_path())
        before, after = (
            module_coverage(files, each, shared)["uncovered_modules"]
            for each in (self.nodes, nodes)
        )
        return DomainPlan(
            nodes=nodes,
            memories=self._count_domain_memories(change.id),
            uncovered_modules=[path for path in after if path not in before],
        )

    def change_domain(self, change: DomainChange, version: str) -> None:
        """Save a change in the catalog file, and move the stored data in the same step."""
        self._check_domain_change(change, version)
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            raise ValueError(CATALOG_CHANGED)
        data = json.loads(previous)
        nodes = checked_catalog(data)
        if catalog_version(nodes) != version:
            raise ValueError(CATALOG_CHANGED)
        dropped: list[str] = []
        if isinstance(change, DomainEdit):
            kept = {alias_key(alias) for alias in change.aliases}
            dropped = [
                key
                for key in map(alias_key, self.nodes[change.id].get("aliases", []))
                if key not in kept
            ]
            # A local alias stays local until the user promotes it.
            local = {
                row["alias"]
                for row in self.local_aliases()
                if row["domain"] == change.id
            }
            in_file = tuple(alias for alias in change.aliases if alias not in local)
            change = DomainEdit(change.id, change.name, change.description, in_file)
        changed = changed_catalog(nodes, change)
        data["domains"] = list(changed.values())

        def move_data() -> None:
            if isinstance(change, DomainEdit):
                self._reject_dropped_aliases(change.id, dropped)
            elif isinstance(change, DomainMerge):
                self._move_domain_data(change, changed)
            else:
                self._require_unused_domain(change)
                self.db.execute(
                    "DELETE FROM alias_proposals WHERE domain=?", (change.id,)
                )

        if not self._save_catalog(path, previous, data, move_data=move_data):
            raise ValueError(CATALOG_CHANGED)

    def domain_files(self) -> dict[str, int]:
        """Count the tracked code files that each domain names."""
        names = module_names(self.nodes)
        counts = dict.fromkeys(self.nodes, 0)
        for path in tracked_code_files(self.root):
            for key in path_domains(path, self.nodes, names):
                counts[key] += 1
        return counts

    def _check_domain_change(self, change: DomainChange, version: str) -> None:
        if self.current_catalog_version() != version:
            raise ValueError(CATALOG_CHANGED)
        if change.id not in self.nodes:
            raise ValueError("Select an existing catalog domain.")
        if isinstance(change, DomainEdit):
            self._check_new_aliases(change)
        elif isinstance(change, DomainRemoval):
            self._require_unused_domain(change)

    def _check_new_aliases(self, change: DomainEdit) -> None:
        """Refuse an added alias that would label tasks of other domains.

        An earlier alias stays valid, also with an overlap. Alias overlaps lists it.
        """
        earlier = set(self.nodes[change.id].get("aliases", []))
        kept = [alias for alias in change.aliases if alias in earlier]
        node = {**self.nodes[change.id], "name": change.name, "aliases": kept}
        nodes = {**self.nodes, change.id: node}
        limit = DOMAIN_FIELD_LIMITS["name"]
        for alias in change.aliases:
            if alias in earlier:
                continue
            if len(alias) > limit:
                raise ValueError(f"An alias can have at most {limit} characters.")
            if reason := self.alias_conflict(nodes, change.id, frozenset(terms(alias))):
                raise ValueError(f"Remove the alias {alias}: {reason}.")
            kept.append(alias)

    def _domain_records(self, domain: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                """SELECT m.id,m.status,m.scopes,
                EXISTS(SELECT 1 FROM team_heads h WHERE h.memory=m.id
                AND h.digest IS NOT NULL) AS shared FROM memories m
                WHERE EXISTS(SELECT 1 FROM json_each(m.scopes) WHERE value=?)
                ORDER BY m.id""",
                (domain,),
            )
        ]

    def _count_domain_memories(self, domain: str) -> DomainMemories:
        rows = self._domain_records(domain)
        active = [row for row in rows if row["status"] == "active"]
        return DomainMemories(
            active=len(active),
            waiting=sum(row["status"] in VERIFIABLE_STATUSES for row in rows)
            - len(active),
            shared=sum(row["shared"] for row in active),
        )

    def _require_unused_domain(self, change: DomainRemoval) -> None:
        memories = self._count_domain_memories(change.id)
        if count := memories["active"] + memories["waiting"]:
            raise ValueError(
                f"{count} active or waiting memories use this domain. "
                "Merge it into another domain, or change their domains first."
            )

    def _reject_dropped_aliases(self, domain: str, aliases: list[str]) -> None:
        """Keep a dropped alias out of the merged catalog and out of new proposals."""
        self.db.executemany(
            """UPDATE alias_proposals SET status='rejected'
            WHERE domain=? AND alias=? AND status!='rejected'""",
            [(domain, alias) for alias in aliases],
        )

    def _move_domain_data(
        self, change: DomainMerge, nodes: dict[str, dict[str, Any]]
    ) -> None:
        """Replace the domain in the memories, the tasks and the open proposals."""

        def moved(scopes: list[str]) -> list[str]:
            return sorted({change.into if key == change.id else key for key in scopes})

        for row in self._domain_records(change.id):
            memory, before = row["id"], self.inspect(row["id"])["record_version"]
            scopes = foreground(nodes, moved(json.loads(row["scopes"])))
            self.db.execute(
                "UPDATE memories SET scopes=? WHERE id=?", (json.dumps(scopes), memory)
            )
            self._stamp_record_scopes(memory, catalog_version(nodes))
            self.db.execute(
                "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
            )
            # The claim stays the same, so a draft that revises or replaces it stays valid.
            after = self.inspect(memory)["record_version"]
            self.db.execute(
                """UPDATE memories SET revision_source_version=?
                WHERE revision_of=? AND revision_source_version=?""",
                (after, memory, before),
            )
            self.db.execute(
                """UPDATE record_replacements SET record_version=?
                WHERE replaced=? AND record_version=?""",
                (after, memory, before),
            )

        # An open task keeps its recall when its domain moves with the memories.
        for row in self.db.execute(
            "SELECT id,labels FROM tasks WHERE instr(labels,?)",
            (json.dumps(change.id),),
        ).fetchall():
            labels = json.loads(row["labels"])
            updated = {
                key: moved(value)
                if key in LABEL_SCOPES
                and isinstance(value, list)
                and change.id in value
                else value
                for key, value in labels.items()
            }
            self.db.execute(
                "UPDATE tasks SET labels=? WHERE id=?",
                (json.dumps(updated), row["id"]),
            )
        for row in self.db.execute(
            """SELECT task,domains FROM task_domains
            WHERE EXISTS(SELECT 1 FROM json_each(domains) WHERE value=?)""",
            (change.id,),
        ).fetchall():
            self.db.execute(
                "UPDATE task_domains SET domains=? WHERE task=?",
                (json.dumps(moved(json.loads(row["domains"]))), row["task"]),
            )

        # A phrase that the user rejected for one domain can still name the other one.
        self.db.execute(
            """UPDATE OR IGNORE alias_proposals SET domain=?
            WHERE domain=? AND status!='rejected'""",
            (change.into, change.id),
        )
        self.db.execute("DELETE FROM alias_proposals WHERE domain=?", (change.id,))
        self.db.execute(
            """UPDATE module_suggestions
            SET suggestion=json_set(suggestion,'$.domain',?)
            WHERE json_extract(suggestion,'$.domain')=?""",
            (change.into, change.id),
        )
