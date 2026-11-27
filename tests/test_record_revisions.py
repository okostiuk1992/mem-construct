import array
import sqlite_vec
import sqlite3
import subprocess
from unittest.mock import patch

from test_store import ProjectFixture
from mem_construct.memory.application.checks import run_check
from mem_construct.memory.domain.records import RecordChangedError
from mem_construct.embedding.infrastructure.embedder import EMBEDDING_DIM
from mem_construct.memory.infrastructure.database import (
    SCHEMA,
    VECTOR_SCHEMA,
    MEMORIES_SCHEMA,
    migrate_record_revisions,
)

LEGACY_MEMORIES = """CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 text TEXT NOT NULL, evidence TEXT NOT NULL, revision TEXT NOT NULL, scopes TEXT NOT NULL,
 kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'candidate', pinned INTEGER NOT NULL DEFAULT 0,
 previous TEXT, replaced_by INTEGER REFERENCES memories(id), proof TEXT, UNIQUE(task,text));"""


class RecordRevisionTests(ProjectFixture):
    def active(self):
        memory = self.s.submit(
            "old",
            "Preserve the refund rule.",
            "User confirmation.",
            ["r"],
            check=["make", "test"],
        )["id"]
        self.s.edit(memory, "verify", "A human verified this rule.")
        return self.s.inspect(memory)

    def revision(self, original):
        return self.s.create_record_revision(
            original["id"],
            {
                "text": original["text"],
                "evidence": "Expanded supporting evidence.",
                "example": None,
                "check": ["make", "test"],
            },
            expected_version=original["record_version"],
        )

    def test_same_claim_revision_is_separate_idempotent_and_non_destructive(self):
        original = self.active()
        candidate = self.revision(original)
        self.assertNotEqual(candidate["id"], original["id"])
        self.assertEqual(candidate["status"], "candidate")
        self.assertEqual(candidate["task"], original["task"])
        self.assertEqual(candidate["revision_of"], original["id"])
        self.assertEqual(
            candidate["revision_source_version"], original["record_version"]
        )
        self.assertEqual(self.s.inspect(original["id"]), original)
        self.assertEqual(self.revision(original), candidate)
        repeated = self.s.submit("old", original["text"], "Retry evidence.")
        self.assertEqual(repeated["id"], original["id"])

    def test_verifying_revision_atomically_supersedes_original(self):
        original = self.active()
        candidate = self.revision(original)
        result = self.s.edit(
            candidate["id"],
            "verify",
            "I verified the revision.",
            expect="candidate",
            expected_version=candidate["record_version"],
        )
        self.assertEqual(result["status"], "active")
        superseded = self.s.inspect(original["id"])
        self.assertEqual(superseded["status"], "superseded")
        self.assertEqual(superseded["replaced_by"], candidate["id"])
        self.assertEqual(superseded["proof"], original["proof"])
        self.assertEqual(
            self.s.record_review_history(candidate["id"])[-1]["event"], "accepted"
        )

    def test_source_changes_and_rejection_never_supersede_original(self):
        original = self.active()
        candidate = self.revision(original)
        self.s.edit(original["id"], "verify", "New verification evidence.")
        with self.assertRaises(RecordChangedError):
            self.s.edit(
                candidate["id"],
                "verify",
                "Verified old draft.",
                expected_version=candidate["record_version"],
            )
        self.assertEqual(self.s.inspect(candidate["id"])["status"], "candidate")
        self.assertEqual(self.s.inspect(original["id"])["status"], "active")
        self.s.edit(candidate["id"], "forget", "Draft rejected.")
        self.assertEqual(self.s.inspect(original["id"])["status"], "active")

    def test_verification_failure_rolls_back_both_records(self):
        original = self.active()
        candidate = self.revision(original)
        self.s.db.execute("""CREATE TEMP TRIGGER fail_revision AFTER UPDATE OF status ON memories
            WHEN new.revision_of IS NOT NULL AND new.status='active'
            BEGIN SELECT RAISE(ABORT, 'Simulated verification failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.edit(candidate["id"], "verify", "Verified draft.")
        self.assertEqual(self.s.inspect(original["id"]), original)
        self.assertEqual(self.s.inspect(candidate["id"]), candidate)

    def test_active_check_preserves_proof_and_saves_recheck_command(self):
        original = self.active()
        with (
            patch.object(self.s, "head", return_value="unborn"),
            patch(
                "mem_construct.memory.application.checks.subprocess.run",
                return_value=subprocess.CompletedProcess(["make", "test"], 0),
            ),
        ):
            code, result = run_check(
                self.s,
                original["id"],
                ["make", "test"],
                None,
                "active",
                expected_version=original["record_version"],
            )
        self.assertEqual(code, 0)
        self.assertEqual(result, original)
        saved = self.s.stored_checks([original["id"]])[0]
        self.assertEqual(saved["command"], ["make", "test"])
        self.assertEqual(saved["revision"], self.s.head())

    def test_active_check_does_not_save_success_after_content_changes(self):
        original = self.active()

        def changed(*args, **kwargs):
            self.s.edit(original["id"], "scope", scopes=["s"])
            return subprocess.CompletedProcess(["make", "test"], 0)

        with (
            patch.object(self.s, "head", return_value="unborn"),
            patch(
                "mem_construct.memory.application.checks.subprocess.run",
                side_effect=changed,
            ),
        ):
            with self.assertRaises(RecordChangedError):
                run_check(
                    self.s,
                    original["id"],
                    ["make", "test"],
                    None,
                    "active",
                    expected_version=original["record_version"],
                )
        self.assertEqual(self.s.stored_checks(), [])
        self.assertEqual(self.s.inspect(original["id"])["proof"], original["proof"])

    def legacy_database(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA.replace(MEMORIES_SCHEMA, LEGACY_MEMORIES))
        with db:
            db.execute("INSERT INTO tasks VALUES('task','{}','test')")
            db.execute(
                "INSERT INTO memories(id,task,text,evidence,revision,scopes,kind,status,proof) VALUES(1,'task','claim','evidence','head','[]','fact','active','proof')"
            )
            db.execute("INSERT INTO search(rowid,text) VALUES(1,'claim')")
            db.execute("INSERT INTO examples(memory,verified) VALUES(1,'example')")
            db.execute(
                "CREATE TABLE preserved_vectors(memory INTEGER PRIMARY KEY REFERENCES memories(id), value BLOB)"
            )
            db.execute("INSERT INTO preserved_vectors VALUES(1,x'0102')")
            db.execute("CREATE TABLE migration_audit(value TEXT)")
            db.execute(
                "CREATE TRIGGER custom_memory_trigger AFTER UPDATE OF evidence ON memories BEGIN INSERT INTO migration_audit VALUES(new.evidence); END"
            )
            db.execute("CREATE INDEX custom_memory_index ON memories(kind)")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def test_migration_preserves_ids_foreign_keys_triggers_indexes_and_search(self):
        db = self.legacy_database()
        for _ in range(2):
            migrate_record_revisions(db)
        self.assertEqual(
            db.execute("SELECT id,text,proof FROM memories").fetchone(),
            (1, "claim", "proof"),
        )
        self.assertEqual(
            db.execute("SELECT * FROM preserved_vectors").fetchone(), (1, b"\x01\x02")
        )
        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with db:
            db.execute("UPDATE examples SET verified='updated example' WHERE memory=1")
            db.execute("UPDATE memories SET evidence='updated evidence' WHERE id=1")
        self.assertEqual(
            db.execute("SELECT text FROM search WHERE rowid=1").fetchone()[0],
            "claim\nupdated example",
        )
        self.assertEqual(
            db.execute("SELECT value FROM migration_audit").fetchone()[0],
            "updated evidence",
        )
        self.assertIsNotNone(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='custom_memory_index'"
            ).fetchone()
        )
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO memories(task,text,evidence,revision,scopes,kind) VALUES('task','claim','other','head','[]','fact')"
            )
        db.rollback()
        with db:
            db.execute(
                "INSERT INTO memories(task,text,evidence,revision,scopes,kind,revision_of,revision_source_version,is_revision) VALUES('task','claim','other','head','[]','fact',1,'version',1)"
            )
        self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 2)

    def test_failed_migration_preserves_old_schema_and_data(self):
        db = self.legacy_database()
        db.execute("PRAGMA foreign_keys=OFF")
        with db:
            db.execute(
                "INSERT INTO examples(memory,proposed) VALUES(999,'invalid reference')"
            )
        db.execute("PRAGMA foreign_keys=ON")
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "invalid foreign keys"):
                migrate_record_revisions(db)
        self.assertNotIn(
            "revision_of", {row[1] for row in db.execute("PRAGMA table_info(memories)")}
        )
        self.assertEqual(
            db.execute("SELECT text FROM memories WHERE id=1").fetchone()[0], "claim"
        )
        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertIsNone(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='memories_revision_migration'"
            ).fetchone()
        )

    def test_migration_rejects_a_nonunique_ordinary_claim_index(self):
        db = self.legacy_database()
        migrate_record_revisions(db)
        with db:
            db.execute("DROP INDEX ordinary_memory_claim")
            db.execute(
                "CREATE INDEX ordinary_memory_claim ON memories(task,text) WHERE revision_of IS NULL"
            )
        with self.assertRaisesRegex(ValueError, "incompatible ordinary memory index"):
            migrate_record_revisions(db)
        self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 1)

    def test_migration_keeps_existing_vector_rows_without_loading_extension(self):
        original = self.legacy_database()
        original.enable_load_extension(True)
        sqlite_vec.load(original)
        embedding = array.array("f", [0.0] * EMBEDDING_DIM).tobytes()
        with original:
            for statement in VECTOR_SCHEMA:
                original.execute(statement)
            original.execute(
                "INSERT INTO vectors(memory,embedding) VALUES(1,?)", (embedding,)
            )
            original.execute("INSERT INTO vector_sources VALUES(1,'existing digest')")
        path = self.base / "legacy-vectors.sqlite3"
        copied = sqlite3.connect(path)
        original.backup(copied)
        copied.close()
        reopened = sqlite3.connect(path)
        self.addCleanup(reopened.close)
        migrate_record_revisions(reopened)
        reopened.enable_load_extension(True)
        sqlite_vec.load(reopened)
        self.assertEqual(
            reopened.execute("SELECT memory,embedding FROM vectors").fetchone(),
            (1, embedding),
        )
        self.assertEqual(
            reopened.execute("SELECT * FROM vector_sources").fetchone(),
            (1, "existing digest"),
        )
