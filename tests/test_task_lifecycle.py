import sqlite3

from test_store import ProjectFixture


class TaskLifecycleTests(ProjectFixture):
    def delete(self, task):
        return self.s.delete_task(
            task,
            expected_effects_version=self.s.task_deletion_preview(task)[
                "effects_version"
            ],
        )

    def test_task_list_batches_task_details(self):
        for i in range(20):
            self.s.start(f"sample-{i}", "Refunds")
        statements = []
        self.s.db.set_trace_callback(statements.append)
        items = self.s.task_list()
        self.s.db.set_trace_callback(None)
        self.assertLess(len(statements), 20)
        self.assertEqual(
            self.s.task_item("old"), next(item for item in items if item["id"] == "old")
        )

    def test_records_name_the_latest_chat_of_their_task(self) -> None:
        self.s.start("chat", "Refunds")
        memory = self.s.submit("chat", "Refunds round down.", "Seen.")["id"]

        def chats() -> list[dict | None]:
            record = next(r for r in self.s.records() if r["id"] == memory)
            (candidate,) = [r for r in self.s.candidates() if r["id"] == memory]
            return [record["chat"], candidate["chat"]]

        self.assertEqual(chats(), [None, None])
        self.s.record_host_turn("chat", "s-0", "t-0", "/elsewhere/log")
        self.assertEqual(chats(), [None, None])
        # Rows from before the agent column have only the transcript path.
        self.s.record_host_turn("chat", "s-1", "t-1", "/home/me/.codex/log")
        self.assertEqual(chats(), [{"agent": "codex", "session": "s-1"}] * 2)
        self.s.record_host_turn("chat", "s-2", "t-2", None, agent="claude")
        self.assertEqual(chats(), [{"agent": "claude", "session": "s-2"}] * 2)

    def test_dismiss_restore_preserves_policy(self) -> None:
        self.s.record_stop("new", False)
        self.assertTrue(self.s.task_deletion_preview("new")["allowed"])
        self.s.dismiss_task("new", False)
        self.assertFalse(self.s.task_deletion_preview("new")["allowed"])
        self.s.dismiss_task("new", True)
        self.assertEqual(self.s.trace_tables()["policy"], [])

    def test_deletion_preserves_records_of_every_status(self):
        self.s.dismiss_task("old", True)
        expected = []
        for status in ("candidate", "active", "forgotten", "superseded"):
            memory = self.s.submit("old", f"{status} refund rule.", "Observed.")["id"]
            with self.s.db:
                self.s.db.execute(
                    "UPDATE memories SET status=? WHERE id=?", (status, memory)
                )
            expected.append({**self.s.inspect(memory), "task": None})
        unrelated = self.s.submit("new", "A separate claim.", "Observed.")["id"]
        preview = self.s.task_deletion_preview("old")
        self.assertTrue(preview["allowed"])
        self.assertEqual(
            preview["preserved_records"], [record["id"] for record in expected]
        )
        self.assertTrue(self.delete("old")["deleted"])
        self.assertEqual(
            [self.s.inspect(record["id"]) for record in expected], expected
        )
        self.assertEqual(self.s.inspect(unrelated)["task"], "new")
        self.assertEqual(self.s.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_preserved_record_keeps_search_and_revision_links(self):
        original = self.record("Round the refund.", "r")
        version = self.s.inspect(original)["record_version"]
        candidate = self.s.create_record_revision(
            original,
            {
                "text": "Round the refund down.",
                "evidence": "Observed.",
                "example": None,
                "check": None,
            },
            expected_version=version,
        )
        self.s.dismiss_task("old", True)
        self.delete("old")
        results = self.s.recall("new", "refund", event="after-delete")["records"]
        self.assertIn(original, [record["id"] for record in results])
        evidence = self.s.review_evidence(candidate["id"])
        self.assertIsNone(evidence["record"]["task"])
        self.assertEqual(evidence["record"]["revision_source_version"], version)
        self.s.edit(candidate["id"], "verify", "Confirmed after task deletion.")
        self.assertEqual(self.s.inspect(original)["replaced_by"], candidate["id"])

    def test_purge_task_data_preserves_other_tasks_and_policy(self):
        self.s.recall("new", "refunds", event="first")
        self.s.record_host_turn("new", "session", "turn", "/external/transcript")
        self.s.recall("old", "shipping", event="first")
        self.s.dismiss_task("new", True)
        other = [
            tuple(row)
            for row in self.s.db.execute("SELECT * FROM events WHERE task='old'")
        ]
        self.s.db.executescript("""
            CREATE TABLE policy(state TEXT, action TEXT, q REAL, PRIMARY KEY(state,action));
            INSERT INTO policy VALUES('old','send',1);
        """)
        self.assertEqual(self.s.trace_tables()["policy"][0]["action"], "send")
        policy = [tuple(row) for row in self.s.db.execute("SELECT * FROM policy")]
        preview = self.s.task_deletion_preview("new")
        self.assertEqual(preview["title"], "refunds")
        self.assertEqual(preview["owned_counts"]["host_turns"], 1)
        self.assertTrue(self.delete("new")["deleted"])
        for table in preview["owned_counts"]:
            self.assertEqual(
                self.s.db.execute(
                    f"SELECT count(*) FROM {table} WHERE task='new'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            other,
            [
                tuple(row)
                for row in self.s.db.execute("SELECT * FROM events WHERE task='old'")
            ],
        )
        self.assertEqual(
            policy, [tuple(row) for row in self.s.db.execute("SELECT * FROM policy")]
        )
        self.assertEqual(self.s.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.delete("new")

    def test_preview_binds_task_state_child_content_and_new_memories(self):
        self.s.dismiss_task("new", True)
        changes = (
            lambda: self.s.record_host_turn("new", "session", "turn", "path"),
            lambda: self.s.dismiss_task("new", False),
            lambda: self.s.submit("new", "A claim.", "Observed."),
        )
        for change in changes:
            preview = self.s.task_deletion_preview("new")
            change()
            with self.assertRaisesRegex(ValueError, "changed"):
                self.s.delete_task(
                    "new", expected_effects_version=preview["effects_version"]
                )
        self.assertIsNotNone(
            self.s.db.execute("SELECT 1 FROM tasks WHERE id='new'").fetchone()
        )

    def test_delete_failure_rolls_back_owned_rows(self):
        self.s.record_host_turn("new", "session", "turn", "path")
        memory = self.s.submit("new", "A refund rule.", "Observed.")["id"]
        self.s.dismiss_task("new", True)
        preview = self.s.task_deletion_preview("new")
        self.s.db.execute("""CREATE TEMP TRIGGER reject_task_delete BEFORE DELETE ON tasks
            BEGIN SELECT RAISE(ABORT,'Simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.delete("new")
        self.assertEqual(self.s.task_deletion_preview("new"), preview)
        self.assertEqual(self.s.inspect(memory)["task"], "new")
