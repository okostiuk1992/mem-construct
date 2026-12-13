"""Change the domain catalog of a store, decide its alias proposals, and group its domains."""

import json
import time
from pathlib import Path
from collections.abc import Iterable
from typing import Any

from mem_construct.classification.domain.catalog import (
    checked_catalog,
    KINDS as KIND_WORDS,
    label_words,
    overlapping_domain,
    terms,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_text,
    catalog_version,
    catalog_write_lock,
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


# An alias is a short phrase that a task uses for a domain.
ALIAS_MAX_WORDS, ALIAS_MAX_CHARS, ALIASES_PER_PROPOSAL = 3, 40, 3


# Words that occur in tasks of every domain. An alias of only these words labels any task.
GENERIC_ALIAS_WORDS = frozenset(
    terms(" ".join(KIND_WORDS.values()))
    + """a an and or the for to of in on at by with from into is are be this that it
    code bug error issue task change update test tests file files function class module
    project service data value values new old""".split()
)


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
                    self.nodes = nodes
                    return entry
                raise ValueError(f"The domain ID {domain} already exists.")
            data["domains"].append(entry)
            if self._save_catalog(path, previous, data):
                return entry

    def mark_domain_background(self, domain: str, expected_version: str) -> None:
        """Apply one reviewed change to the catalog that the judge analyzed."""
        path = self.catalog_path()
        previous = catalog_text(path)
        changed = "The catalog changed. Analyze domain skew again."
        if previous is None:
            raise ValueError(changed)
        data = json.loads(previous)
        nodes = checked_catalog(data)
        if domain not in nodes:
            raise ValueError("Select an existing catalog domain.")
        if nodes[domain].get("background"):
            self.nodes = nodes
            return
        if catalog_version(nodes) != expected_version:
            raise ValueError(changed)
        nodes[domain]["background"] = True
        if not self._save_catalog(path, previous, data):
            raise ValueError(changed)

    def _save_catalog(
        self, path: Path, previous: str | None, data: dict[str, Any]
    ) -> bool:
        """Format outside the lock. Save only if the file still matches the input."""
        nodes = checked_catalog(data)
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        text = format_catalog(self.root, path, text, catalog_formatter_setting())
        with catalog_write_lock(self.folder):
            if catalog_text(path) != previous:
                return False
            atomic(path.resolve(), text)
            self.nodes = nodes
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
        return catalog_version(self.nodes)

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

    def _families(self, ids: Iterable[str]) -> set[str]:
        """Return the family of each domain: its parent, or the domain without a parent."""
        return {self.nodes.get(k, {}).get("parent") or k for k in ids}
