"""Change the domain catalog of a store, decide its alias proposals, and group its domains."""

import json
import sqlite3
import time
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypedDict

from mem_construct.classification.domain.catalog import (
    ALIAS_MAX_CHARS,
    ALIAS_MAX_WORDS,
    OVERLAP_FIELDS,
    checked_catalog,
    catalog_overlaps,
    catalog_words,
    label_words,
    GENERIC_ALIAS_WORDS,
    overlapping_domain,
    terms,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog,
    catalog_text,
    catalog_version,
    judged_catalog_version,
    catalog_write_lock,
    file_kept_overlaps,
    format_catalog,
    read_catalog,
)
from mem_construct.memory.domain.tasks import (
    DomainReview,
    DomainSuggestion,
    domain_review_status,
)
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.settings import (
    catalog_formatter_setting,
)
from mem_construct.memory.application.store_connection import StoreConnection


# Older versions added these lines to a stored query. The rest is the words of the user.
PROMPT_SUFFIXES = ("\nMatching verified rule: ", "\nVerified example reference: ")


ALIASES_PER_PROPOSAL = 3
# Edits of the catalog often come in a series. An automatic check waits for the last one.
CATALOG_QUIET_SECONDS = 300


class TaskLookup(TypedDict):
    task: str
    prompt: str
    domains: list[str]
    delivered: list[int]
    # The UTC date of the lookup. A lookup of an older store has none.
    created: str | None


class PromoteAliasesResult(TypedDict):
    promoted: list[dict[str, Any]]
    already_in_catalog: list[int]
    catalog: str


CATALOG_CHANGED = "The catalog changed. Reload the page."


class CatalogChanged(ValueError):
    """The catalog changed after the caller read it. A caller that waits for the judge
    catches this, because the change is no failure of its run."""

    def __init__(self) -> None:
        super().__init__(CATALOG_CHANGED)


class KeptOverlap(TypedDict):
    """An overlap of the catalog that the user decided to keep.

    shared tells that the catalog file holds the choice, for the team. Without it, only
    this store holds the choice.
    """

    domain: str
    alias: str
    also_labels: str
    shared: bool


def overlap_key(overlap: Mapping[str, object]) -> tuple[object, object, object]:
    """Return the columns of kept_overlaps for an overlap of the catalog."""
    return overlap["domain"], overlap["alias"], overlap["also_labels"]


class CatalogStore(StoreConnection):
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
                    self._file_catalog_version = catalog_version(nodes)
                    self.nodes = self._merge_local_aliases(nodes)
                    return entry
                raise ValueError(f"The domain ID {domain} already exists.")
            data["domains"].append(entry)
            if self._save_catalog(path, previous, data):
                return entry

    def mark_domain_background(self, domain: str, expected_version: str) -> None:
        self.set_domain_priorities({domain: True}, expected_version)

    def store_data_version(self) -> int:
        """Detect commits from other connections during a catalog update."""
        return int(self.db.execute("PRAGMA data_version").fetchone()[0])

    def set_domain_priorities(
        self,
        changes: dict[str, bool],
        expected_version: str,
        *,
        data_version: int | None = None,
        expected_target: Path | None = None,
    ) -> None:
        """Save the reviewed priorities together or reject the entire change."""
        path = self.catalog_path()
        target = path.resolve()
        changed = "The catalog changed. Analyze domain health again."
        if expected_target is not None and target != expected_target:
            raise ValueError(changed)
        previous = catalog_text(target)
        if previous is None:
            raise ValueError(changed)
        data = json.loads(previous)
        nodes = checked_catalog(data)
        if not changes or changes.keys() - nodes.keys():
            raise ValueError("Select an existing catalog domain.")
        if all(
            nodes[key].get("background", False) == flag for key, flag in changes.items()
        ):
            self._file_catalog_version = catalog_version(nodes)
            self.nodes = self._merge_local_aliases(nodes)
            return
        if catalog_version(nodes) != expected_version:
            raise ValueError(changed)
        for key, flag in changes.items():
            nodes[key]["background"] = flag
        if not self._save_catalog(path, previous, data, data_version, target):
            raise ValueError(changed)

    def _save_catalog(
        self,
        path: Path,
        previous: str | None,
        data: dict[str, Any],
        data_version: int | None = None,
        target: Path | None = None,
        move_data: Callable[[], None] | None = None,
    ) -> bool:
        """Format outside the lock. Save only if the file still matches the input.

        move_data changes the stored data that names the domains, in the same transaction.
        """
        target = target or path.resolve()
        nodes = checked_catalog(data)
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        text = format_catalog(self.root, path, text, catalog_formatter_setting())
        with catalog_write_lock(self.folder), self.db:
            if path.resolve() != target or catalog_text(target) != previous:
                return False
            if data_version is not None:
                self.db.execute("BEGIN IMMEDIATE")
                if self.store_data_version() != data_version:
                    raise ValueError(
                        "The store changed during the save. Preview the changes again."
                    )
            if move_data is not None:
                self.db.execute("BEGIN IMMEDIATE")
                move_data()
            atomic(target, text)
            if move_data is not None and previous is not None:
                try:
                    self.db.commit()
                except sqlite3.Error:
                    # The memories keep the old domains, so the file must keep them too.
                    atomic(target, previous)
                    raise
            self._file_catalog_version = catalog_version(nodes)
            self.nodes = self._merge_local_aliases(nodes)
            return True

    def confirm_task_domains(self, task: str, domains: list[str]) -> list[str]:
        """Save the user's classification independently of lookup labels.

        Keep the catalog version, so a later catalog edit asks for a new review.
        """
        with catalog_write_lock(self.folder), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._write_task_domains(task, domains)

    def accept_task_domain_review(
        self, task: str, checked: float, current: list[str], suggested: list[str]
    ) -> list[str]:
        """Accept only the difference that the operator reviewed."""
        with catalog_write_lock(self.folder), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                """SELECT r.suggestions,r.catalog_version,t.labels,d.domains
                FROM domain_reviews r JOIN tasks t ON t.id=r.task
                LEFT JOIN task_domains d ON d.task=r.task
                WHERE r.task=? AND r.checked=? AND r.status='differs'""",
                (task, checked),
            ).fetchone()
            if row is None:
                raise ValueError("The domain review changed. Review the task again.")
            actual = (
                json.loads(row["domains"])
                if row["domains"] is not None
                else json.loads(row["labels"])["scopes"]
            )
            if actual != current or suggested != [
                item["id"] for item in json.loads(row["suggestions"])
            ]:
                raise ValueError("The domains changed. Review the task again.")
            return self._write_task_domains(task, suggested, row["catalog_version"])

    def _write_task_domains(
        self, task: str, domains: list[str], expected_catalog: str | None = None
    ) -> list[str]:
        """Save domains inside the catalog lock and the caller's transaction."""
        selected = list(dict.fromkeys(domains))
        nodes = read_catalog(self.catalog_path())
        version = catalog_version(nodes)
        if expected_catalog is not None and version != expected_catalog:
            raise ValueError("The catalog changed. Revalidate the task domains.")
        unknown = sorted(set(selected) - nodes.keys())
        if unknown:
            raise ValueError(f"Unknown domain IDs: {', '.join(unknown)}.")
        if (
            self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
            is None
        ):
            raise ValueError(f"Task {task} does not exist.")
        self.db.execute(
            """INSERT INTO task_domains(task,domains,catalog_version) VALUES (?,?,?)
            ON CONFLICT(task) DO UPDATE SET domains=excluded.domains,
            catalog_version=excluded.catalog_version""",
            (task, json.dumps(selected), version),
        )
        # The user decided the domains, so a judge suggestion has no purpose.
        self.db.execute("DELETE FROM domain_reviews WHERE task=?", (task,))
        return selected

    def current_catalog_version(self) -> str:
        return self._file_catalog_version

    def catalog_quiet_wait(self) -> float | None:
        """Return the seconds until the catalog file counts as quiet, or None without a file."""
        try:
            changed_at = self.catalog_path().stat().st_mtime
        except FileNotFoundError:
            return None
        return max(changed_at + CATALOG_QUIET_SECONDS - time.time(), 0.0)

    def equivalent_catalog_versions(self) -> set[str]:
        """Return the catalog versions that the judge reads like the current catalog."""
        rows = self.db.execute(
            "SELECT catalog_version FROM judged_catalogs WHERE judged_version=?",
            (judged_catalog_version(self.nodes),),
        )
        return {self.current_catalog_version(), *(row[0] for row in rows)}

    def record_domain_review(
        self,
        task: str,
        checked_version: str,
        suggestions: list[DomainSuggestion] | None,
        error: str | None = None,
    ) -> DomainReview:
        """Keep a judge domain check of a task until the user decides on it.

        A failure or a difference stays. When the judge agrees, nothing waits for
        the user. Confirmed domains of an older catalog are then confirmed for
        the catalog that the judge read, if that catalog is still current.
        """
        if (suggestions is None) == (error is None):
            raise ValueError("Supply domain suggestions or the judge error.")
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                """SELECT t.labels,d.domains,d.catalog_version FROM tasks t
                LEFT JOIN task_domains d ON d.task=t.id WHERE t.id=?""",
                (task,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Task {task} does not exist.")
            review = DomainReview(
                status="failed",
                suggestions=suggestions or [],
                error=error,
                checked=now,
            )
            confirmed = json.loads(row["domains"]) if row["domains"] else None
            if suggestions is not None:
                current = (
                    confirmed
                    if confirmed is not None
                    else json.loads(row["labels"])["scopes"]
                )
                review["status"] = domain_review_status(
                    current, [suggestion["id"] for suggestion in suggestions]
                )
            if review["status"] != "agrees":
                self.db.execute(
                    """INSERT OR REPLACE INTO domain_reviews
                    (task,status,suggestions,error,catalog_version,checked)
                    VALUES (?,?,?,?,?,?)""",
                    (
                        task,
                        review["status"],
                        json.dumps(review["suggestions"], ensure_ascii=False),
                        error,
                        checked_version,
                        now,
                    ),
                )
                return review
            self.db.execute("DELETE FROM domain_reviews WHERE task=?", (task,))
            if (
                confirmed is not None
                and checked_version == self.current_catalog_version()
            ):
                self.db.execute(
                    "UPDATE task_domains SET catalog_version=? WHERE task=?",
                    (checked_version, task),
                )
        return review

    def dismiss_domain_review(self, task: str) -> None:
        """Drop the judge domain check of a task. The domains stay as they are."""
        with self.db:
            self.db.execute("DELETE FROM domain_reviews WHERE task=?", (task,))

    @staticmethod
    def alias_conflict(
        nodes: dict[str, dict[str, Any]],
        domain: str,
        words: frozenset[str],
        *,
        module: bool = False,
    ) -> str | None:
        """Return why an alias, or the name of a module, cannot name the domain, or None."""
        if words <= GENERIC_ALIAS_WORDS:
            return "it holds only generic words"
        if words in label_words(nodes[domain]):
            return "the domain already has it"
        other = overlapping_domain(
            nodes, catalog_words(nodes), domain, words, module=module
        )
        return f"it overlaps domain {other}" if other else None

    def kept_overlaps(self) -> list[KeptOverlap]:
        """Return the overlaps of the catalog that the user or the team decided to keep."""
        shared = {overlap_key(row) for row in file_kept_overlaps(self.catalog_path())}
        kept = shared | {overlap_key(row) for row in self._local_kept_overlaps()}
        return [
            KeptOverlap(
                domain=overlap["domain"],
                alias=overlap["alias"],
                also_labels=overlap["also_labels"],
                shared=overlap_key(overlap) in shared,
            )
            for overlap in catalog_overlaps(self.nodes)
            if overlap_key(overlap) in kept
        ]

    def _local_kept_overlaps(self) -> list[dict[str, str]]:
        rows = self.db.execute("SELECT domain,alias,other FROM kept_overlaps")
        return [dict(zip(OVERLAP_FIELDS, row)) for row in rows]

    def keep_overlaps(self, overlaps: list[dict[str, str]]) -> None:
        """Keep these overlaps of the catalog, so the Domains page lists them apart."""
        current = {overlap_key(overlap) for overlap in catalog_overlaps(self.nodes)}
        if any(overlap_key(overlap) not in current for overlap in overlaps):
            raise ValueError(CATALOG_CHANGED)
        # The catalog file is the one place of a shared choice.
        shared = {overlap_key(row) for row in file_kept_overlaps(self.catalog_path())}
        new = [overlap for overlap in overlaps if overlap_key(overlap) not in shared]
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO kept_overlaps VALUES(:domain,:alias,:also_labels)",
                new,
            )

    def share_overlaps(self) -> int:
        """Move the kept overlaps of this store into the catalog file, and return their number.

        The file is then the one place of the choice, and the team gets it with the catalog.
        An overlap of an alias that is only in this store stays here, because the file
        does not have the alias.
        """
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            raise ValueError(f"The catalog {path} does not exist.")
        data = json.loads(previous)
        in_file = {
            overlap_key(overlap) for overlap in catalog_overlaps(checked_catalog(data))
        }
        listed = data.get("kept_overlaps", [])
        shared = {overlap_key(row) for row in listed}
        local = [
            row for row in self._local_kept_overlaps() if overlap_key(row) in in_file
        ]
        new = [row for row in local if overlap_key(row) not in shared]
        if not new:
            # A row that the file already holds is a second copy of the choice.
            with self.db:
                self._forget_kept_overlaps(local)
            return 0
        data["kept_overlaps"] = [*listed, *new]

        def move_data() -> None:
            # Another server can list an overlap again while the formatter runs.
            if self._forget_kept_overlaps(local) != len(local):
                raise ValueError(CATALOG_CHANGED)

        if not self._save_catalog(path, previous, data, move_data=move_data):
            raise ValueError(CATALOG_CHANGED)
        return len(new)

    def restore_overlaps(self, overlaps: list[dict[str, str]]) -> None:
        """List these overlaps again as work for the user. A shared choice leaves the file."""
        keys = {overlap_key(overlap) for overlap in overlaps}
        path = self.catalog_path()
        previous = catalog_text(path)
        data = json.loads(previous) if previous is not None else {}
        if previous is not None:
            checked_catalog(data)
        listed = data.get("kept_overlaps", [])
        left = [row for row in listed if overlap_key(row) not in keys]
        if len(left) == len(listed):
            # Another server can share the overlap now. The file then needs this change too.
            with catalog_write_lock(self.folder), self.db:
                if catalog_text(path) != previous:
                    raise ValueError(CATALOG_CHANGED)
                self._forget_kept_overlaps(overlaps)
            return
        data["kept_overlaps"] = left
        if not left:
            del data["kept_overlaps"]

        def move_data() -> None:
            self._forget_kept_overlaps(overlaps)

        if not self._save_catalog(path, previous, data, move_data=move_data):
            raise ValueError(CATALOG_CHANGED)

    def _forget_kept_overlaps(self, overlaps: list[dict[str, str]]) -> int:
        """Delete these overlaps from the store, and return the number of deleted rows."""
        deleted = self.db.executemany(
            "DELETE FROM kept_overlaps WHERE domain=:domain AND alias=:alias AND other=:also_labels",
            overlaps,
        )
        return deleted.rowcount

    def recent_prompts(self, limit: int) -> list[str]:
        """Return the first prompt of each recent task, newest first."""
        return [row["prompt"] for row in self.recent_task_lookups(limit)]

    def recent_task_lookups(self, limit: int) -> list[TaskLookup]:
        """Read the first hook lookup for each recent task."""
        # Only the hook writes host_turns, and its event ID is the turn. An MCP search
        # can come first, and its query is the wording of the agent.
        rows = self.db.execute(
            """SELECT e.task,e.result,e.records,d.created FROM events e JOIN (
                SELECT e2.task, min(e2.seq) AS seq FROM events e2
                JOIN host_turns h ON h.task=e2.task AND h.turn=e2.event GROUP BY e2.task
            ) f ON e.seq=f.seq LEFT JOIN lookup_dates d ON d.lookup=e.seq
            ORDER BY e.seq DESC LIMIT ?""",
            (limit,),
        )

        lookups = []
        for task, result, records, created in rows:
            lookup = json.loads(result)
            query = lookup.get("query")
            if isinstance(query, str) and query.strip():
                # The hook can add a matching rule or an example reference to the query.
                for suffix in PROMPT_SUFFIXES:
                    query = query.split(suffix)[0]
                lookups.append(
                    TaskLookup(
                        task=task,
                        prompt=query,
                        domains=lookup.get("scopes") or [],
                        delivered=json.loads(records),
                        created=created,
                    )
                )
        return lookups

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
                # The file no longer holds a promoted alias, so the user can decide again.
                removed = row is not None and row[0] == "promoted" and not reason
                if row is not None and not removed:
                    reason = f"it is already {row[0]}"
                if reason:
                    skipped.append({"alias": phrase, "reason": reason})
                    continue
                self.db.execute(
                    """INSERT INTO alias_proposals(task,domain,alias) VALUES(?,?,?)
                    ON CONFLICT(domain,alias) DO UPDATE SET task=excluded.task,status='pending'""",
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

    def decide_alias(self, proposal: int, accept: bool) -> dict:
        """Accept a proposal into local store state, or reject it."""
        status = "accepted" if accept else "rejected"
        path = self.catalog_path()
        disk_nodes: dict[str, dict[str, Any]] | None = None
        if accept:
            if not path.exists():
                raise ValueError(f"The catalog {path} does not exist.")
            disk_nodes = read_catalog(path)

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._pending_alias(proposal)
            if accept:
                assert disk_nodes is not None
                effective = self._merge_local_aliases(disk_nodes)
                node = effective.get(row["domain"])
                if node is None:
                    raise ValueError(f"The catalog has no domain {row['domain']}.")
                if row["alias"] not in node.get("aliases", []):
                    reason = self.alias_conflict(
                        effective, row["domain"], frozenset(row["alias"].split())
                    )
                    if reason:
                        raise ValueError(f"Reject this proposal: {reason}.")
            self.db.execute(
                "UPDATE alias_proposals SET status=? WHERE id=?", (status, proposal)
            )
        if disk_nodes is not None:
            self._file_catalog_version = catalog_version(disk_nodes)
            self.nodes = self._merge_local_aliases(disk_nodes)
        return {**row, "status": status}

    def withdraw_aliases(self, proposals: list[int]) -> list[dict]:
        """Take back accepted aliases that the catalog file does not hold, all or none."""
        # A promotion publishes under the same lock, so it cannot include these aliases.
        with catalog_write_lock(self.folder), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            local = {row["id"]: row for row in self.local_aliases()}
            if not local.keys() >= set(proposals):
                raise ValueError("Select local accepted aliases.")
            self.db.executemany(
                "UPDATE alias_proposals SET status='rejected' WHERE id=?",
                [(proposal,) for proposal in proposals],
            )
        self.nodes = self._merge_local_aliases(catalog(self.root))
        return [{**local[proposal], "status": "rejected"} for proposal in proposals]

    def local_aliases(self) -> list[dict]:
        """Return locally accepted aliases that are not yet in the catalog file."""
        disk_nodes = catalog(self.root)
        rows = self.db.execute(
            "SELECT id,task,domain,alias,status FROM alias_proposals WHERE status='accepted' ORDER BY id"
        ).fetchall()
        return [
            dict(row)
            for row in rows
            if row["domain"] in disk_nodes
            and row["alias"] not in disk_nodes[row["domain"]].get("aliases", [])
        ]

    def select_accepted_aliases(self, proposals: Iterable[int]) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(proposals))
        if not ids:
            raise ValueError("Select at least one accepted alias proposal.")
        rows: list[dict[str, Any]] = []
        for proposal in ids:
            row = self.db.execute(
                "SELECT id,task,domain,alias,status FROM alias_proposals WHERE id=?",
                (proposal,),
            ).fetchone()
            if row is None or row["status"] not in ("accepted", "promoted"):
                raise ValueError("Select an accepted alias proposal.")
            rows.append(dict(row))
        return rows

    def _apply_aliases_to_catalog(
        self, rows: list[dict[str, Any]], previous: str, path: Path
    ) -> tuple[str, list[dict[str, Any]], list[int], dict[str, dict[str, Any]]]:
        data = json.loads(previous)
        nodes = checked_catalog(data)
        promoted: list[dict[str, Any]] = []
        already: list[int] = []
        for row in rows:
            node = nodes.get(row["domain"])
            if node is None:
                raise ValueError(f"The catalog has no domain {row['domain']}.")
            if row["alias"] in node.get("aliases", []):
                already.append(int(row["id"]))
                continue
            reason = self.alias_conflict(
                nodes, row["domain"], frozenset(row["alias"].split())
            )
            if reason:
                raise ValueError(f"Reject this proposal: {reason}.")
            node.setdefault("aliases", []).append(row["alias"])
            promoted.append(row)

        formatted = previous
        if promoted:
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            formatted = format_catalog(
                self.root, path, text, catalog_formatter_setting()
            )
        return formatted, promoted, already, nodes

    def prepare_catalog_promotion(
        self, previous: str, proposals: Iterable[int] | None = None
    ) -> tuple[str, PromoteAliasesResult]:
        """Validate and format accepted aliases against a catalog snapshot without writing."""
        path = self.catalog_path()
        if proposals is not None:
            rows = self.select_accepted_aliases(proposals)
        else:
            disk_nodes = checked_catalog(json.loads(previous))
            accepted = self.db.execute(
                "SELECT id,task,domain,alias,status FROM alias_proposals WHERE status='accepted' ORDER BY id"
            ).fetchall()
            rows = [
                dict(row)
                for row in accepted
                if row["domain"] in disk_nodes
                and row["alias"] not in disk_nodes[row["domain"]].get("aliases", [])
            ]
            if not rows:
                return previous, {
                    "promoted": [],
                    "already_in_catalog": [],
                    "catalog": str(path),
                }
        formatted, promoted, already, _ = self._apply_aliases_to_catalog(
            rows, previous, path
        )
        return formatted, {
            "promoted": promoted,
            "already_in_catalog": already,
            "catalog": str(path),
        }

    def promote_aliases(
        self, proposals: Iterable[int] | None = None
    ) -> PromoteAliasesResult:
        """Write selected or all local accepted aliases into the catalog file."""
        path = self.catalog_path()
        if proposals is not None:
            rows = self.select_accepted_aliases(proposals)
        else:
            rows = self.local_aliases()
            if not rows:
                return {"promoted": [], "already_in_catalog": [], "catalog": str(path)}

        while True:
            previous = catalog_text(path)
            if previous is None:
                raise ValueError(f"The catalog {path} does not exist.")
            formatted, promoted, already, nodes = self._apply_aliases_to_catalog(
                rows, previous, path
            )
            if promoted:
                with catalog_write_lock(self.folder):
                    if catalog_text(path) != previous:
                        continue
                    # The user can withdraw an alias while the formatter runs.
                    self.select_accepted_aliases(row["id"] for row in rows)
                    atomic(path.resolve(), formatted)
            self._file_catalog_version = catalog_version(nodes)
            self.nodes = self._merge_local_aliases(nodes)
            return {
                "promoted": promoted,
                "already_in_catalog": already,
                "catalog": str(path),
            }

    def _families(self, ids: Iterable[str]) -> set[str]:
        """Return the family of each domain: its parent, or the domain without a parent."""
        return {self.nodes.get(k, {}).get("parent") or k for k in ids}
