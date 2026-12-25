"""Source lines of a claim: the stored lines, and the commits that remove them."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_repository_install import mcp_calls
from test_store import ProjectFixture

from mem_construct.agents.application.judge_record import source_review
from mem_construct.agents.interface.hooks import context
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.records import RecordChangedError
from mem_construct.memory.interface.review import reminder, show

MANIFEST = "extension/manifest.json"
IDLE = '"run_at": "document_idle",'


class SourceLineTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        self.write(f'{{\n  {IDLE}\n  "js": []\n}}\n')
        self.commit("Start")

    def git(self, *args: str, root: Path | None = None) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.check_output(
            ["git", "-C", str(root or self.root), *identity, *args],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()

    def write(self, text: str, root: Path | None = None, path: str = MANIFEST) -> None:
        file = (root or self.root) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def commit(self, message: str, root: Path | None = None) -> str:
        self.git("add", "-A", root=root)
        self.git("commit", "-q", "-m", message, root=root)
        return self.git("rev-parse", "HEAD", root=root)

    def submit(self, text: str = "The script waits for the load.", **kw: object) -> int:
        lines = kw.pop("source_lines", [{"path": MANIFEST, "line": IDLE}])
        return self.s.submit("old", text, "Seen.", ["r"], source_lines=lines, **kw)[
            "id"
        ]

    def removal(self, memory: int) -> str | None:
        (line,) = self.s.source_lines(memory)
        self.assertEqual(line["state"], "removed")
        return line["commit"]

    def state(self, memory: int, store: Store | None = None) -> str:
        (line,) = (store or self.s).source_lines(memory)
        return line["state"]

    def test_only_a_commit_that_removes_the_line_flags_the_memory(self) -> None:
        candidate = self.submit()
        active = self.submit("Both scripts wait for the load.")
        self.s.edit(active, "verify", "Checked.")

        # Other lines and the indentation can change.
        self.write(f'{{\n      {IDLE}\n  "js": ["a.ts"]\n}}\n')
        self.commit("Add a script")
        self.assertEqual(self.state(candidate), "current")

        # An uncommitted edit is not a decision yet.
        self.write("{}\n")
        self.assertEqual(self.state(candidate), "current")

        removed = self.commit("Run earlier")
        records = {record["id"]: record for record in self.s.records()}
        for memory in (candidate, active):
            self.assertEqual(
                records[memory]["source_lines"],
                [
                    {
                        "path": MANIFEST,
                        "line": IDLE,
                        "state": "removed",
                        "commit": removed,
                    }
                ],
            )
            self.assertTrue(records[memory]["source_removed"])
        self.assertEqual(records[active]["status"], "active")
        self.assertNotIn("source reviews wait", reminder(self.s))
        self.assertIn(f"removed in {removed[:12]}", show(self.s.candidates()[0]))
        self.assertTrue(self.s.read_record_review(active)["source_removed"])
        # A removed source line changes the warning, while the claim stays eligible.
        delivered = self.s.recall("new", "scripts wait", "e")["records"]
        self.assertEqual([record["id"] for record in delivered], [active])

        self.s.edit(active, "forget")
        self.assertEqual(self.s.source_lines(active), [])

    def test_large_candidate_queue_uses_a_bounded_number_of_parameters(self) -> None:
        ids = [self.submit(f"Refund rule {index}.") for index in range(17)]
        limit = self.s.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
        try:
            candidates = self.s.candidates()
        finally:
            self.s.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        self.assertEqual([row["id"] for row in candidates], ids)
        self.assertTrue(all(row["source_freshness"] == "current" for row in candidates))

    def test_delivery_refreshes_warnings_on_replay_and_preserves_history(self) -> None:
        memory = self.submit(
            "Refunds wait for the load.",
            kind="rule",
            example="An unloaded script waits.",
        )
        self.s.edit(memory, "verify", "Checked.", example="An unloaded script waits.")
        self.s.save_check(memory, ["pytest"])
        version = self.s.inspect(memory)["record_version"]

        def lookup() -> dict:
            return self.s.recall("new", "Refunds wait", "retry")

        before = lookup()
        self.assertNotIn("evidence_warnings", before)
        self.write("{}")
        self.commit("Move the load rule")
        self.s.record_recheck(memory, ["pytest"], version, exit_code=1)
        result = lookup()
        self.assertEqual(result["records"], before["records"])
        self.assertEqual(
            result["evidence_warnings"],
            {str(memory): "Source changed. Check failed with exit code 1."},
        )
        self.assertIn("verify the claim", context(result))
        self.assertIn("evidence_warnings", context(result))
        self.assertNotIn("Apply it and test.", context(result))
        self.assertNotIn(
            "evidence_warnings", self.s.one("SELECT result FROM events")["result"]
        )
        self.write(IDLE)
        self.commit("Restore the line")
        self.assertEqual(
            lookup()["evidence_warnings"],
            {str(memory): "Check failed with exit code 1."},
        )
        self.s.record_recheck(memory, ["pytest"], version, exit_code=4)
        self.assertEqual(
            lookup()["evidence_warnings"],
            {str(memory): "Check out of date (pytest exit code 4)."},
        )
        self.s.record_recheck(memory, ["pytest"], version, exit_code=0)
        self.assertNotIn("evidence_warnings", lookup())

    def test_mixed_delivery_keeps_guidance_for_current_rules(self) -> None:
        stale = self.submit("The refund total rounds down.")
        current = self.submit(
            "The refund amount rounds down.", kind="rule", source_lines=[]
        )
        self.s.edit(stale, "verify", "Seen.")
        self.s.edit(
            current, "verify", "Seen.", example="A 1.1 cent refund pays 1 cent."
        )
        self.write("{}")
        self.commit("Remove the old fact")
        result = self.s.recall("new", "Refund rounds down", "mixed")
        self.assertEqual({row["id"] for row in result["records"]}, {stale, current})
        self.assertIn("For rules without warnings", context(result))
        ((failed, reply),) = mcp_calls(
            self.root,
            dict(os.environ),
            [("recall", {"task": "new", "query": "Refund rounds down"})],
        )
        self.assertFalse(failed, reply)
        self.assertIn("For rules without warnings", json.loads(reply)["guidance"])

    def test_group_does_not_wait_with_an_old_head(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "It applies.")
        self.write("{}")
        head = self.commit("Remove the rule")
        snapshot = self.s.source_snapshot(memory)
        decision = dict(
            memory=memory,
            action="archive",
            reason="Obsolete.",
            verification="Inspect the rule.",
            lines=[],
            revision=None,
        )
        with closing(Store(self.root)) as writer:
            writer.db.execute("BEGIN IMMEDIATE")
            self.s.db.execute("PRAGMA busy_timeout=100")
            timeouts = []

            def change_during_wait(sql: str) -> None:
                if sql == "BEGIN IMMEDIATE":
                    self.write(IDLE)
                    self.commit("Restore the rule")
                    timeouts.append(
                        self.s.db.execute("PRAGMA busy_timeout").fetchone()[0]
                    )

            self.s.db.set_trace_callback(change_during_wait)
            with self.assertRaises(sqlite3.OperationalError):
                self.s.apply_source_decisions(head, [snapshot], [decision])
            self.s.db.set_trace_callback(None)
            self.assertEqual(timeouts, [0])

            def note_timeout(sql: str) -> None:
                if sql == "BEGIN IMMEDIATE":
                    timeouts.append(
                        self.s.db.execute("PRAGMA busy_timeout").fetchone()[0]
                    )

            self.s.db.set_trace_callback(note_timeout)
            with self.assertRaises(sqlite3.OperationalError):
                self.s.create_record_revision(
                    memory,
                    dict(
                        text="Another claim.",
                        evidence="See the rule.",
                        example=None,
                        check=None,
                    ),
                    expected_version=snapshot.version,
                )
            self.s.db.set_trace_callback(None)
            self.assertEqual(timeouts, [0, 0])
            writer.db.rollback()
            self.assertEqual(
                self.s.db.execute("PRAGMA busy_timeout").fetchone()[0], 100
            )
        with self.assertRaises(RecordChangedError):
            self.s.apply_source_decisions(head, [snapshot], [decision])

    def test_a_reused_revision_must_have_the_reviewed_lines(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "It applies.")
        replacement = '"run_at": "document_end"'
        snapshot = self.s.source_snapshot(memory)
        revision = dict(
            text="A new load rule applies.",
            evidence="See the updated contract.",
            example=None,
            check=None,
        )
        candidate = self.s.create_record_revision(
            memory, revision, expected_version=snapshot.version
        )["id"]
        self.s.save_source_lines(candidate, [])
        self.write(replacement)
        head = self.commit("Remove the rule")
        with self.assertRaisesRegex(RecordChangedError, "Verify against code"):
            self.s.create_record_revision(
                memory, revision, expected_version=snapshot.version
            )
        decision = dict(
            memory=memory,
            action="revise",
            reason="The scope changed.",
            verification="Read the contract.",
            lines=[{"path": MANIFEST, "line": replacement}],
            revision=revision,
        )
        with self.assertRaises(RecordChangedError):
            self.s.apply_source_decisions(head, [snapshot], [decision])
        self.assertEqual(self.s.source_lines(candidate), [])

    def test_archiving_a_contradicted_revision_preserves_completed_links(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "It applies.")
        revision = dict(
            text="A different load rule applies.",
            evidence="See the latest contract.",
            example=None,
            check=None,
        )
        candidate = self.s.create_record_revision(
            memory, revision, expected_version=self.s.inspect(memory)["record_version"]
        )["id"]
        self.s.edit(candidate, "verify", "It applies.")
        self.write("{}")
        head = self.commit("Remove the rule")
        decision = dict(
            memory=candidate,
            action="contradict",
            reason="The contract changed.",
            verification="Read the contract.",
            lines=[],
            revision=None,
        )
        self.s.apply_source_decisions(
            head, [self.s.source_snapshot(candidate)], [decision]
        )
        self.s.edit(candidate, "forget")
        self.assertTrue(self.s.deletion_preview(memory)["allowed"])

    def test_older_trigger_and_rollback_of_a_group_decision(self) -> None:
        ids = [self.submit("Refunds wait."), self.submit("Dispatch waits.")]
        for memory in ids:
            self.s.edit(memory, "verify", "Checked.")
        self.write("{}")
        self.commit("Remove the load rule")
        with self.s.db:
            self.s.db.execute("DROP TRIGGER memory_changed")
            self.s.db.execute("""CREATE TRIGGER memory_changed AFTER UPDATE OF status ON memories BEGIN
                INSERT INTO memory_activity(memory,action) VALUES(new.id,'activated'); END""")
        with closing(Store(self.root)) as store:
            snapshots = [store.source_snapshot(memory) for memory in ids]
            decisions = [
                dict(
                    memory=memory,
                    action="contradict",
                    reason="The current contract forbids it.",
                    lines=[],
                    revision=None,
                    verification="Inspect the contract.",
                )
                for memory in ids
            ]
            with store.db:
                store.db.execute(f"""CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON memories WHEN new.id={ids[1]}
                                BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                store.apply_source_decisions(store.head(), snapshots, decisions)
            store.require_source_snapshots(snapshots)
            self.assertTrue(
                all(store.inspect(memory)["status"] == "active" for memory in ids)
            )
            store.db.execute("DROP TRIGGER fail_second")
            store.apply_source_decisions(store.head(), snapshots, decisions)
            self.assertEqual(
                store.one(
                    "SELECT count(*) AS n FROM memory_activity WHERE action='contradicted'"
                )["n"],
                2,
            )

    def test_a_moved_file_and_a_returned_line(self) -> None:
        memory = self.submit()
        self.git("mv", MANIFEST, "manifest.json")
        self.commit("Move")
        self.assertEqual(self.state(memory), "removed")
        change = source_review(self.s, memory)["changes"][0]
        self.assertEqual(
            change["suggestions"], [{"path": "manifest.json", "line": IDLE}]
        )
        self.git("mv", "manifest.json", MANIFEST)
        self.commit("Move back")
        self.assertEqual(self.state(memory), "current")

    def test_suggestions_use_the_matching_hunk_and_current_commit(self) -> None:
        memory = self.submit()
        new = '"run_at": "document_end",'
        self.write(f'{{\n  {new}\n  "js": []\n  "run_at": "document_start",\n}}\n')
        removed = self.commit("Change two settings")
        self.write(IDLE)
        change = source_review(self.s, memory)["changes"][0]
        self.assertEqual(change["commit"], removed)
        self.assertEqual(change["diff"], ["-  " + IDLE, "+  " + new])
        self.assertEqual(change["suggestions"], [{"path": MANIFEST, "line": new}])

        self.write("{}\n")
        self.write(IDLE, path="secrets.json")
        self.commit("Remove the replacement")
        later = source_review(self.s, memory)["changes"][0]
        self.assertEqual(later["diff"], change["diff"])
        self.assertEqual(later["suggestions"], [])

    def test_an_existing_copy_does_not_hide_the_local_replacement(self) -> None:
        memory = self.submit()
        new = '"run_at": "document_end",'
        self.write(new + "\n")
        self.write(IDLE + "\n", path="fixture.json")
        self.commit("Keep the old value in a fixture")
        change = source_review(self.s, memory)["changes"][0]
        self.assertIn({"path": MANIFEST, "line": new}, change["suggestions"])

    def test_private_paths_and_large_hunks_do_not_supply_excerpts(self) -> None:
        self.write(IDLE, path=".env")
        self.commit("Add private settings")
        memory = self.submit(
            source_lines=[
                {"path": ".env", "line": IDLE},
                {"path": MANIFEST, "line": IDLE},
            ]
        )
        self.write("private value", path=".env")
        self.write("large change\n" * 100)
        self.commit("Replace both files")
        private, large = source_review(self.s, memory)["changes"]
        self.assertIn("excludes", private["notice"])
        self.assertIn("too large", large["notice"])
        for change in (private, large):
            self.assertEqual(change["diff"], [])
            self.assertEqual(change["suggestions"], [])

    def test_a_line_of_another_branch_is_not_a_removed_line(self) -> None:
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "-b", "feature", str(linked))
        self.write("run_at = load_event\n", linked, "settings.ini")
        # The store opens in the main worktree. The new line exists only in the linked one.
        lines = [{"path": "settings.ini", "line": "run_at = load_event"}]
        memory = self.submit(source_lines=lines)
        self.assertEqual(self.state(memory), "absent")
        self.commit("Add a setting", linked)
        with closing(Store(linked)) as other:
            self.assertEqual(self.state(memory, other), "current")
        self.assertEqual(self.state(memory), "absent")
        self.assertFalse(self.s.records()[-1]["source_removed"])
        active = self.s.edit(memory, "verify", "Seen on the feature branch.")
        draft = self.s.create_record_revision(
            memory,
            dict(
                text="Another claim.",
                evidence="See settings.",
                example=None,
                check=None,
            ),
            expected_version=active["record_version"],
        )
        self.assertEqual(self.state(draft["id"]), "absent")

        self.git("merge", "-q", "--squash", "feature")
        self.commit("Merge the setting")
        self.assertEqual(self.state(memory), "current")
        self.write("run_at = dom_event\n", path="settings.ini")
        self.commit("Change the setting")
        self.assertEqual(self.state(memory), "removed")
        with closing(Store(linked)) as other:
            self.assertEqual(self.state(memory, other), "current")

    def test_a_longer_or_commented_line_is_another_line(self) -> None:
        for changed in ("timeout = 300\n", "# timeout = 30\n", "x.timeout = 30;\n"):
            with self.subTest(changed=changed):
                self.write("a = 1\n\ttimeout = 30 \r\n", path="app.ini")
                self.commit(f"Set the timeout before {changed!r}")
                lines = [{"path": "app.ini", "line": "timeout = 30"}]
                memory = self.submit(f"Waits. {changed}", source_lines=lines)
                self.assertEqual(self.state(memory), "current")
                self.write(changed, path="app.ini")
                removed = self.commit("Change the timeout")
                (line,) = self.s.source_lines(memory)
                self.assertEqual((line["state"], line["commit"]), ("removed", removed))

    def test_a_line_with_pattern_characters_is_literal(self) -> None:
        text = r"re.match('^[a-z]+(.*)$', x) | {2} \d? --all"
        self.write(text + "\n", path="-odd [name]*.py")
        self.commit("Add")
        memory = self.submit(source_lines=[{"path": "-odd [name]*.py", "line": text}])
        self.assertEqual(self.state(memory), "current")
        self.write("pass\n", path="-odd [name]*.py")
        removed = self.commit("Remove")
        self.assertEqual(self.s.source_lines(memory)[0]["commit"], removed)

    def test_a_merge_that_drops_the_line_is_the_removing_commit(self) -> None:
        memory = self.submit()
        main = self.git("branch", "--show-current")
        self.git("branch", "stale")
        self.git("checkout", "-q", "-b", "side")
        self.write("other = value\n", path="other.ini")
        self.commit("Side work")
        self.git("checkout", "-q", main)
        # A new indentation touches the line and keeps it.
        self.write(f'{{\n        {IDLE}\n  "js": []\n}}\n')
        self.commit("Indent")
        self.git("merge", "-q", "--no-commit", "--no-ff", "side")
        self.write("{}\n")
        merge = self.commit("Merge and drop the line")
        self.assertEqual(self.removal(memory), merge)

        # A later merge of a branch that still has the line removes nothing.
        self.git("checkout", "-q", "stale")
        self.write("late = value\n", path="late.ini")
        self.commit("Late work")
        self.git("checkout", "-q", main)
        self.git("merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "stale")
        self.commit("Merge the stale branch")
        self.assertEqual(self.removal(memory), merge)

    def test_a_merge_that_refuses_a_side_line_flags_it_with_any_git_setting(
        self,
    ) -> None:
        main = self.git("branch", "--show-current")
        self.git("checkout", "-q", "-b", "side")
        self.write("mode = strict\n", path="app.ini")
        self.commit("Add a mode")
        lines = [{"path": "app.ini", "line": "mode = strict"}]
        memory = self.submit(source_lines=lines)
        with self.s.db:
            # Git pruned the commit that the memory was saved on.
            self.s.db.execute("UPDATE record_source_lines SET revision=?", ("0" * 40,))
        self.git("checkout", "-q", main)
        self.write("more = value\n", path="more.ini")
        self.commit("Main work")
        self.git("config", "log.diffMerges", "first-parent")
        self.git("merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
        merge = self.commit("Merge without the mode")
        self.assertEqual(self.removal(memory), merge)

    def test_a_file_that_becomes_a_submodule_lost_its_lines(self) -> None:
        memory = self.submit()
        self.git("rm", "-q", "--cached", MANIFEST)
        entry = f"160000,{'1' * 40},{MANIFEST}"
        self.git("update-index", "--add", "--cacheinfo", entry)
        self.git("commit", "-q", "-m", "Use a submodule")
        self.assertEqual(self.removal(memory), self.git("rev-parse", "HEAD"))
        self.assertEqual(len(self.s.records()), 1)

    def test_a_missing_revision_searches_the_whole_history(self) -> None:
        memory = self.submit()
        self.write("{}\n")
        removed = self.commit("Run earlier")
        for revision in ("0" * 40, "unborn"):
            with self.subTest(revision=revision), self.s.db:
                self.s.db.execute(
                    "UPDATE record_source_lines SET revision=?", (revision,)
                )
                (line,) = self.s.source_lines(memory)
                self.assertEqual((line["state"], line["commit"]), ("removed", removed))

    def test_a_git_failure_is_unknown_and_is_not_kept(self) -> None:
        memory = self.submit()
        self.write("{}\n")
        self.commit("Run earlier")
        target = "mem_construct.workspace.infrastructure.source_lines.git"
        failure = subprocess.CalledProcessError(128, "git")
        with patch(target, side_effect=failure):
            self.assertEqual(self.state(memory), "unknown")
        self.assertEqual(self.state(memory), "removed")

    def test_many_lines_need_no_more_git_processes(self) -> None:
        for number in range(6):
            self.submit(f"Claim {number} waits.")
        target = "mem_construct.workspace.infrastructure.source_lines.subprocess.run"
        with patch(target, side_effect=subprocess.run) as run:
            self.assertEqual(len(self.s.all_source_lines()), 6)
        # One process reads HEAD, and one reads all files.
        self.assertEqual(run.call_count, 2)

    def test_files_that_git_does_not_track_are_refused(self) -> None:
        self.write(".env\n", path=".gitignore")
        self.write("TOKEN = private value\n", path=".env")
        (self.root / "alias.json").symlink_to(self.root / MANIFEST)
        (self.root / "folder").symlink_to(self.root / "extension")
        for path, line in (
            (".env", "TOKEN = private value"),
            (".git/config", "repositoryformatversion = 0"),
            ("alias.json", IDLE),
            ("folder/manifest.json", IDLE),
            ("extension/MANIFEST.json", IDLE),
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.submit(source_lines=[{"path": path, "line": line}])

    def test_shared_source_review_uses_the_store_and_commit(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "Checked.")
        self.write("{}")
        self.commit("Move the load rule")
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "-b", "shared", str(linked))
        original = self.s.inspect_details(memory)["source_review"]["fingerprint"]
        decision = dict(
            memory=memory,
            action="keep",
            reason="Original",
            verification="Check.",
            lines=[],
            revision=None,
        )
        snapshot = self.s.source_snapshot(memory)
        self.s.propose_sources(self.s.head(), snapshot, decision)
        with closing(Store(linked)) as other:
            self.assertEqual(
                other.inspect_details(memory)["source_review"]["fingerprint"], original
            )
            self.write("different = true", linked, "settings.txt")
            self.commit("Change settings", linked)
            self.assertNotEqual(
                other.inspect_details(memory)["source_review"]["fingerprint"], original
            )

            other.propose_sources(
                other.head(), snapshot, {**decision, "reason": "Other"}
            )
            self.assertEqual(
                other.source_proposal(other.head(), snapshot)["reason"], "Other"
            )
            self.assertEqual(self.s.source_proposal(self.s.head(), snapshot), decision)

    def test_changed_check_cannot_attach_to_previous_inspection(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "Checked.")
        self.write("{}")
        self.commit("Move the load rule")
        read = self.s.source_lines

        def update_check(mid: int) -> list:
            lines = read(mid)
            self.s.save_check(mid, ["pytest"])
            return lines

        with patch.object(self.s, "source_lines", update_check):
            with self.assertRaises(RecordChangedError):
                self.s.inspect_details(memory)

    def test_changing_one_line_keeps_the_flag_of_another(self) -> None:
        memory = self.submit()
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", "-b", "old", str(linked))
        self.write("mode = strict\n", path="app.ini")
        self.write("{}\n")
        self.commit("Run earlier")
        kept = {"path": MANIFEST, "line": IDLE}
        added = {"path": "app.ini", "line": "mode = strict"}
        states = [
            line["state"] for line in self.s.save_source_lines(memory, [kept, added])
        ]
        self.assertEqual(states, ["removed", "current"])
        self.git("worktree", "remove", "--force", str(linked))
        # A stored line needs no file, so the user can still change the other lines.
        (line,) = self.s.save_source_lines(memory, [kept])
        self.assertEqual(line["state"], "removed")

    def test_invalid_lines_save_nothing(self) -> None:
        outside = self.base / "secret.txt"
        outside.write_text("token = private value\n")
        (self.root / "link.txt").symlink_to(outside)
        self.write("mode = strict\n", path="docs/note: a.md")
        valid = {"path": MANIFEST, "line": IDLE}
        for lines in (
            [{"path": MANIFEST, "line": '"run_at": "document_start"'}],
            [{"path": "missing.json", "line": IDLE}],
            [{"path": "../secret.txt", "line": "token = private value"}],
            [{"path": str(outside), "line": "token = private value"}],
            [{"path": "link.txt", "line": "token = private value"}],
            # The editor separates the path and the line with a colon and a space.
            [{"path": "docs/note: a.md", "line": "mode = strict"}],
            [{"path": MANIFEST, "line": "}"}],
            [{"path": MANIFEST, "line": f'{IDLE}\n  "js": []'}],
            [{"path": MANIFEST, "line": 1}],
            [{"path": MANIFEST}],
            [valid] * 6,
            "extension/manifest.json",
        ):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                self.submit(source_lines=lines)
        self.assertEqual(self.s.records(), [])

    def test_a_retry_adds_lines_and_keeps_the_stored_ones(self) -> None:
        memory = self.submit(source_lines=None)
        self.assertEqual(self.s.source_lines(memory), [])
        self.assertEqual(self.submit(), memory)
        other = [{"path": MANIFEST, "line": '"js": []'}]
        self.assertEqual(self.submit(source_lines=other), memory)
        self.assertEqual([x["line"] for x in self.s.source_lines(memory)], [IDLE])

    def test_replacing_the_lines_keeps_the_verification(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "Checked.")
        before = self.s.inspect(memory)
        self.write('{\n  "run_at": "document_end"\n}\n')
        self.commit("Run earlier")
        old = [{"path": MANIFEST, "line": IDLE}]
        new = [{"path": MANIFEST, "line": '"run_at": "document_end"'}]
        with self.assertRaises(RecordChangedError):
            self.s.save_source_lines(memory, new, previous=[])
        (saved,) = self.s.save_source_lines(memory, new, previous=old)
        self.assertEqual(saved["state"], "current")
        self.assertEqual(self.s.inspect(memory), before)

    def test_a_revision_copies_the_lines_and_deletion_removes_them(self) -> None:
        memory = self.submit()
        self.s.edit(memory, "verify", "Checked.")
        record = self.s.inspect(memory)
        revision = self.s.create_record_revision(
            memory,
            {"text": "Corrected.", "evidence": "Seen.", "example": None, "check": None},
            expected_version=record["record_version"],
        )["id"]
        self.assertEqual(self.s.source_lines(revision), self.s.source_lines(memory))
        # An earlier version deletes the memory without the new table.
        with closing(sqlite3.connect(self.s.folder / "store.sqlite3")) as older:
            older.execute("PRAGMA foreign_keys=ON")
            with older:
                older.execute("DELETE FROM search WHERE rowid=?", (revision,))
                older.execute(
                    "DELETE FROM record_scope_catalogs WHERE memory=?", (revision,)
                )
                older.execute("DELETE FROM memories WHERE id=?", (revision,))
        self.assertEqual(self.s.source_lines(revision), [])

    def test_an_older_store_gets_the_table(self) -> None:
        memory = self.submit()
        self.s.db.executescript("DROP TABLE record_source_lines;")
        with closing(Store(self.root)) as upgraded:
            self.assertEqual(upgraded.source_lines(memory), [])
            upgraded.save_source_lines(memory, [{"path": MANIFEST, "line": IDLE}])
            self.assertEqual(self.state(memory, upgraded), "current")

    def test_agents_and_the_cli_submit_and_read_source_lines(self) -> None:
        lines = [{"path": MANIFEST, "line": IDLE}]
        claim = {"task": "old", "text": "The script waits.", "evidence": "Seen."}
        ((failed, reply), (refused, reason)) = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("submit", {**claim, "source_lines": lines}),
                (
                    "submit",
                    {
                        **claim,
                        "text": "Another claim.",
                        "source_lines": [{"path": MANIFEST, "line": "not in the file"}],
                    },
                ),
            ],
        )
        self.assertFalse(failed, reply)
        self.assertTrue(refused)
        self.assertIn("does not contain this line", reason)
        memory = json.loads(reply)["id"]
        self.s.edit(memory, "verify", "Checked.")

        self.write('{\n  "run_at": "document_end"\n}\n')
        removed = self.commit("Run earlier")
        ((_, stale), (_, details), (_, recalled)) = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("review_stale", {}),
                ("inspect", {"memory": memory}),
                ("recall", {"task": "new", "query": "script waits"}),
            ],
        )
        self.assertEqual(
            json.loads(recalled)["evidence_warnings"], {str(memory): "Source changed."}
        )
        self.assertIn("verify the claim", json.loads(recalled)["guidance"])
        self.assertIn("propose_sources", json.loads(recalled)["guidance"])
        review = json.loads(details)["source_review"]
        self.assertFalse(review["pending"])
        proposal = {
            "memory": memory,
            "fingerprint": review["fingerprint"],
            "reason": "The manifest sets the run time.",
            "verification": "Check the manifest.",
            "lines": [{"path": MANIFEST, "line": '  "run_at": "document_end"'}],
        }
        revision = {
            "text": "The script runs at document end.",
            "evidence": "The manifest sets document_end.",
            "example": None,
            "check": None,
        }
        missing, outdated, first, retry, inspected = mcp_calls(
            self.root,
            dict(os.environ),
            [
                ("propose_sources", {**proposal, "lines": lines}),
                ("propose_sources", {**proposal, "fingerprint": "obsolete"}),
                (
                    "propose_sources",
                    {
                        **proposal,
                        "meaning_change": "The script now runs earlier.",
                        "revision": revision,
                    },
                ),
                ("propose_sources", proposal),
                ("inspect", {"memory": memory}),
            ],
        )
        self.assertTrue(missing[0])
        self.assertTrue(outdated[0])
        self.assertFalse(first[0], first)
        saved = self.s.source_proposal(self.s.head(), self.s.source_snapshot(memory))
        self.assertEqual(saved["revision"], revision)
        self.assertNotEqual(self.s.inspect(memory)["text"], revision["text"])
        self.assertEqual(json.loads(first[1])["status"], "proposed")
        self.assertEqual(json.loads(retry[1])["status"], "pending")
        self.assertTrue(json.loads(inspected[1])["source_review"]["pending"])
        (flagged,) = json.loads(stale)
        self.assertEqual(flagged["id"], memory)
        self.assertEqual(flagged["source_lines"][0]["commit"], removed)
        self.assertEqual(json.loads(details)["source_lines"][0]["state"], "removed")

        def cli(*args: str) -> list[dict]:
            run = subprocess.run(
                [sys.executable, "-m", "mem_construct.cli", "--project"]
                + [str(self.root), "source-lines", str(memory), *args],
                capture_output=True,
                text=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)

        self.assertEqual(cli()[0]["state"], "removed")
        (updated,) = cli("--line", MANIFEST, '"run_at": "document_end"')
        self.assertEqual(updated["state"], "current")

    def test_review_stale_lists_a_claim_that_names_a_missing_file(self) -> None:
        self.write("x = 1\n", path="src/app/kept.py")
        self.write("x = 1\n", path="src/app/moved.py")
        self.commit("Add files")
        claim = (
            "`app/kept.py` and `src/app/moved.py` hold the rule. "
            "See https://example.com/a/guide.html."
        )
        memory = self.submit(claim, source_lines=[])
        self.s.edit(memory, "verify", "Checked.")
        self.assertEqual(self.s.missing_claim_paths(), {})

        self.git("mv", "src/app/moved.py", "src/app/renamed.py")
        self.commit("Rename")
        ((failed, stale),) = mcp_calls(
            self.root, dict(os.environ), [("review_stale", {})]
        )
        self.assertFalse(failed, stale)
        (row,) = json.loads(stale)
        self.assertEqual(row["id"], memory)
        self.assertEqual(row["missing_paths"], ["src/app/moved.py"])

    def test_submit_refuses_a_replacement_that_only_the_text_names(self) -> None:
        old = self.submit()
        self.s.edit(old, "verify", "Checked.")
        text = f"The script runs early. This replaces memory {old}."
        with self.assertRaisesRegex(ValueError, f"replaces memory {old}"):
            self.submit(text)
        self.assertEqual(self.s.inspect(old)["status"], "active")
        part = self.submit(f"This replaces the first part of memory {old}.")
        named = self.submit(
            text, replaces=[{"memory": old, "reason": "The manifest changed."}]
        )
        self.assertNotEqual(part, named)

    def test_submit_asks_for_a_check_when_the_evidence_names_a_test(self) -> None:
        self.write("def test_x() -> None: ...\n", path="tests/test_load.py")
        self.commit("Add a test")
        seen = "tests/test_load.py covers it. See also extension/manifest.json."
        first = self.s.submit("old", "The script waits.", seen, ["r"])
        self.assertIn("tests/test_load.py", first["check_hint"])
        self.assertNotIn("manifest", first["check_hint"])

        check = [sys.executable, "-m", "pytest", "tests/test_load.py"]
        again = self.s.submit("old", "The script waits.", seen, ["r"], check=check)
        self.assertEqual(again["id"], first["id"])
        self.assertNotIn("check_hint", again)
        self.assertNotIn(
            "check_hint", self.s.submit("old", "The script waits.", seen, ["r"])
        )
        absent = self.s.submit("old", "It loads.", "tests/test_gone.py passes.", ["r"])
        self.assertNotIn("check_hint", absent)
