"""Keep the source lines that a claim depends on, and report the lines that a commit removed."""

import json
from collections.abc import Iterable
from typing import TypedDict

from mem_construct.memory.application.store_modules import ModuleStore
from mem_construct.memory.domain.records import (
    VERIFIABLE_STATUSES,
    RecordChangedError,
    claim_paths,
)
from mem_construct.memory.domain.source_lines import SourceLine, checked_source_lines
from mem_construct.workspace.infrastructure.project import git_paths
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


class SourceLineStore(ModuleStore):
    def source_lines(self, memory: int) -> list[SourceLineStatus]:
        """Compare the source lines of a record with HEAD."""
        return self.all_source_lines([memory]).get(memory, [])

    def all_source_lines(
        self, memories: Iterable[int] | None = None
    ) -> dict[int, list[SourceLineStatus]]:
        """Compare the source lines of verifiable records with HEAD."""
        restriction = ""
        parameters = list(VERIFIABLE_STATUSES)
        if memories is not None:
            wanted = list(memories)
            if not wanted:
                return {}
            restriction = "AND s.memory IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(wanted))
        rows = self.db.execute(
            f"""SELECT s.memory,s.path,s.line,s.revision FROM record_source_lines s
            JOIN memories m ON m.id=s.memory
            WHERE m.status IN ({",".join("?" * len(VERIFIABLE_STATUSES))})
            {restriction} ORDER BY s.memory,s.rowid""",
            parameters,
        ).fetchall()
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

    def _prepare_source_lines(
        self, memory: int, lines: object, previous: object, expected_head: str | None
    ) -> tuple[list[SavedLine], list[SavedLine]]:
        """Validate replacements before the transaction. Preserve the revision of each unchanged line."""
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
        if expected_head is not None and head != expected_head:
            raise RecordChangedError("The repository changed. Reload the memory.")
        replacements = [
            SavedLine(
                item["path"],
                item["line"],
                revisions.get((item["path"], item["line"]), head),
            )
            for item in checked
        ]
        return stored, replacements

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

    def source_line_paths(self, memories: Iterable[int]) -> dict[int, set[str]]:
        """Return stored source-line paths grouped by memory ID without Git checks."""
        wanted = list(memories)
        if not wanted:
            return {}
        rows = self.db.execute(
            """SELECT memory,path FROM record_source_lines
            WHERE memory IN (SELECT value FROM json_each(?))""",
            (json.dumps(wanted),),
        ).fetchall()
        paths: dict[int, set[str]] = {}
        for row in rows:
            paths.setdefault(int(row["memory"]), set()).add(row["path"])
        return paths

    def missing_claim_paths(self) -> dict[int, list[str]]:
        """Return the paths that an active claim names and that the worktree lacks.

        A claim can shorten a path, as in "memory/domain/records.py". A path counts as
        present when a file that Git can commit ends with it.
        """
        files = git_paths(
            self.root, "ls-files", "--cached", "--others", "--exclude-standard"
        )
        endings = {
            file[start:]
            for file in files
            for start in (0, *(i + 1 for i, char in enumerate(file) if char == "/"))
        }
        missing: dict[int, list[str]] = {}
        for memory, text in self.db.execute(
            "SELECT id,text FROM memories WHERE status='active' ORDER BY id"
        ):
            # An ignored file is not listed, so the worktree answers for it.
            absent = [
                path
                for path in claim_paths(text)
                if path not in endings and not (self.root / path).exists()
            ]
            if absent:
                missing[memory] = absent
        return missing
