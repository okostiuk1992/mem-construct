"""Keep the source lines that a claim depends on, and report the lines that a commit removed."""

from collections.abc import Iterable
from typing import TypedDict

from mem_construct.memory.application.store_tasks import TaskStore
from mem_construct.memory.domain.records import (
    VERIFIABLE_STATUSES,
    RecordChangedError,
)
from mem_construct.memory.domain.source_lines import SourceLine, checked_source_lines
from mem_construct.workspace.infrastructure.source_lines import (
    LineState,
    SavedLine,
    source_line_states,
    worktree_has_line,
)


LINES_CHANGED = "The source lines changed. Reload the record before you change them."


class SourceLineStatus(TypedDict):
    path: str
    line: str
    state: LineState
    # The commit that removed the line, or None when no commit removed it.
    commit: str | None


def removed_source(lines: Iterable[SourceLineStatus]) -> bool:
    """Whether a commit removed a line that the claim depends on."""
    return any(line["state"] == "removed" for line in lines)


class SourceLineStore(TaskStore):
    def source_lines(self, memory: int) -> list[SourceLineStatus]:
        """Compare the source lines of a record with HEAD."""
        return self.all_source_lines([memory]).get(memory, [])

    def all_source_lines(
        self, memories: Iterable[int] | None = None
    ) -> dict[int, list[SourceLineStatus]]:
        """Compare the source lines of candidates and active records with HEAD."""
        rows = self.db.execute(
            f"""SELECT s.memory,s.path,s.line,s.revision FROM record_source_lines s
            JOIN memories m ON m.id=s.memory
            WHERE m.status IN ({",".join("?" * len(VERIFIABLE_STATUSES))})
            ORDER BY s.memory,s.rowid""",
            VERIFIABLE_STATUSES,
        ).fetchall()
        wanted = None if memories is None else set(memories)
        rows = [row for row in rows if wanted is None or row["memory"] in wanted]
        if not rows:
            return {}

        states = source_line_states(
            self.root,
            self.head(),
            [SavedLine(row["path"], row["line"], row["revision"]) for row in rows],
        )
        found: dict[int, list[SourceLineStatus]] = {}
        for row, (state, commit) in zip(rows, states, strict=True):
            found.setdefault(row["memory"], []).append(
                SourceLineStatus(
                    path=row["path"], line=row["line"], state=state, commit=commit
                )
            )
        return found

    def save_source_lines(
        self,
        memory: int,
        lines: object,
        previous: object = None,
    ) -> list[SourceLineStatus]:
        """Replace the source lines of a record. The claim and its verification stay unchanged.

        A line that stays keeps its revision, so a removed line keeps its flag. With
        previous, refuse when another process changed the lines.
        """
        checked = checked_source_lines(lines)
        stored = self._saved_lines(memory)
        if previous is not None and checked_source_lines(previous) != [
            SourceLine(path=item.path, line=item.line) for item in stored
        ]:
            raise RecordChangedError(LINES_CHANGED)
        revisions = {(item.path, item.line): item.revision for item in stored}
        # Read the files before the write transaction.
        self.existing_source_lines(
            [item for item in checked if (item["path"], item["line"]) not in revisions]
        )
        head = self.head()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            record = self.one("SELECT status FROM memories WHERE id=?", (memory,))
            if record["status"] not in VERIFIABLE_STATUSES:
                raise RecordChangedError("Select a candidate or an active record.")
            if self._saved_lines(memory) != stored:
                raise RecordChangedError(LINES_CHANGED)
            self.db.execute("DELETE FROM record_source_lines WHERE memory=?", (memory,))
            self._insert_source_lines(
                memory,
                [
                    SavedLine(
                        item["path"],
                        item["line"],
                        revisions.get((item["path"], item["line"]), head),
                    )
                    for item in checked
                ],
            )
        return self.source_lines(memory)

    def _saved_lines(self, memory: int) -> list[SavedLine]:
        return [
            SavedLine(row["path"], row["line"], row["revision"])
            for row in self.db.execute(
                """SELECT path,line,revision FROM record_source_lines
                WHERE memory=? ORDER BY rowid""",
                (memory,),
            )
        ]

    def existing_source_lines(self, lines: object) -> list[SourceLine]:
        """Validate the lines, and refuse a line that no worktree of the repository has."""
        checked = checked_source_lines(lines)
        for item in checked:
            if not worktree_has_line(self.root, item["path"], item["line"]):
                raise ValueError(
                    f"The file {item['path']} does not contain this line: {item['line']}"
                )
        return checked

    def _insert_source_lines(self, memory: int, lines: Iterable[SavedLine]) -> None:
        """Add the lines inside the caller's transaction."""
        self.db.executemany(
            "INSERT INTO record_source_lines(memory,path,line,revision) VALUES(?,?,?,?)",
            [(memory, *item) for item in lines],
        )
