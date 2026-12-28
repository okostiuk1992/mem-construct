"""Edit, merge and remove a catalog domain together with the stored data that names it."""

import json
from collections.abc import Collection, Mapping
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
    changed_kept_overlaps,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_text,
    catalog_version,
    module_coverage,
    module_domains,
    module_name,
    shared_modules,
    tracked_code_files,
)
from mem_construct.memory.application.store_catalog import CATALOG_CHANGED
from mem_construct.memory.application.store_records import RecordStore, _record_snapshot
from mem_construct.memory.domain.records import VERIFIABLE_STATUSES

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
    # The modules that an edit places in its domain, also when they are shared or have
    # another domain. A merge moves modules, and a removal places none.
    placed_modules: list[str]


def _moved(scopes: list[str], change: DomainMerge | DomainRemoval) -> list[str]:
    """Replace the ID of a merged domain. Drop the ID of a removed domain."""
    into = {change.into} if isinstance(change, DomainMerge) else set()
    return sorted({*scopes} - {change.id} | (into if change.id in scopes else set()))


class DomainStore(RecordStore):
    def plan_domain_change(
        self, change: DomainChange, version: str, files: list[str] | None = None
    ) -> DomainPlan:
        """Return the effect of a change without saving it.

        files are the tracked code files. A caller with many changes reads them once.
        """
        self._check_domain_change(change, version)
        nodes = changed_catalog(self.nodes, change)
        if files is None:
            files = tracked_code_files(self.root)
        shared = shared_modules(self.catalog_path())
        before, after = (
            module_coverage(files, each, shared)["uncovered_modules"]
            for each in (self.nodes, nodes)
        )
        placed: list[str] = []
        if isinstance(change, DomainEdit):
            named = module_domains(files, self.nodes)
            placed = [
                path
                for path, domains in module_domains(files, nodes).items()
                if change.id in domains and change.id not in named[path]
            ]
        return DomainPlan(
            nodes=nodes,
            memories=self._count_domain_memories(change.id),
            uncovered_modules=[path for path in after if path not in before],
            placed_modules=placed,
        )

    def change_domain(
        self,
        change: DomainChange,
        version: str,
        *,
        may_place: Collection[str] | None = None,
        moved_modules: Mapping[str, str | None] | None = None,
    ) -> None:
        """Save a change in the catalog file, and move the stored data in the same step.

        may_place names the modules that the change can place in a domain. A change
        that places another one is refused. Without may_place, there is no limit.
        moved_modules gives modules that the change leaves without a domain another one,
        or None for a shared module. The same save names them there.
        """
        self._check_domain_change(change, version)
        requested = change
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            raise ValueError(CATALOG_CHANGED)
        data = json.loads(previous)
        nodes = checked_catalog(data)
        if catalog_version(nodes) != version:
            raise ValueError(CATALOG_CHANGED)
        dropped: set[str] = set()
        if isinstance(change, DomainEdit):
            kept = {alias_key(alias) for alias in change.aliases}
            earlier = self.nodes[change.id].get("aliases", [])
            dropped = {alias_key(alias) for alias in earlier} - kept
            # A local alias stays local until the user promotes it.
            local = {
                row["alias"]
                for row in self.local_aliases()
                if row["domain"] == change.id
            }
            # Another alias can have the same words, so compare the exact local text.
            dropped |= local.difference(change.aliases)
            in_file = tuple(alias for alias in change.aliases if alias not in local)
            change = DomainEdit(change.id, change.name, change.description, in_file)
        changed = changed_catalog(nodes, change)
        if moved_modules:
            self._move_modules(requested, changed, data, moved_modules)
        data["domains"] = list(changed.values())
        if "kept_overlaps" in data and not isinstance(change, DomainEdit):
            data["kept_overlaps"] = changed_kept_overlaps(data["kept_overlaps"], change)
            if not data["kept_overlaps"]:
                del data["kept_overlaps"]

        def move_data() -> None:
            # A file can come while the formatter runs, so look right before the write.
            if may_place is not None:
                self._require_known_placements(requested, version, nodes, may_place)
            if isinstance(change, DomainEdit):
                self._reject_dropped_aliases(change.id, dropped)
                self.keep_modules_out(change.id, dropped)
            elif isinstance(change, DomainMerge):
                self._move_memories(change, changed)
                self._move_task_domains(change)
                self._move_aliases(change)
                self._move_kept_overlaps(change)
            else:
                self._require_unused_domain(change)
                self._move_task_domains(change)
                self._move_kept_overlaps(change)
                self.db.execute(
                    "DELETE FROM alias_proposals WHERE domain=?", (change.id,)
                )

        if not self._save_catalog(path, previous, data, move_data=move_data):
            raise ValueError(CATALOG_CHANGED)

    def _move_modules(
        self,
        change: DomainChange,
        changed: dict[str, dict[str, Any]],
        data: dict[str, Any],
        moved: Mapping[str, str | None],
    ) -> None:
        """Name each moved module in its new domain, or in the shared modules."""
        effective = changed_catalog(self.nodes, change)
        files = tracked_code_files(self.root)
        named: set[str] = set()
        for path, domain in moved.items():
            name = module_name(path)
            if name in named:
                # One name covers each module that has it.
                continue
            named.add(name)
            if problem := self.module_move_problem(effective, path, domain, files):
                raise ValueError(problem)
            if domain is None:
                data.setdefault("shared_modules", []).append(name)
                continue
            for nodes in (changed, effective):
                node = nodes[domain]
                node["aliases"] = [*node.get("aliases", []), name]

    def _require_known_placements(
        self,
        change: DomainChange,
        version: str,
        file_nodes: dict[str, dict[str, Any]],
        may_place: Collection[str],
    ) -> None:
        # Another process can withdraw a local alias, and the file keeps its version then.
        if self._merge_local_aliases(file_nodes) != self.nodes:
            raise ValueError(CATALOG_CHANGED)
        placed = self.plan_domain_change(change, version)["placed_modules"]
        if unknown := [path for path in placed if path not in may_place]:
            raise ValueError(
                f"The change also places {unknown[0]}. Look at the change again."
            )

    def tidy_plan(self) -> dict[str, Any] | None:
        """Return the latest plan of suggested changes of the catalog, or None."""
        row = self.db.execute("SELECT plan FROM tidy_plans").fetchone()
        return json.loads(row[0]) if row else None

    def save_tidy_plan(self, plan: Mapping[str, Any]) -> None:
        """Keep a plan of suggested changes of the catalog in place of the earlier one."""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO tidy_plans VALUES(1,?)", (json.dumps(plan),)
            )

    def domain_files(self) -> dict[str, int]:
        """Count the tracked code files that each domain names."""
        # A background domain names its files too, so count it like the others.
        nodes = {key: {**node, "background": False} for key, node in self.nodes.items()}
        names = module_names(nodes)
        counts = dict.fromkeys(self.nodes, 0)
        for path in tracked_code_files(self.root):
            for key in path_domains(path, nodes, names):
                counts[key] += 1
        return counts

    def _check_domain_change(self, change: DomainChange, version: str) -> None:
        if self.current_catalog_version() != version:
            raise ValueError(CATALOG_CHANGED)
        if change.id not in self.nodes:
            raise ValueError("Select an existing catalog domain.")
        if isinstance(change, DomainEdit):
            # A local alias can change while the file version stays the same.
            if set(change.shown) != set(self.nodes[change.id].get("aliases", [])):
                raise ValueError(CATALOG_CHANGED)
            if refused := self.refused_aliases(change):
                raise ValueError(next(iter(refused.values())))
        elif isinstance(change, DomainRemoval):
            self._require_unused_domain(change)

    def refused_aliases(self, change: DomainEdit) -> dict[str, str]:
        """Return each added alias that would label tasks of other domains, with the reason.

        An earlier alias stays valid, also with an overlap. Alias overlaps lists it.
        """
        earlier = set(self.nodes[change.id].get("aliases", []))
        kept = [alias for alias in change.aliases if alias in earlier]
        node = {**self.nodes[change.id], "name": change.name, "aliases": kept}
        nodes = {**self.nodes, change.id: node}
        limit = DOMAIN_FIELD_LIMITS["name"]
        refused = {}
        for alias in change.aliases:
            if alias in earlier:
                continue
            if len(alias) > limit:
                refused[alias] = f"An alias can have at most {limit} characters."
            elif reason := self.alias_conflict(
                nodes, change.id, frozenset(terms(alias))
            ):
                refused[alias] = f'"{alias}" cannot be a new alias because {reason}.'
            else:
                kept.append(alias)
        return refused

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

    def _reject_dropped_aliases(self, domain: str, aliases: set[str]) -> None:
        """Keep a dropped alias out of the merged catalog and out of new proposals."""
        self.db.executemany(
            """INSERT INTO alias_proposals(domain,alias,status) VALUES(?,?,'rejected')
            ON CONFLICT(domain,alias) DO UPDATE SET status='rejected'""",
            [(domain, alias) for alias in sorted(aliases) if alias],
        )

    def _move_memories(
        self, change: DomainMerge, nodes: dict[str, dict[str, Any]]
    ) -> None:
        for row in self._domain_records(change.id):
            memory, before = row["id"], self.inspect(row["id"])["record_version"]
            scopes = foreground(nodes, _moved(json.loads(row["scopes"]), change))
            self.db.execute(
                "UPDATE memories SET scopes=? WHERE id=?", (json.dumps(scopes), memory)
            )
            self._stamp_record_scopes(memory, catalog_version(nodes))
            self.db.execute(
                "DELETE FROM record_domain_reviews WHERE memory=?", (memory,)
            )
            # The claim stays the same. So a draft that revises or replaces it stays valid,
            # and an objection of the judge stays open.
            record = self.inspect(memory)
            after = record["record_version"]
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
            self.db.execute(
                """UPDATE proposed_reviews SET record_version=?,record_snapshot=?
                WHERE memory=? AND record_version=?""",
                (
                    after,
                    json.dumps(
                        _record_snapshot(record), sort_keys=True, ensure_ascii=False
                    ),
                    memory,
                    before,
                ),
            )

    def _move_task_domains(self, change: DomainMerge | DomainRemoval) -> None:
        """Replace or drop the domain in the tasks, so an open task can still submit."""
        name = json.dumps(change.id)
        for row in self.db.execute(
            "SELECT id,labels FROM tasks WHERE instr(labels,?)", (name,)
        ).fetchall():
            labels = json.loads(row["labels"])
            for key in LABEL_SCOPES:
                if change.id in (labels.get(key) or []):
                    labels[key] = _moved(labels[key], change)
            labels["scopes"] = labels["scopes"] or ["unknown"]
            self.db.execute(
                "UPDATE tasks SET labels=? WHERE id=?", (json.dumps(labels), row["id"])
            )
        for row in self.db.execute(
            "SELECT task,domains FROM task_domains WHERE instr(domains,?)", (name,)
        ).fetchall():
            before = json.loads(row["domains"])
            if change.id not in before:
                continue
            if domains := _moved(before, change):
                self.db.execute(
                    "UPDATE task_domains SET domains=? WHERE task=?",
                    (json.dumps(domains), row["task"]),
                )
            else:
                self.db.execute("DELETE FROM task_domains WHERE task=?", (row["task"],))

    def _move_kept_overlaps(self, change: DomainMerge | DomainRemoval) -> None:
        """Keep the choice of the user for the overlaps of a domain that merges.

        An overlap between the two merged domains is no overlap in one domain, and a
        removed domain has none.
        """
        if isinstance(change, DomainMerge):
            for column in ("domain", "other"):
                self.db.execute(
                    f"UPDATE OR IGNORE kept_overlaps SET {column}=? WHERE {column}=?",
                    (change.into, change.id),
                )
        self.db.execute(
            "DELETE FROM kept_overlaps WHERE ? IN (domain,other) OR domain=other",
            (change.id,),
        )

    def _move_aliases(self, change: DomainMerge) -> None:
        # An accepted alias stays accepted, also when the other domain has a row for it.
        self.db.execute(
            """UPDATE alias_proposals SET status='accepted' WHERE domain=? AND alias IN
            (SELECT alias FROM alias_proposals WHERE domain=? AND status='accepted')""",
            (change.into, change.id),
        )
        # A phrase that the user rejected for one domain can still name the other one.
        self.db.execute(
            """UPDATE OR IGNORE alias_proposals SET domain=?
            WHERE domain=? AND status!='rejected'""",
            (change.into, change.id),
        )
        self.db.execute("DELETE FROM alias_proposals WHERE domain=?", (change.id,))
        for table in ("module_suggestions", "module_reviews"):
            self.db.execute(
                f"""UPDATE {table}
                SET suggestion=json_set(suggestion,'$.domain',?)
                WHERE json_extract(suggestion,'$.domain')=?""",
                (change.into, change.id),
            )
