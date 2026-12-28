"""Module-name labels and the derived sqlite-vec index of hybrid retrieval."""

import contextlib
import hashlib
import io
import json
import math
import os
import re
import socketserver
import sqlite3
import subprocess
import tempfile
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_construct.classification.domain.catalog import changed_domains, module_scopes
from mem_construct.cli import main as cli_main
from mem_construct.embedding.infrastructure.embedder import (
    EMBEDDER,
    EMBEDDER_ID,
    EMBEDDER_REV,
    EMBEDDING_DIM,
    embed,
    parse_embedding_reply,
)
from mem_construct.agents.interface.hooks import hook
from mem_construct.workspace.infrastructure.settings import vector_min_similarity
from mem_construct.memory.application.store import VECTOR_NEIGHBORS, Store

try:
    import sqlite_vec  # noqa: F401

    HAS_VECTORS = hasattr(sqlite3.Connection, "enable_load_extension")
except ImportError:
    HAS_VECTORS = False

# The fake embedder treats these words as one meaning, so a query can match a record
# that shares no word with it.
SYNONYMS = {"parcel": "shipment", "heavy": "weighs", "limit": "most"}
CATALOG = {
    "version": 1,
    "domains": [
        {"id": "b", "name": "Billing"},
        {"id": "s", "name": "Shipping"},
    ],
}


def fake_vector(text):
    vector = [0.0] * EMBEDDING_DIM
    for word in re.findall(r"[a-z]+", text.lower()):
        if len(word) > 2:
            word = SYNONYMS.get(word, word)
            slot = int(hashlib.sha256(word.encode()).hexdigest(), 16) % EMBEDDING_DIM
            vector[slot] += 1.0
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


class FakeWorker:
    """Answer embedding requests on a Unix socket, as the worker does."""

    def __init__(self, path):
        self.calls = 0
        self.available = True
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                fake.calls += 1
                reply = (
                    {
                        "model": EMBEDDER_ID,
                        "vectors": [fake_vector(t) for t in request["embed"]],
                    }
                    if fake.available
                    else {"error": "Unavailable"}
                )
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        self.server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
        threading.Thread(
            target=self.server.serve_forever, args=(0.01,), daemon=True
        ).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Repositories(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.worker = FakeWorker(self.base / "w.sock")
        self.addCleanup(self.worker.close)
        self.env = {
            "MEMORY_STATE": str(self.base / "state"),
            "MEMORY_SOCKET": str(self.base / "w.sock"),
        }
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        self.root = self.repo("main")

    def repo(self, name):
        root = self.base / name
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".memory").mkdir()
        (root / ".memory/domains.json").write_text(json.dumps(CATALOG))
        return root

    def verified(self, store, text, scope, task="seed"):
        store.start(task, "Record project rules.")
        mid = store.submit(task, text, "Maintainer check.", [scope], "rule")["id"]
        store.edit(mid, "verify", "Confirmed.", example=text)
        return mid

    def vectors(self, store):
        return {m for (m,) in store.db.execute("SELECT memory FROM vectors")}


class ModuleNameTests(Repositories):
    def test_module_names_label_only_when_keywords_find_no_domain(self):
        store = Store(self.root)
        labels = store.start("t1", "Fix the total in shipping.py")
        self.assertEqual(labels["scopes"], ["s"])
        self.assertEqual(labels["scope_source"], "module_name")
        self.assertEqual(labels["classifier_override"], "rules-modules")
        # Keywords in the prose win over the module name.
        labels = store.start("t2", "Fix billing rounding in shipping.py")
        self.assertEqual((labels["scopes"], labels["scope_source"]), (["b"], "rules"))
        # An explicit tag wins over both.
        labels = store.start("t3", "Fix @domain(b) in shipping.py")
        self.assertEqual(labels["scope_source"], "explicit_tag")

    def test_module_scopes_name_the_domain_of_a_module(self):
        self.assertEqual(module_scopes("see Billing.py and x.py", CATALOG_NODES), ["b"])


CATALOG_NODES = {d["id"]: d for d in CATALOG["domains"]}


class WorkerReplyTests(Repositories):
    def test_the_client_rejects_invalid_replies(self):
        good = {"model": EMBEDDER_ID, "vectors": [[0.0] * EMBEDDING_DIM]}
        self.assertEqual(len(parse_embedding_reply(good, 1)), 1)
        for reply in (
            {**good, "model": "other@rev"},
            {**good, "vectors": []},
            {**good, "vectors": [[0.0] * 3]},
            {**good, "vectors": [[float("nan")] * EMBEDDING_DIM]},
            {**good, "vectors": [[True] * EMBEDDING_DIM]},
            ["not", "an", "object"],
        ):
            with self.assertRaises(ValueError):
                parse_embedding_reply(reply, 1)

    def test_an_unavailable_worker_returns_no_vectors(self):
        self.worker.available = False
        self.assertIsNone(embed(["text"]))
        with patch.dict(os.environ, {"MEMORY_SOCKET": str(self.base / "absent")}):
            self.assertIsNone(embed(["text"]))
        with self.assertRaises(ValueError):
            embed([])


@unittest.skipUnless(HAS_VECTORS, "sqlite-vec and SQLite extension loading are needed")
class HybridStoreTests(Repositories):
    def setUp(self):
        super().setUp()
        self.store = Store(self.root)
        self.ship = self.verified(self.store, "Shipment weighs at most 30 kg.", "s")
        self.bill = self.verified(self.store, "Invoices round totals to cents.", "b")

    def test_the_fallback_delivers_the_nearest_record_when_the_domain_finds_nothing(
        self,
    ):
        self.store.start("task", "parcel heavy limit")
        result = self.store.recall("task", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])
        score = result["vector_scores"][str(self.ship)]
        self.assertGreaterEqual(score, vector_min_similarity())
        stored = json.loads(
            self.store.one("SELECT result FROM events WHERE task='task'")["result"]
        )
        self.assertEqual(stored["vector_scores"], {str(self.ship): score})

    def test_a_query_with_a_zero_vector_delivers_no_fallback_record(self):
        # The fake embedder gives a zero vector when no word is longer than two letters.
        self.store.start("task", "go to it")
        calls = self.worker.calls
        result = self.store.recall("task", "go to it", "initial")
        # Recall requested a query vector.
        self.assertEqual(self.worker.calls, calls + 1)
        self.assertEqual((result["records"], "vector_scores" in result), ([], False))

    def test_records_with_zero_vectors_do_not_hide_the_fallback_record(self):
        # The zero vectors fill all neighbor slots if the search admits them.
        store = Store(self.repo("zero"))
        for size in range(VECTOR_NEIGHBORS):
            self.verified(store, f"Up to {size} kg.", "b", task=f"zero{size}")
        ship = self.verified(store, "Shipment weighs at most 30 kg.", "s")
        store.start("task", "parcel heavy limit")
        result = store.recall("task", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [ship])

    def test_the_guard_skips_the_fallback_for_a_related_task(self):
        # A second shipment record makes the shared word common, so the shipped ranking
        # rejects it. The low cutoff lets the unguarded fallback deliver a record.
        self.verified(self.store, "Shipment labels use blue ink.", "s")
        prompt = "Implement shipment_total(shipments). Preserve the supplied integer unchanged."
        with patch.dict(os.environ, {"MEMORY_VECTOR_MIN_SIMILARITY": "0.1"}):
            self.store.start("related", prompt)
            result = self.store.recall("related", prompt, "initial")
        self.assertEqual(result["records"], [])
        # The guard keeps the fallback when no informative word occurs in a record.
        self.store.start("paraphrase", "parcel heavy limit")
        result = self.store.recall("paraphrase", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])

    def test_the_shipped_ranking_and_the_cutoff_keep_their_results(self):
        self.store.start("found", "fix billing invoices")
        result = self.store.recall("found", "fix billing invoices", "initial")
        self.assertEqual(result["action"], "recall3")
        self.assertEqual([r["id"] for r in result["records"]], [self.bill])
        self.assertNotIn("vector_scores", result)
        self.store.start("none", "rename a variable")
        result = self.store.recall("none", "rename a variable", "initial")
        self.assertEqual((result["action"], result["records"]), ("skip", []))
        self.assertNotIn("vector_scores", result)

    def test_the_query_is_embedded_only_when_the_fallback_can_run(self):
        def embed_calls(task, prompt):
            before = self.worker.calls
            self.store.start(task, prompt)
            result = self.store.recall(task, prompt, "initial")
            return self.worker.calls - before, [r["id"] for r in result["records"]]

        # The shipped ranking finds a record, so the vector search cannot run.
        self.assertEqual(embed_calls("found", "fix billing invoices"), (0, [self.bill]))
        # The shipped ranking finds nothing, so the fallback needs the query vector.
        self.assertEqual(
            embed_calls("paraphrase", "parcel heavy limit"), (1, [self.ship])
        )
        # The guard blocks the fallback for a related task, so no vector is needed.
        self.verified(self.store, "Shipment labels use blue ink.", "s")
        prompt = "Implement shipment_total(shipments). Preserve the supplied integer unchanged."
        self.assertEqual(embed_calls("related", prompt), (0, []))

    def test_a_change_between_the_check_and_the_lookup_skips_the_fallback(self):
        # The check outside the transaction finds a candidate, so no vector is made. The
        # lookup then finds none, and it delivers no record instead of an error.
        with patch.object(Store, "_fallback_can_run", return_value=False):
            self.store.start("race", "parcel heavy limit")
            result = self.store.recall("race", "parcel heavy limit", "initial")
        self.assertEqual((result["records"], "vector_scores" in result), ([], False))

    def test_the_first_lookup_keeps_the_records_within_the_margin(self):
        query = "fix billing invoices"
        self.verified(self.store, "Billing invoices list the tax of each line.", "b")
        self.verified(self.store, "Billing exports run at night.", "b")
        deliveries = {}
        for margin in (1.0, 1000.0):
            with patch(
                "mem_construct.memory.application.store.FIRST_LOOKUP_MARGIN", margin
            ):
                self.store.start(f"margin-{margin}", query)
                result = self.store.recall(f"margin-{margin}", query, "initial")
            deliveries[margin] = [r["id"] for r in result["records"]]

        wide = deliveries[1000.0]
        self.assertGreater(len(wide), 1)
        self.assertEqual(deliveries[1.0][:1], wide[:1])
        self.assertLess(len(deliveries[1.0]), len(wide))

    def test_a_follow_up_search_uses_the_margin_rule(self):
        self.verified(self.store, "Billing invoices list the tax of each line.", "b")
        self.store.start("older", "fix billing invoices")
        self.store.recall("older", "fix billing invoices", "initial")
        self.store.recall("older", "billing invoice totals", "agent")
        self.store.start("task", "fix billing invoices")
        self.store.recall("task", "fix billing invoices", "initial")
        deliveries = {}
        for margin in (1.0, 1000.0):
            with patch(
                "mem_construct.memory.application.store.FIRST_LOOKUP_MARGIN", margin
            ):
                result = self.store.recall(
                    "task", "billing invoice totals", f"agent-{margin}"
                )
            self.assertEqual(result["action"], "recall3")
            deliveries[margin] = [r["id"] for r in result["records"]]
        self.assertEqual(len(deliveries[1.0]), 1)
        self.assertGreater(len(deliveries[1000.0]), 1)

    def test_a_stuck_search_retries_and_a_search_without_candidates_skips(self):
        for line in ("tax", "discount", "total", "currency", "rounding"):
            self.verified(self.store, f"Billing invoices list the {line}.", "b")
        self.store.start("task", "fix billing invoices")
        first = self.store.recall("task", "fix billing invoices", "initial")
        seen = {r["id"] for r in first["records"]}
        with patch("mem_construct.memory.application.store.FIRST_LOOKUP_MARGIN", 1.0):
            stuck = self.store.recall(
                "task", "fix billing invoices", "again", stuck=True
            )
        none = self.store.recall("task", "rename a variable", "other")
        self.assertEqual((stuck["action"], none["action"]), ("retry", "skip"))
        # A retry sends two records without the margin, and the unseen records come first.
        self.assertEqual(len(stuck["records"]), 2)
        self.assertNotIn(stuck["records"][0]["id"], seen)
        self.assertEqual(none["records"], [])

    def test_the_frozen_settings_apply_without_a_settings_file(self):
        with patch(
            "mem_construct.embedding.infrastructure.embedder.socket.socket"
        ) as sock:
            labels = self.store.start("unset", "fix billing invoices")
            result = self.store.recall("unset", "fix billing invoices", "initial")
        self.assertEqual(labels["classifier"], "rules")
        self.assertEqual(labels["classifier_override"], "rules-modules")
        sock.assert_not_called()
        self.assertEqual(result["action"], "recall3")

    def test_follow_ups_and_retries_do_not_embed_again(self):
        self.store.start("task", "parcel heavy limit")
        first = self.store.recall("task", "parcel heavy limit", "initial")
        calls = self.worker.calls
        self.assertEqual(
            self.store.recall("task", "parcel heavy limit", "initial"), first
        )
        follow_up = self.store.recall("task", "parcel heavy limit", "second")
        self.assertNotIn("vector_scores", follow_up)
        self.assertEqual(self.worker.calls, calls)

    def test_forget_restore_and_supersede_keep_the_index_in_step(self):
        self.assertEqual(self.vectors(self.store), {self.ship, self.bill})
        self.store.edit(self.ship, "forget")
        self.assertEqual(self.vectors(self.store), {self.bill})
        self.store.edit(self.ship, "restore")
        self.assertEqual(self.vectors(self.store), {self.ship, self.bill})
        newer = self.store.submit(
            "seed", "Shipment weighs at most 25 kg.", "Change.", ["s"], "rule"
        )["id"]
        self.store.edit(
            newer, "verify", "Confirmed.", replaces=self.ship, example="25 kg."
        )
        self.assertEqual(self.vectors(self.store), {self.bill, newer})

    def test_a_new_example_replaces_the_vector(self):
        digest = self.store.one(
            "SELECT digest FROM vector_sources WHERE memory=?", (self.ship,)
        )["digest"]
        self.store.edit(
            self.ship, "verify", "Rechecked.", example="Parcel limit 30 kg."
        )
        changed = self.store.one(
            "SELECT digest FROM vector_sources WHERE memory=?", (self.ship,)
        )["digest"]
        self.assertNotEqual(digest, changed)

    def test_an_older_store_is_indexed_once_when_it_opens(self):
        # An earlier lexical store had no vector tables.
        old = self.repo("old")
        lexical = Store(old)
        self.verified(lexical, "Shipment weighs at most 30 kg.", "s")
        with lexical.db:
            for table in ("vectors", "vector_sources", "vector_model"):
                lexical.db.execute(f"DROP TABLE {table}")
        names = {r[0] for r in lexical.db.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("vectors", names)
        self.assertEqual(len(self.vectors(Store(old))), 1)
        calls = self.worker.calls
        Store(old)
        self.assertEqual(self.worker.calls, calls)

    def test_a_worker_outage_leaves_the_record_for_the_next_open(self):
        self.worker.available = False
        late = self.verified(self.store, "Couriers collect at noon.", "s")
        self.assertNotIn(late, self.vectors(self.store))
        self.worker.available = True
        self.assertIn(late, self.vectors(Store(self.root)))

    def test_another_embedder_triggers_a_new_index(self):
        with self.store.db:
            self.store.db.execute("UPDATE vector_model SET model='other@rev'")
        calls = self.worker.calls
        reopened = Store(self.root)
        self.assertGreater(self.worker.calls, calls)
        self.assertEqual(self.vectors(reopened), {self.ship, self.bill})

    def test_a_linked_worktree_shares_the_index(self):
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(
            [*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True
        )
        tree = self.base / "tree"
        subprocess.run([*git, "worktree", "add", "-q", str(tree)], check=True)
        (tree / ".memory").mkdir(exist_ok=True)
        (tree / ".memory/domains.json").write_text(json.dumps(CATALOG))
        linked = Store(tree)
        self.assertEqual(self.vectors(linked), {self.ship, self.bill})
        linked.start("task", "parcel heavy limit")
        result = linked.recall("task", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])

    def test_projects_stay_isolated(self):
        other = Store(self.repo("other"))
        self.assertEqual(self.vectors(other), set())
        other.start("task", "parcel heavy limit")
        self.assertEqual(
            other.recall("task", "parcel heavy limit", "initial")["records"], []
        )

    def test_the_hook_delivers_a_fallback_record_from_raw_input(self):
        payload = {
            "session_id": "session",
            "turn_id": "turn",
            "prompt": "parcel heavy limit",
            "cwd": str(self.root),
        }
        self.assertIn("Shipment weighs at most 30 kg.", hook(payload))


class DownloadModelTests(unittest.TestCase):
    def test_download_model_fetches_the_embedder(self):
        calls = []
        hub = types.ModuleType("huggingface_hub")
        hub.snapshot_download = lambda repo, **kwargs: calls.append((repo, kwargs))
        argv = ["mem-construct", "download-model"]
        with (
            patch.dict(sys.modules, {"huggingface_hub": hub}),
            patch.object(sys, "argv", argv),
        ):
            cli_main()
        self.assertEqual(
            calls,
            [
                (
                    EMBEDDER,
                    {
                        "revision": EMBEDDER_REV,
                        "allow_patterns": ["*.json", "*.safetensors", "*.txt"],
                    },
                ),
            ],
        )


# The tables that the purge of 385c411^ clears before it deletes the record.
EARLIER_PURGE_TABLES = (
    "examples",
    "checks",
    "proposed_checks",
    "proposed_reviews",
    "record_review_history",
    "record_sources",
    "record_scope_catalogs",
    "record_domain_reviews",
    "vectors",
    "vector_sources",
)
# The record_duplicates table of 385c411. Its owner key has no delete action.
LEGACY_DUPLICATES = """CREATE TABLE record_duplicates(memory INTEGER PRIMARY KEY
REFERENCES memories(id), duplicate INTEGER NOT NULL, similarity REAL NOT NULL)"""


@unittest.skipUnless(HAS_VECTORS, "sqlite-vec and SQLite extension loading are needed")
class DuplicateCandidateTests(Repositories):
    """A new candidate names the active record that it can repeat."""

    DUPLICATE = "A shipment weighs at most 30 kg in total."

    def setUp(self):
        super().setUp()
        self.store = Store(self.root)
        self.ship = self.verified(self.store, "Shipment weighs at most 30 kg.", "s")
        self.store.start("task", "Record shipping rules.")

    def submit_from_cli(self, text):
        argv = ["mem-construct", "--project", str(self.root), "submit", "task", text]
        out = io.StringIO()
        with patch.object(sys, "argv", [*argv, "Seen.", "--scope", "s"]):
            with contextlib.redirect_stdout(out):
                cli_main()
        return json.loads(out.getvalue())

    def test_a_similar_candidate_names_the_active_record(self):
        reply = self.submit_from_cli(self.DUPLICATE)
        match = reply["possible_duplicate"]
        self.assertEqual(
            (match["id"], match["text"]), (self.ship, "Shipment weighs at most 30 kg.")
        )
        self.assertGreaterEqual(match["similarity"], 0.75)
        candidate = Store(self.root).candidates()[0]
        self.assertEqual(candidate["possible_duplicate"], match)
        # A retry stores nothing new and shows the same match.
        self.assertEqual(self.submit_from_cli(self.DUPLICATE), reply)
        self.assertEqual(
            self.store.one("SELECT count(*) AS n FROM record_duplicates")["n"], 1
        )

    def test_an_unrelated_candidate_names_no_record(self):
        reply = self.submit_from_cli("Couriers collect parcels at noon.")
        self.assertNotIn("possible_duplicate", reply)
        self.assertIsNone(self.store.candidates()[0]["possible_duplicate"])

    def test_a_worker_outage_saves_the_candidate_without_a_match(self):
        self.worker.available = False
        reply = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])
        self.assertEqual(reply["status"], "candidate")
        self.assertNotIn("possible_duplicate", reply)
        # A retry after the outage adds the match.
        self.worker.available = True
        reply = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])
        self.assertEqual(reply["possible_duplicate"]["id"], self.ship)

    def test_the_match_follows_the_status_of_the_active_record(self):
        mid = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])["id"]
        self.store.edit(self.ship, "forget")
        self.assertIsNone(self.store.read_possible_duplicate(mid))
        self.store.edit(self.ship, "restore")
        self.assertEqual(self.store.read_possible_duplicate(mid)["id"], self.ship)

    def test_a_purge_removes_the_match(self):
        mid = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])["id"]
        other = self.store.submit("task", self.DUPLICATE + " Again.", "Seen.", ["s"])
        count = "SELECT count(*) AS n FROM record_duplicates"
        self.assertEqual(self.store.one(count)["n"], 2)
        # A purge of a candidate removes its match.
        self.store.edit(mid, "forget")
        self.purge(mid)
        self.assertEqual(self.store.one(count)["n"], 1)
        # A purge of the matched record removes the matches that name it.
        self.store.edit(self.ship, "forget")
        self.purge(self.ship)
        self.assertEqual(self.store.one(count)["n"], 0)
        self.assertEqual(self.store.inspect(other["id"])["status"], "candidate")

    def test_a_claim_without_a_vector_saves_the_candidate(self):
        # The fake embedder gives a zero vector when no word is longer than two letters.
        reply = self.store.submit("task", "30 kg.", "Seen.", ["s"])
        self.assertEqual(reply["status"], "candidate")
        self.assertNotIn("possible_duplicate", reply)

    def test_a_record_that_stops_being_active_before_the_save_gets_no_match(self):
        real = self.store._nearest_active_record

        def forget_after_lookup(text):
            found = real(text)
            self.store.edit(self.ship, "forget")
            return found

        with patch.object(self.store, "_nearest_active_record", forget_after_lookup):
            self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])
        count = "SELECT count(*) AS n FROM record_duplicates"
        self.assertEqual(self.store.one(count)["n"], 0)

    def test_a_changed_claim_drops_the_match(self):
        mid = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])["id"]
        record = self.store.inspect(mid)
        improvement = {
            "text": record["text"],
            "evidence": "Rechecked.",
            "example": None,
            "check": None,
        }
        self.store.apply_record_improvement(
            mid, improvement, expected_version=record["record_version"]
        )
        self.assertEqual(self.store.read_possible_duplicate(mid)["id"], self.ship)
        record = self.store.inspect(mid)
        improvement["text"] = "Couriers collect parcels at noon."
        self.store.apply_record_improvement(
            mid, improvement, expected_version=record["record_version"]
        )
        self.assertIsNone(self.store.read_possible_duplicate(mid))

    def test_an_older_store_gets_the_table(self):
        with self.store.db:
            self.store.db.execute("DROP TABLE record_duplicates")
        reply = Store(self.root).submit("task", self.DUPLICATE, "Seen.", ["s"])
        self.assertEqual(reply["possible_duplicate"]["id"], self.ship)

    def legacy_table(self, rows):
        """Make the table of 385c411, whose owner key has no delete action."""
        db = self.store.db
        with db:
            db.execute("DROP TABLE record_duplicates")
            db.execute(LEGACY_DUPLICATES)
            db.executemany("INSERT INTO record_duplicates VALUES(?,?,?)", rows)

    def test_a_table_without_the_cascade_is_migrated(self):
        mid = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])["id"]
        self.legacy_table([(mid, self.ship, 0.9)])
        reopened = Store(self.root)
        actions = [
            row[6]
            for row in reopened.db.execute("PRAGMA foreign_key_list(record_duplicates)")
        ]
        self.assertEqual(actions, ["CASCADE"])
        self.assertEqual(reopened.read_possible_duplicate(mid)["similarity"], 0.9)

    def test_a_row_without_its_record_stops_the_migration(self):
        self.store.db.execute("PRAGMA foreign_keys=OFF")
        self.legacy_table([(999, self.ship, 0.9)])
        with self.assertRaisesRegex(ValueError, "Cannot migrate record_duplicates"):
            Store(self.root)

    def test_an_earlier_process_purges_after_the_migration(self):
        mid = self.store.submit("task", self.DUPLICATE, "Seen.", ["s"])["id"]
        self.assertEqual(self.store.read_possible_duplicate(mid)["id"], self.ship)
        self.legacy_table([(mid, self.ship, 0.8)])
        # A new process migrates the table. The earlier process keeps its connection.
        Store(self.root)
        db = self.store.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            # The purge of 385c411^ deletes these rows and then the record itself.
            for table in EARLIER_PURGE_TABLES:
                db.execute(f"DELETE FROM {table} WHERE memory=?", (mid,))
            db.execute("DELETE FROM search WHERE rowid=?", (mid,))
            db.execute("DELETE FROM memories WHERE id=?", (mid,))
        count = "SELECT count(*) AS n FROM record_duplicates"
        self.assertEqual(self.store.one(count)["n"], 0)

    def test_a_record_with_a_zero_vector_does_not_hide_the_match(self):
        store = Store(self.repo("zero"))
        self.verified(store, "Up to 30 kg.", "b", task="zero")
        ship = self.verified(store, "Shipment weighs at most 30 kg.", "s")
        store.start("task", "Record shipping rules.")
        reply = store.submit("task", self.DUPLICATE, "Seen.", ["s"])
        self.assertEqual(reply["possible_duplicate"]["id"], ship)

    def test_another_project_gets_no_match(self):
        other = Store(self.repo("other"))
        self.verified(other, "Couriers collect parcels at noon.", "s")
        other.start("task", "Record shipping rules.")
        reply = other.submit("task", self.DUPLICATE, "Seen.", ["s"])
        self.assertNotIn("possible_duplicate", reply)

    def purge(self, memory):
        preview = self.store.deletion_preview(memory)
        self.store.delete_record(
            memory,
            expected_version=preview["record_version"],
            expected_effects_version=preview["effects_version"],
        )


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAS_VECTORS, "sqlite-vec and SQLite extension loading are needed")
class CatalogCheckTests(Repositories):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.root)
        self.addCleanup(lambda: self.store.close())
        self.ship = self.verified(self.store, "Shipment weighs at most 30 kg.", "s")
        self.bill = self.verified(self.store, "Invoices round totals to cents.", "b")

    def change_catalog(self, *domains: dict) -> Store:
        catalog = {**CATALOG, "domains": [*CATALOG["domains"], *domains]}
        path = self.root / ".memory/domains.json"
        path.write_text(json.dumps(catalog))
        # The automatic check waits until the catalog file stays unchanged.
        os.utime(path, (time.time() - 600, time.time() - 600))
        self.store.close()
        self.store = Store(self.root)
        return self.store

    def outdated(self) -> set[int]:
        return {r["id"] for r in self.store.records() if r["scopes_catalog_changed"]}

    def test_a_catalog_change_flags_only_the_memories_that_it_can_affect(
        self,
    ) -> None:
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        self.assertEqual(self.outdated(), {self.ship, self.bill})
        # Without the worker, nothing is decided, and the version stays open.
        self.worker.available = False
        self.assertEqual(store.settle_catalog_change(), ([], 0, False))
        self.assertEqual(
            store.check_catalog_change(True),
            {"ids": [], "cleared": 0, "wait": 0},
        )
        self.assertEqual(self.outdated(), {self.ship, self.bill})
        self.worker.available = True
        # The new domain is near the shipment rule only.
        self.assertEqual(
            store.check_catalog_change(True),
            {"ids": [self.ship], "cleared": 1, "wait": 0},
        )
        self.assertEqual(self.outdated(), {self.ship})
        # The judge gets the nearest memories once for each catalog version.
        self.assertEqual(
            store.check_catalog_change(True),
            {"ids": [], "cleared": 0, "wait": 0},
        )

    def test_without_the_judge_a_change_only_clears_flags(self) -> None:
        store = self.change_catalog({"id": "f", "name": "Freight"})
        self.assertEqual(
            store.check_catalog_change(False),
            {"ids": [], "cleared": 2, "wait": 0},
        )
        # A later judge run still claims the version once.
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        self.assertEqual(store.check_catalog_change(True)["ids"], [self.ship])
        # A request without the judge does not reopen the version.
        store.check_catalog_change(False)
        self.assertEqual(store.check_catalog_change(True)["ids"], [])
        (self.root / ".memory/domains.json").touch()
        self.assertGreater(store.check_catalog_change(True)["wait"], 0)

    def test_a_memory_that_changes_during_the_check_keeps_its_flag(self) -> None:
        store = self.change_catalog({"id": "f", "name": "Freight"})
        similarity = store._domain_similarity

        def edit_meanwhile(keys: list[str]) -> object:
            # Another process replaces the vector of the billing rule.
            with store.db:
                store.db.execute(
                    "UPDATE vector_sources SET digest='new' WHERE memory=?",
                    (self.bill,),
                )
            return similarity(keys)

        with patch.object(store, "_domain_similarity", edit_meanwhile):
            self.assertEqual(store.settle_catalog_change(), ([], 1, False))
        self.assertEqual(self.outdated(), {self.bill})

    def test_an_affected_memory_that_changes_is_not_picked(self) -> None:
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        similarity = store._domain_similarity

        def edit_meanwhile(keys: list[str]) -> object:
            # The user confirms the domains of the shipment rule meanwhile.
            with store.db:
                store._stamp_record_scopes(self.ship)
            return similarity(keys)

        with patch.object(store, "_domain_similarity", edit_meanwhile):
            self.assertEqual(store.settle_catalog_change(), ([], 1, False))

    def test_a_memory_confirmed_after_the_settle_is_not_claimed(self) -> None:
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        settle = store.settle_catalog_change

        def confirm_after_settle() -> tuple[list[int], int, bool]:
            result = settle()
            # The user confirms the domains of the shipment rule before the claim.
            with store.db:
                store._stamp_record_scopes(self.ship)
            return result

        with patch.object(store, "settle_catalog_change", confirm_after_settle):
            self.assertEqual(store.check_catalog_change(True)["ids"], [])
        rows = store.db.execute("SELECT count(*) FROM catalog_check_claims")
        self.assertEqual(rows.fetchone()[0], 0)

    def test_a_stopped_judge_run_is_claimed_again_later(self) -> None:
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        self.assertEqual(store.check_catalog_change(True)["ids"], [self.ship])

        def age_claim() -> None:
            with store.db:
                store.db.execute("UPDATE catalog_checks SET judged=judged-1000")

        # A fresh claim belongs to a run that may still go on.
        self.assertEqual(store.check_catalog_change(True)["ids"], [])
        age_claim()
        # The page closed before the judge read the memory.
        self.assertEqual(store.check_catalog_change(True)["ids"], [self.ship])
        self.assertEqual(store.check_catalog_change(False)["ids"], [])
        # A judge answer finishes the memory.
        store.save_record_domain_review(
            self.ship, store.current_catalog_version(), None, "Judge down."
        )
        age_claim()
        self.assertEqual(store.check_catalog_change(True)["ids"], [])

    def test_a_failed_run_keeps_a_waiting_difference(self) -> None:
        store = self.store
        version = store.current_catalog_version()
        store.save_record_domain_review(
            self.bill, version, [{"id": "s", "reason": "Ship."}]
        )
        failed = store.save_record_domain_review(self.bill, version, None, "Down.")
        self.assertEqual((failed["status"], failed["error"]), ("failed", "Down."))
        kept = store.db.execute(
            "SELECT status FROM record_domain_reviews WHERE memory=?", (self.bill,)
        ).fetchone()[0]
        self.assertEqual(kept, "differs")
        # Without a waiting difference, the failure stays for the user.
        store.save_record_domain_review(self.ship, version, None, "Down.")
        kept = store.db.execute(
            "SELECT status FROM record_domain_reviews WHERE memory=?", (self.ship,)
        ).fetchone()[0]
        self.assertEqual(kept, "failed")

    def test_a_domain_decision_counts_beside_a_check_review(self) -> None:
        store = self.store
        store.save_record_domain_review(
            self.bill, store.current_catalog_version(), [{"id": "s", "reason": "Ship."}]
        )
        with patch.object(type(store), "open_check_reviews", return_value=[self.bill]):
            self.assertEqual(store.count_domain_decisions(), 1)
            kinds = {r["id"]: r["review"] for r in store.overview_reviews()}
            self.assertEqual(kinds[self.bill], "check")

    def test_a_changed_domain_is_compared_with_every_memory(self) -> None:
        store = self.change_catalog({"id": "f", "name": "Freight"})
        vectors = store.db.execute("SELECT count(*) FROM vectors").fetchone()[0]
        similarity = store._domain_similarity(["f"])
        assert similarity is not None
        self.assertEqual(len(similarity), vectors)

    def test_a_review_of_an_earlier_catalog_does_not_block_the_check(self) -> None:
        version = self.store.current_catalog_version()
        self.store.save_record_domain_review(
            self.bill, version, [{"id": "s", "reason": "Shipping."}]
        )
        store = self.change_catalog({"id": "f", "name": "Freight"})
        self.assertEqual(store.settle_catalog_change(), ([], 2, True))

    def test_an_unknown_earlier_catalog_affects_a_memory(self) -> None:
        with self.store.db:
            self.store.db.execute("DELETE FROM catalog_nodes")
        store = self.change_catalog({"id": "f", "name": "Freight"})
        self.assertEqual(
            store.settle_catalog_change(), ([self.ship, self.bill], 0, True)
        )

    def test_a_removed_domain_affects_its_memories(self) -> None:
        catalog = {"version": 1, "domains": [CATALOG["domains"][1]]}
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        self.store.close()
        self.store = Store(self.root)
        # No domain is new or changed, so the decision needs no worker.
        self.worker.available = False
        self.assertEqual(self.store.settle_catalog_change(), ([self.bill], 1, True))

    def test_git_history_supplies_an_unknown_earlier_catalog(self) -> None:
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "add", ".memory/domains.json"], check=True)
        subprocess.run([*git, "commit", "-qm", "Catalog"], check=True)
        with self.store.db:
            self.store.db.execute("DELETE FROM catalog_nodes")
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        store = self.change_catalog(freight)
        # Without Git, both memories would count as affected.
        self.assertEqual(store.settle_catalog_change(), ([self.ship], 1, True))

    def test_the_judge_gets_each_affected_memory(self) -> None:
        with self.store.db:
            self.store.db.execute("DELETE FROM catalog_nodes")
        store = self.change_catalog({"id": "f", "name": "Freight"})
        self.assertEqual(store.catalog_check_wait(), 0)
        # A store of an earlier version has no reasons for an automatic domain change.
        with store.db:
            store.db.execute("ALTER TABLE automatic_domain_changes DROP COLUMN reasons")
        store.close()
        store = Store(self.root)
        self.addCleanup(store.close)
        self.assertEqual(store.automatic_domain_changes(), {})
        self.assertEqual(
            store.check_catalog_change(True)["ids"], [self.ship, self.bill]
        )

    def test_a_change_of_its_own_domain_affects_a_memory(self) -> None:
        billing = {"id": "b", "name": "Billing", "description": "Payments"}
        catalog = {"version": 1, "domains": [billing, CATALOG["domains"][1]]}
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        self.store.close()
        self.store = Store(self.root)
        # Without the worker, only the direct change decides.
        self.worker.available = False
        self.assertEqual(self.store.settle_catalog_change(), ([self.bill], 0, False))

    def test_a_move_to_the_background_affects_only_the_memories_of_the_domain(
        self,
    ) -> None:
        # The new domain is near the shipment rule, so a change of it can fit that rule.
        freight = {"id": "f", "name": "Freight", "description": "Shipment weighs"}
        self.change_catalog(freight).settle_catalog_change()
        with self.store.db:
            for memory in (self.ship, self.bill):
                self.store._stamp_record_scopes(memory)
        # The judge suggests a background domain only when no other domain fits.
        self.worker.available = False
        store = self.change_catalog({**freight, "background": True})
        self.assertEqual(store.settle_catalog_change(), ([], 2, True))
        # The move back can fit a memory that does not have the domain.
        self.worker.available = True
        store = self.change_catalog(freight)
        self.assertEqual(store.settle_catalog_change(), ([self.ship], 1, True))
        with store.db:
            store._stamp_record_scopes(self.ship)
        # A new description beside the move is a change like any other.
        moved = {**freight, "description": "Shipment weighs a lot", "background": True}
        store = self.change_catalog(moved)
        self.assertEqual(store.settle_catalog_change()[0], [self.ship])

    def test_a_memory_of_a_domain_that_moves_to_the_background_is_checked(self) -> None:
        billing, shipping = CATALOG["domains"]
        catalog = {
            "version": 1,
            "domains": [{**billing, "background": True}, shipping],
        }
        (self.root / ".memory/domains.json").write_text(json.dumps(catalog))
        self.store.close()
        self.store = Store(self.root)
        self.worker.available = False
        self.assertEqual(self.store.settle_catalog_change(), ([self.bill], 1, True))

    def test_only_fields_that_the_judge_reads_change_a_domain(self) -> None:
        before = {"s": {"id": "s", "name": "Shipping", "aliases": ["post"]}}
        after = {
            "s": {"id": "s", "name": "Shipping", "aliases": ["mail"]},
            "f": {"id": "f", "name": "Freight"},
        }
        self.assertEqual(changed_domains(before, after), ["f"])
        after["s"]["description"] = "Parcels."
        self.assertEqual(changed_domains(before, after), ["s", "f"])
