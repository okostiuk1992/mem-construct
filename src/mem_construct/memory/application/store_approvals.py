"""Keep the test commands and the runs that approve a candidate without the user."""

import json
import time
from collections.abc import Iterator
from typing import Any

from mem_construct.classification.infrastructure.catalog_files import (
    list_code_files,
    worktree_code_files,
)
from mem_construct.embedding.infrastructure.embedder import embed
from mem_construct.memory.application.store_domains import DomainStore
from mem_construct.memory.domain.records import (
    AUTOMATIC_KINDS,
    STANDARD_TEST_COMMANDS,
    RecordChangedError,
    allows_command,
    can_approve_automatically,
    checked_approval_commands,
    names_tracked_tests,
    possible_relation,
    test_runner_command,
)
from mem_construct.memory.domain.sharing import SECRET
from mem_construct.workspace.infrastructure.project import (
    has_tracked_changes,
    non_portable_check_argument,
    uncommitted_new_files,
)
from mem_construct.workspace.infrastructure.settings import (
    automatic_approval_setting,
)

# A longer check stops, and the candidate waits for the user.
AUTOMATIC_CHECK_SECONDS = 600
# A run without a result after this time was stopped with its process.
AUTOMATIC_CLAIM_SECONDS = AUTOMATIC_CHECK_SECONDS + 60
# A run that has no result yet. Two test runs at a time can disturb each other.
RUNNING_CHECK = "SELECT 1 FROM automatic_checks WHERE output IS NULL AND started>?"
# A draft of one task that no user, no revision and no team import depends on.
ROUTINE_DRAFTS = f"""SELECT id FROM memories m WHERE task=? AND status='candidate'
 AND is_revision=0 AND replaced_by IS NULL AND kind IN ({",".join("?" * len(AUTOMATIC_KINDS))})
 AND NOT EXISTS(SELECT 1 FROM team_events t WHERE t.memory=m.id)"""


class ApprovalStore(DomainStore):
    def approval_commands(self) -> list[list[str]]:
        """Return the commands that the user listed for this project."""
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT command FROM approval_commands ORDER BY rowid"
            )
        ]

    def allowed_commands(self) -> list[list[str]]:
        """Return the commands that can approve now. The list of the project replaces the standard one."""
        if not automatic_approval_setting():
            return []
        return self.approval_commands() or STANDARD_TEST_COMMANDS

    def suggest_approval_commands(self) -> list[list[str]]:
        """Return the commands that verified several active memories, most used first."""
        rows = self.db.execute(
            """SELECT c.command FROM checks c JOIN memories m ON m.id=c.memory
            WHERE m.status='active'"""
        )
        counts: dict[tuple[str, ...], int] = {}
        for row in rows:
            command = json.loads(row[0])
            start = tuple(test_runner_command(command) or command)
            counts[start] = counts.get(start, 0) + 1
        allowed = self.allowed_commands()
        return [
            list(command)
            for command in sorted(
                counts, key=lambda command: (-counts[command], command)
            )
            if counts[command] > 1 and list(command) not in allowed
        ]

    def save_approval_commands(self, commands: list[list[str]]) -> None:
        """Replace the list of the project. An empty list allows the standard test commands."""
        for command in checked_approval_commands(commands):
            self._check_portable_command(command)
        with self.db:
            self.db.execute("DELETE FROM approval_commands")
            self.db.executemany(
                "INSERT OR IGNORE INTO approval_commands(command) VALUES(?)",
                [(json.dumps(command),) for command in commands],
            )

    def is_committed(self, head: str) -> bool:
        """Whether the worktree holds the files of this commit, without new code files.

        The user edits the domain catalog on its own, so its changes do not count.
        """
        return (
            head != "unborn"
            and self.head() == head
            and not has_tracked_changes(self.root, ignore=self._catalog_in(self.root))
            and uncommitted_new_files(self.root).isdisjoint(
                worktree_code_files(self.root)
            )
        )

    def automatic_candidates(self, task: str) -> Iterator[dict[str, Any]]:
        """Yield each candidate of the task that a passing check can approve.

        Each step reads the current commands and records, so a change by the user counts at
        once. A candidate with an earlier run or decision stays with the user.
        """
        if not self.allowed_commands():
            return
        ids = [
            row["id"]
            for row in self.db.execute(
                f"""{ROUTINE_DRAFTS}
                AND EXISTS(SELECT 1 FROM proposed_checks c WHERE c.memory=m.id)
                AND NOT EXISTS(SELECT 1 FROM automatic_checks a WHERE a.memory=m.id)
                ORDER BY id""",
                (task, *AUTOMATIC_KINDS),
            )
        ]
        for memory in ids:
            record = self.read_automatic_candidate(memory)
            if record is not None:
                yield record

    def read_automatic_candidate(self, memory: int) -> dict[str, Any] | None:
        """Return the record while a passing check can approve it, or None."""
        commands = self.allowed_commands()
        command = self.inspect(memory)["proposed_check"]
        # The full review reads Git, so do it only for an allowed command.
        if not command or not any(allows_command(a, command) for a in commands):
            return None
        # The user wrote a command of the list, so only added arguments need the check.
        if command not in commands and not names_tracked_tests(
            command, list_code_files(self.root, "--cached")
        ):
            return None
        record = self.read_record_review(memory)
        if record is None or not can_approve_automatically(record, commands):
            return None
        # A memory without a domain of the catalog needs the user to select one.
        if self.nodes and json.loads(record["scopes"]) == ["unknown"]:
            return None
        if non_portable_check_argument(command, self.root) is not None:
            return None

        replaced = {old["id"] for old in record["replaces"]}
        routine = {
            row["id"]
            for row in self.db.execute(
                ROUTINE_DRAFTS, (record["task"], *AUTOMATIC_KINDS)
            )
        }
        if not replaced <= routine or self._has_competing_draft(record, replaced):
            return None
        return record

    def _has_competing_draft(self, record: dict[str, Any], replaced: set[int]) -> bool:
        """Whether another draft repeats or contradicts this one, so the user compares them."""
        drafts = self.db.execute(
            "SELECT id,text FROM memories WHERE status='candidate' AND id<>?",
            (record["id"],),
        )
        return any(
            row["id"] not in replaced
            and possible_relation(record["text"], row["text"])
            in ("conflict", "duplicate")
            for row in drafts
        )

    def repeats_active_memory(self, text: str) -> bool:
        """Whether an active memory can say the same, also when the worker gives no answer."""
        if self._nearest_active_record(text) is not None:
            return True
        indexed = self.db.execute("SELECT 1 FROM vector_sources LIMIT 1").fetchone()
        return bool(indexed) and embed([text]) is None

    def claim_automatic_check(self, memory: int) -> bool:
        """Reserve the one automatic run of a candidate, while no other run of the project works."""
        now = time.time()
        with self.db:
            return bool(
                self.db.execute(
                    f"""INSERT OR IGNORE INTO automatic_checks(memory,started)
                    SELECT ?,? WHERE NOT EXISTS({RUNNING_CHECK})""",
                    (memory, now, now - AUTOMATIC_CLAIM_SECONDS),
                ).rowcount
            )

    def release_automatic_check(self, memory: int) -> None:
        """Let a later stop repeat a run that did not check the committed files."""
        with self.db:
            self.db.execute("DELETE FROM automatic_checks WHERE memory=?", (memory,))

    def save_automatic_check(
        self, memory: int, exit_code: int | None, output: str
    ) -> None:
        with self.db:
            self.db.execute(
                "UPDATE automatic_checks SET exit_code=?,output=? WHERE memory=?",
                (exit_code, SECRET.sub("[redacted]", output), memory),
            )

    def require_automatic_candidate(self, memory: int) -> None:
        """Refuse the approval when the user must decide now. Call it in the transaction."""
        if self.read_automatic_candidate(memory) is None:
            raise RecordChangedError("This memory needs the decision of the user.")
