"""Module-name labels and the derived sqlite-vec index behind MEMORY_RETRIEVAL=hybrid."""

import hashlib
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
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from project_memory.catalog import (
    EMBEDDER,
    EMBEDDER_ID,
    EMBEDDER_REV,
    MODEL,
    REV,
    EMBEDDING_DIM,
    embed,
    module_scopes,
    parse_embedding_reply,
)
from project_memory.cli import hook
from project_memory.cli import main as cli_main
from project_memory.store import Store, vector_guard_setting, vector_min_similarity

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
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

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
            "MEMORY_CLASSIFIER": "rules-modules",
            "MEMORY_RETRIEVAL": "hybrid",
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
        store.start(task, "Record project rules.", "fixed")
        mid = store.submit(task, text, "Maintainer check.", [scope], "rule")["id"]
        store.edit(mid, "verify", "Confirmed.", example=text)
        return mid

    def vectors(self, store):
        return {m for (m,) in store.db.execute("SELECT memory FROM vectors")}


class ModuleNameTests(Repositories):
    def setUp(self):
        super().setUp()
        # Module-name labels do not need the vector index or the vectors extra.
        env = patch.dict(os.environ, {"MEMORY_RETRIEVAL": "lexical"})
        env.start()
        self.addCleanup(env.stop)

    def test_module_names_label_only_when_keywords_find_no_domain(self):
        store = Store(self.root)
        labels = store.start("t1", "Fix the total in shipping.py", "domain")
        self.assertEqual(labels["scopes"], ["s"])
        self.assertEqual(labels["scope_source"], "module_name")
        self.assertEqual(labels["classifier_override"], "rules-modules")
        # Keywords in the prose win over the module name.
        labels = store.start("t2", "Fix billing rounding in shipping.py", "domain")
        self.assertEqual((labels["scopes"], labels["scope_source"]), (["b"], "rules"))
        # An explicit tag wins over both.
        labels = store.start("t3", "Fix @domain(b) in shipping.py", "domain")
        self.assertEqual(labels["scope_source"], "explicit_tag")

    def test_the_default_classifier_ignores_module_names(self):
        with patch.dict(os.environ, {"MEMORY_CLASSIFIER": "rules"}):
            labels = Store(self.root).start(
                "t", "Fix the total in shipping.py", "domain"
            )
        self.assertEqual(labels["scopes"], ["unknown"])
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
        self.store.start("task", "parcel heavy limit", "domain")
        result = self.store.recall("task", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])
        score = result["vector_scores"][str(self.ship)]
        self.assertGreaterEqual(score, vector_min_similarity())
        stored = json.loads(
            self.store.one("SELECT result FROM events WHERE task='task'")["result"]
        )
        self.assertEqual(stored["vector_scores"], {str(self.ship): score})

    def test_the_guard_skips_the_fallback_for_a_related_task(self):
        # A second shipment record makes the shared word common, so the shipped ranking
        # rejects it. The low cutoff lets the unguarded fallback deliver a record.
        self.verified(self.store, "Shipment labels use blue ink.", "s")
        prompt = "Implement shipment_total(shipments). Preserve the supplied integer unchanged."
        delivered = {}
        for guard in ("off", "on"):
            settings = {
                "MEMORY_VECTOR_GUARD": guard,
                "MEMORY_VECTOR_MIN_SIMILARITY": "0.1",
            }
            with patch.dict(os.environ, settings):
                self.store.start(guard, prompt, "domain")
                result = self.store.recall(guard, prompt, "initial")
            delivered[guard] = [r["id"] for r in result["records"]]
        self.assertEqual(delivered["off"], [self.ship])
        self.assertEqual(delivered["on"], [])
        # The guard keeps the fallback when no informative word occurs in a record.
        with patch.dict(os.environ, {"MEMORY_VECTOR_GUARD": "on"}):
            self.store.start("paraphrase", "parcel heavy limit", "domain")
            result = self.store.recall("paraphrase", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])

    def test_the_shipped_ranking_and_the_cutoff_keep_their_results(self):
        self.store.start("found", "fix billing invoices", "domain")
        result = self.store.recall("found", "fix billing invoices", "initial")
        self.assertIn(self.bill, [r["id"] for r in result["records"]])
        self.assertNotIn("vector_scores", result)
        self.store.start("none", "rename a variable", "domain")
        result = self.store.recall("none", "rename a variable", "initial")
        self.assertEqual((result["records"], "vector_scores" in result), ([], False))

    def test_the_query_is_embedded_only_when_the_fallback_can_run(self):
        def embed_calls(task, prompt):
            before = self.worker.calls
            self.store.start(task, prompt, "domain")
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
        with patch.dict(os.environ, {"MEMORY_VECTOR_GUARD": "on"}):
            self.assertEqual(embed_calls("related", prompt), (0, []))

    def test_a_change_between_the_check_and_the_lookup_skips_the_fallback(self):
        # The check outside the transaction finds a candidate, so no vector is made. The
        # lookup then finds none, and it delivers no record instead of an error.
        with patch.object(Store, "_fallback_can_run", return_value=False):
            self.store.start("race", "parcel heavy limit", "domain")
            result = self.store.recall("race", "parcel heavy limit", "initial")
        self.assertEqual((result["records"], "vector_scores" in result), ([], False))

    def test_the_initial_skip_setting_removes_skip_when_a_record_matches(self):
        # The default is "empty": an unset setting offers no skip either.
        offered = []

        def record(store, state, available):
            offered.append(list(available))
            return available[0]

        settings = {
            "MEMORY_ADAPTIVE_INITIAL": "learned",
            "MEMORY_ADAPTIVE_POLICY": "ucb",
        }
        with patch.object(Store, "_adaptive_action", record):
            for skip in ("learned", "empty", None):
                values = {**settings, "MEMORY_INITIAL_SKIP": skip or ""}
                with patch.dict(os.environ, values):
                    if skip is None:
                        del os.environ["MEMORY_INITIAL_SKIP"]
                    name = skip or "unset"
                    self.store.start(name, "fix billing invoices", "domain")
                    self.store.recall(name, "fix billing invoices", "initial")
            # With no candidate, the first lookup skips without a policy choice.
            with patch.dict(os.environ, {**settings, "MEMORY_INITIAL_SKIP": "empty"}):
                self.store.start("none", "rename a variable", "domain")
                result = self.store.recall("none", "rename a variable", "initial")
        self.assertEqual(
            offered,
            [
                ["recall1", "recall2", "recall3", "skip"],
                ["recall1", "recall2", "recall3"],
                ["recall1", "recall2", "recall3"],
            ],
        )
        self.assertEqual((result["action"], result["records"]), ("skip", []))
        with patch.dict(os.environ, {**settings, "MEMORY_INITIAL_SKIP": "never"}):
            self.store.start("bad", "fix billing invoices", "domain")
            with self.assertRaisesRegex(ValueError, "MEMORY_INITIAL_SKIP"):
                self.store.recall("bad", "fix billing invoices", "initial")

    def test_unset_settings_use_the_keywords_the_learned_lookup_and_ucb(self):
        policies = []

        def choose(policy, credited, available):
            policies.append((policy, list(available)))
            return available[0]

        names = (
            "MEMORY_CLASSIFIER",
            "MEMORY_ADAPTIVE_INITIAL",
            "MEMORY_ADAPTIVE_POLICY",
        )
        with (
            patch.dict(os.environ, dict.fromkeys(names, "")),
            patch("project_memory.store.choose_adaptive_action", choose),
            patch("project_memory.catalog.socket.socket") as sock,
        ):
            for name in names:
                del os.environ[name]
            labels = self.store.start("unset", "fix billing invoices", "domain")
            self.store.recall("unset", "fix billing invoices", "initial")
        self.assertEqual(labels["classifier"], "rules")
        sock.assert_not_called()
        self.assertEqual(policies, [("ucb", ["recall1", "recall2", "recall3"])])

    def test_follow_ups_and_retries_do_not_embed_again(self):
        self.store.start("task", "parcel heavy limit", "domain")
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
        with patch.dict(os.environ, {"MEMORY_RETRIEVAL": "lexical"}):
            old = self.repo("old")
            lexical = Store(old)
            self.verified(lexical, "Shipment weighs at most 30 kg.", "s")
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
        linked.start("task", "parcel heavy limit", "domain")
        result = linked.recall("task", "parcel heavy limit", "initial")
        self.assertEqual([r["id"] for r in result["records"]], [self.ship])

    def test_projects_stay_isolated(self):
        other = Store(self.repo("other"))
        self.assertEqual(self.vectors(other), set())
        other.start("task", "parcel heavy limit", "domain")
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

    def test_invalid_settings_are_rejected(self):
        with patch.dict(os.environ, {"MEMORY_RETRIEVAL": "vector"}):
            with self.assertRaises(ValueError):
                Store(self.root)
        with patch.dict(os.environ, {"MEMORY_VECTOR_MIN_SIMILARITY": "2"}):
            with self.assertRaises(ValueError):
                vector_min_similarity()
        with patch.dict(os.environ, {"MEMORY_VECTOR_GUARD": "yes"}):
            with self.assertRaises(ValueError):
                vector_guard_setting()


class DownloadModelTests(unittest.TestCase):
    def test_download_model_fetches_the_checkpoint_and_the_embedder(self):
        calls = []
        hub = types.ModuleType("huggingface_hub")
        hub.snapshot_download = lambda repo, **kwargs: calls.append((repo, kwargs))
        argv = ["project-memory", "download-model", "/tmp/model-dir"]
        with (
            patch.dict(sys.modules, {"huggingface_hub": hub}),
            patch.object(sys, "argv", argv),
        ):
            cli_main()
        self.assertEqual(
            calls,
            [
                (
                    MODEL,
                    {
                        "revision": REV,
                        "local_dir": "/tmp/model-dir",
                        "allow_patterns": ["*.json", "*.safetensors"],
                    },
                ),
                (
                    EMBEDDER,
                    {
                        "revision": EMBEDDER_REV,
                        "allow_patterns": ["*.json", "*.safetensors", "*.txt"],
                    },
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
