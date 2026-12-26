"""Edit, merge and remove a catalog domain with the stored data that names it."""

import json
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from test_ui import ServerFixture

from mem_construct.agents.infrastructure.domain_suggestions import HEALTH_SCHEMA
from mem_construct.classification.domain.changes import (
    DomainMerge,
    DomainRemoval,
    changed_catalog,
)
from mem_construct.memory.application.store_domains import DomainStore
from mem_construct.memory.domain.records import approval_needs_proof
from mem_construct.memory.domain.sharing import change, encode_changes
from mem_construct.memory.interface.team import merged_snapshot, team_file


class ChangedCatalogTests(unittest.TestCase):
    def test_a_merge_keeps_one_level_of_parents(self) -> None:
        nodes = {
            "a": {"id": "a", "name": "A"},
            "b": {"id": "b", "name": "B", "parent": "a"},
            "c": {"id": "c", "name": "C", "parent": "a"},
            "d": {"id": "d", "name": "D"},
            "e": {"id": "e", "name": "E", "parent": "d"},
        }

        def parents(change: DomainMerge | DomainRemoval) -> dict[str, str | None]:
            changed = changed_catalog(nodes, change)
            return {key: node.get("parent") for key, node in changed.items()}

        into_child = parents(DomainMerge("a", "b"))
        self.assertEqual(into_child, {"b": None, "c": "b", "d": None, "e": "d"})
        into_other_child = parents(DomainMerge("a", "e"))
        self.assertEqual(into_other_child, {"b": "d", "c": "d", "d": None, "e": "d"})
        removed = parents(DomainRemoval("a"))
        self.assertEqual(removed, {"b": None, "c": None, "d": None, "e": "d"})
        self.assertEqual(nodes["b"]["parent"], "a")


class DomainChangeTests(ServerFixture):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.s.close)

    def write(self, *domains: dict) -> None:
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "domains": [*data["domains"], *domains]}))

    def reopen(self):
        return self.server.open_store(self.digest, vectors=True)

    def version(self) -> str:
        return self.api("GET", "catalog").json()["version"]

    def change(self, operation: str, status: int = 200, **fields: object) -> dict:
        body = {"operation": operation, "version": self.version(), **fields}
        reply = self.api("POST", "catalog/domains/change", body)
        self.assertEqual(reply.status, status, reply.body)
        return reply.json()

    def domains(self) -> dict[str, dict]:
        rows = json.loads(self.s.catalog_path().read_text())["domains"]
        return {row["id"]: row for row in rows}

    def edit(self, domain: str, status: int = 200, **fields: object) -> dict:
        shown = {
            row["id"]: row for row in self.api("GET", "catalog").json()["domains"]
        }[domain]
        values = {key: shown[key] for key in ("name", "description", "aliases")}
        values["shown"] = shown["aliases"]
        return self.change(
            "apply", status, action="edit", id=domain, **{**values, **fields}
        )

    def test_an_edit_changes_the_words_and_keeps_other_fields(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"], "owner": "ann"})
        before = self.s.catalog_path().read_bytes()
        fields = {"name": "Data export", "description": "", "aliases": ["csv", "xlsx"]}
        plan = self.change("preview", action="edit", id="x", shown=["csv"], **fields)
        self.assertEqual(plan["memories"], {"active": 0, "waiting": 0, "shared": 0})
        self.assertEqual(self.s.catalog_path().read_bytes(), before)
        self.edit("x", **fields)
        self.assertEqual(
            self.domains()["x"],
            {
                "id": "x",
                "name": "Data export",
                "aliases": ["csv", "xlsx"],
                "owner": "ann",
            },
        )
        self.edit("x", aliases=[])
        self.assertNotIn("aliases", self.domains()["x"])

    def test_an_added_alias_must_not_label_another_domain(self) -> None:
        self.write(
            {"id": "x", "name": "Exports", "aliases": ["csv"]},
            {"id": "y", "name": "Imports", "aliases": ["csv file"]},
        )
        # The earlier overlap stays valid, so the user can still edit the domain.
        self.edit("x", description="CSV exports.")
        for alias in ("csv file import", "imports", "code", "!!", "CSV"):
            with self.subTest(alias=alias):
                reply = self.edit("x", 400, aliases=["csv", alias])
                self.assertIn(alias, reply["error"])

    def test_a_dropped_alias_does_not_return_from_an_accepted_proposal(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"]})
        with self.reopen() as store:
            store.propose_aliases("old", "x", ["report file", "ledger dump"])
            for row in store.alias_proposals():
                store.decide_alias(row["id"], True)
            store.promote_aliases([store.local_aliases()[0]["id"]])
        self.edit("x", description="Exports.")
        # The second alias is still local, so the file does not hold it.
        self.assertEqual(self.domains()["x"]["aliases"], ["csv", "report file"])
        self.edit("x", aliases=["csv"])
        with self.reopen() as store:
            self.assertEqual(store.nodes["x"]["aliases"], ["csv"])
            reply = store.propose_aliases("old", "x", ["report file"])
            self.assertEqual(reply["pending"], [])

    def test_an_upgrade_asks_again_about_an_alias_that_left_the_catalog(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"]})
        with self.reopen() as store:
            store.propose_aliases("old", "x", ["csv", "report file", "ledger dump"])
            with store.db:
                store.db.execute(
                    "INSERT OR IGNORE INTO alias_proposals(domain,alias) VALUES('x','csv')"
                )
                store.db.execute("UPDATE alias_proposals SET status='accepted'")
                # 0.5.0 left this generation.
                store.db.execute("DELETE FROM schema_checks")
                store.db.execute("INSERT INTO schema_checks VALUES(2,0)")
        with self.reopen() as store:
            self.assertEqual(store.nodes["x"]["aliases"], ["csv"])
            self.assertEqual(store.local_aliases(), [])
            pending = {row["alias"]: row["id"] for row in store.alias_proposals()}
            self.assertEqual(set(pending), {"report file", "ledger dump"})
            store.decide_alias(pending["report file"], True)
        # A later open keeps an alias that the user accepted for this store.
        with self.reopen() as store:
            store.db.execute("DELETE FROM schema_checks WHERE id>6")
            store.db.execute("INSERT OR IGNORE INTO schema_checks VALUES(6,0)")
            store.db.commit()
        with self.reopen() as store:
            self.assertIn("report file", store.nodes["x"]["aliases"])

    def test_a_withdrawal_takes_back_only_a_local_accepted_alias(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"]})
        with self.reopen() as store:
            store.propose_aliases(
                "old", "x", ["report file", "ledger dump", "raw dump"]
            )
            shared, local, pending = (row["id"] for row in store.alias_proposals())
            store.decide_alias(shared, True)
            store.decide_alias(local, True)
            store.promote_aliases([shared])
            # A stale review page cannot undo the acceptance.
            with self.assertRaisesRegex(ValueError, "pending"):
                store.decide_alias(local, False)
            # One bad ID leaves the other aliases as they are.
            with self.assertRaisesRegex(ValueError, "local accepted aliases"):
                store.withdraw_aliases([local, pending])
            (withdrawn,) = store.withdraw_aliases([local])
            self.assertEqual(withdrawn["status"], "rejected")
            self.assertEqual(store.nodes["x"]["aliases"], ["csv", "report file"])
            for proposal in (shared, local, pending):
                with self.assertRaisesRegex(ValueError, "local accepted aliases"):
                    store.withdraw_aliases([proposal])

    def test_a_promotion_leaves_out_an_alias_withdrawn_meanwhile(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"]})
        with self.reopen() as store:
            store.propose_aliases("old", "x", ["report file"])
            (row,) = store.alias_proposals()
            store.decide_alias(row["id"], True)

            def withdraw(root, path, text, command):
                self.s.withdraw_aliases([row["id"]])
                return text

            name = "mem_construct.memory.application.store_catalog.format_catalog"
            with (
                patch(name, side_effect=withdraw),
                self.assertRaisesRegex(ValueError, "accepted alias"),
            ):
                store.promote_aliases()
        self.assertEqual(self.domains()["x"]["aliases"], ["csv"])

    def test_an_alias_from_an_old_version_stays_with_the_file(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv", "report file"]})
        path = self.s.catalog_path()
        with self.reopen() as store, store.db:
            store.db.execute(
                """INSERT INTO alias_proposals(task,domain,alias,status)
                VALUES('old','x','report file','accepted')"""
            )
            store.db.execute("DELETE FROM schema_checks")
        with self.reopen() as store:
            self.assertEqual(store.nodes["x"]["aliases"], ["csv", "report file"])
        path.write_text(path.read_text().replace(', "report file"', ""))
        with self.reopen() as store:
            self.assertEqual(store.nodes["x"]["aliases"], ["csv"])
            self.assertEqual(store.local_aliases(), [])
            # An agent can propose it again, and the user decides.
            reply = store.propose_aliases("old", "x", ["report file"])
            self.assertEqual(reply["pending"], ["report file"])
            self.assertEqual(len(store.alias_proposals()), 1)

    def test_a_merge_moves_memories_tasks_and_proposals(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"]})
        with self.reopen() as store:
            store.start("work", "Fix the csv exports")
            active = store.submit("work", "Exports use UTF-8.", "Seen.", ["x"])["id"]
            store.edit(active, "verify", "Read it.")
            waiting = store.submit(
                "work",
                "Exports use UTF-16.",
                "Seen.",
                ["r", "x"],
                replaces=[{"memory": active, "reason": "The code changed."}],
            )["id"]
            store.confirm_task_domains("work", ["x"])
            store.propose_aliases("work", "x", ["report file"])
        plan = self.change("preview", action="merge", id="x", into="r")
        self.assertEqual(plan["memories"], {"active": 1, "waiting": 1, "shared": 0})
        self.change("apply", action="merge", id="x", into="r")

        self.assertNotIn("x", self.domains())
        self.assertLessEqual({"Exports", "csv"}, set(self.domains()["r"]["aliases"]))
        with self.reopen() as store:
            records = {row["id"]: row for row in store.records()}
            for memory in (active, waiting):
                self.assertEqual(json.loads(records[memory]["scopes"]), ["r"])
                self.assertFalse(records[memory]["scopes_catalog_changed"])
            # The draft can still replace the active memory, because only the domain moved.
            replaced = store.read_record_review(waiting)["replaces"]
            self.assertEqual([item["changed"] for item in replaced], [False])
            labels = json.loads(
                store.one("SELECT labels FROM tasks WHERE id='work'")["labels"]
            )
            self.assertEqual(labels["scopes"], ["r"])
            self.assertEqual(
                store.one("SELECT domains FROM task_domains WHERE task='work'"),
                {"domains": '["r"]'},
            )
            self.assertEqual([p["domain"] for p in store.alias_proposals()], ["r"])

    def test_a_merge_keeps_an_open_objection(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            memory = store.submit("old", "Exports use UTF-8.", "Seen.", ["x"])["id"]
            store.propose_review(memory, False, "The code uses UTF-16.")
            self.assertTrue(approval_needs_proof(store.read_record_review(memory)))
        self.change("apply", action="merge", id="x", into="r")
        with self.reopen() as store:
            self.assertTrue(approval_needs_proof(store.read_record_review(memory)))
            row = store.one("SELECT * FROM proposed_reviews WHERE memory=?", (memory,))
            self.assertIn('"r"', row["record_snapshot"].replace("\\", ""))

    def test_a_merge_keeps_team_sharing_open(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            memory = store.submit("old", "Exports use UTF-8.", "Seen.", ["x"])["id"]
            store.edit(memory, "verify", "Read it.")
            items = store.prepare_export([memory])
            store.finish_export(items)
        foreign = change(
            {**items[0]["change"]["record"], "text": "Another claim."}, "b" * 64, None
        )
        data = encode_changes([items[0]["change"], foreign])
        plan = self.change("preview", action="merge", id="x", into="r")
        self.assertEqual(plan["memories"]["shared"], 1)
        self.change("apply", action="merge", id="x", into="r")
        with self.reopen() as store:
            merged = team_file(
                merged_snapshot(store, data, store.prepare_export([memory]))
            )
            self.assertEqual(
                [item["record"]["scopes"] for item in merged], [["r"], ["x"]]
            )
            plan = store.preview_team([items[0]["change"]])
            self.assertEqual(plan["items"][0]["status"], "unchanged")
            # A line that needs an import still needs its domain.
            with self.assertRaisesRegex(ValueError, "Missing IDs"):
                store.preview_team([foreign])

    def test_a_merge_keeps_an_accepted_alias_that_the_target_rejected(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            for domain, accept in (("r", False), ("x", True)):
                store.propose_aliases("old", domain, ["ledger dump"])
                store.decide_alias(store.alias_proposals()[0]["id"], accept)
        self.change("apply", action="merge", id="x", into="r")
        with self.reopen() as store:
            self.assertIn("ledger dump", store.nodes["r"]["aliases"])

    def test_a_removal_leaves_an_open_task_that_can_submit(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            store.start("work", "Fix the exports")
            store.confirm_task_domains("work", ["x"])
        self.change("apply", action="remove", id="x")
        with self.reopen() as store:
            rows = store.db.execute("SELECT * FROM task_domains WHERE task='work'")
            self.assertEqual(rows.fetchall(), [])
            memory = store.submit("work", "One claim.", "Seen.")["id"]
            self.assertEqual(json.loads(store.inspect(memory)["scopes"]), ["unknown"])

    def test_an_edit_refuses_an_alias_that_the_user_did_not_see(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["sync_orders"]})
        with self.reopen() as store:
            store.propose_aliases("old", "x", ["ledger dump"])
            store.decide_alias(store.alias_proposals()[0]["id"], True)
        reply = self.edit("x", 400, description="Exports.", shown=["sync_orders"])
        self.assertIn("changed", reply["error"])
        self.edit("x", aliases=[])
        with self.reopen() as store:
            # The file held the first alias, so it had no proposal before.
            reply = store.propose_aliases("old", "x", ["sync orders", "ledger dump"])
            self.assertEqual(reply["pending"], [])

    def test_a_blank_alias_in_the_file_does_not_block_an_edit(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv", ""]})
        self.edit("x", 400)
        self.edit("x", aliases=["csv"])
        self.assertEqual(self.domains()["x"]["aliases"], ["csv"])

    def test_a_dropped_local_alias_leaves_beside_the_same_words(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            store.propose_aliases("old", "x", ["sync orders"])
            store.decide_alias(store.alias_proposals()[0]["id"], True)
        # The user adds the module name to the file by hand.
        path = self.s.catalog_path()
        path.write_text(
            path.read_text().replace(
                '"name": "Exports"', '"name": "Exports", "aliases": ["sync_orders"]'
            )
        )
        self.edit("x", aliases=["sync_orders"])
        with self.reopen() as store:
            self.assertEqual(store.nodes["x"]["aliases"], ["sync_orders"])

    def test_a_merge_moves_the_kept_overlaps_and_a_removal_drops_them(self) -> None:
        # Exports and Archive each have a term that also labels Shipping.
        self.write(
            {"id": "x", "name": "Exports", "aliases": ["shipping export"]},
            {"id": "y", "name": "Archive", "aliases": ["shipping archive"]},
        )
        export = {"domain": "x", "alias": "shipping export", "also_labels": "s"}
        archive = {"domain": "y", "alias": "shipping archive", "also_labels": "s"}

        def in_file() -> list[dict] | None:
            text = self.s.catalog_path().read_text()
            return json.loads(text).get("kept_overlaps")

        def kept(store: DomainStore) -> list[dict]:
            return [
                {k: v for k, v in row.items() if k != "shared"}
                for row in store.kept_overlaps()
            ]

        with self.reopen() as store:
            store.keep_overlaps([export, archive])
            store.change_domain(DomainMerge("x", "r"), store.current_catalog_version())
        moved = {**export, "domain": "r"}
        with self.reopen() as store:
            # The alias is now a term of Refunds, and the choice of the user stays.
            self.assertCountEqual(kept(store), [moved, archive])
            version = store.current_catalog_version()
            store.change_domain(DomainRemoval("y"), version)
        with self.reopen() as store:
            self.assertEqual(kept(store), [moved])
            rows = store.db.execute("SELECT domain,alias,other FROM kept_overlaps")
            self.assertEqual(
                [tuple(row) for row in rows], [("r", "shipping export", "s")]
            )
            # A shared choice is in the catalog file. A change of the domains moves it there.
            store.share_overlaps()
        self.assertEqual(in_file(), [moved])
        self.write({"id": "z", "name": "Parcels"})
        with self.reopen() as store:
            store.change_domain(DomainMerge("r", "z"), store.current_catalog_version())
        self.assertEqual(in_file(), [{**moved, "domain": "z"}])
        with self.reopen() as store:
            self.assertEqual(
                store.kept_overlaps(), [{**moved, "domain": "z", "shared": True}]
            )
            # The two domains of a pair become one domain: no overlap is left to keep.
            store.change_domain(DomainMerge("s", "z"), store.current_catalog_version())
        self.assertIsNone(in_file())

    def test_a_failed_commit_restores_the_catalog(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        before = self.s.catalog_path().read_bytes()

        def broken(store: DomainStore, _: object) -> None:
            store.db.execute("PRAGMA defer_foreign_keys=ON")
            store.db.execute("INSERT INTO task_domains(task,domains) VALUES('no','[]')")

        with (
            patch.object(DomainStore, "_move_aliases", broken),
            self.reopen() as store,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            store.change_domain(DomainMerge("x", "r"), store.current_catalog_version())
        self.assertEqual(self.s.catalog_path().read_bytes(), before)

    def test_a_failed_file_write_moves_no_memory(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            memory = store.submit("old", "Exports use UTF-8.", "Seen.", ["x"])["id"]
        before = self.s.catalog_path().read_bytes()
        with patch(
            "mem_construct.memory.application.store_catalog.atomic",
            side_effect=OSError("disk full"),
        ):
            body = {"operation": "apply", "version": self.version()}
            body |= {"action": "merge", "id": "x", "into": "r"}
            reply = self.api("POST", "catalog/domains/change", body)
        self.assertGreaterEqual(reply.status, 400)
        self.assertEqual(self.s.catalog_path().read_bytes(), before)
        self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), ["x"])

    def test_a_removal_needs_a_domain_without_open_memories(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        with self.reopen() as store:
            memory = store.submit("old", "Exports use UTF-8.", "Seen.", ["x"])["id"]
        for operation in ("preview", "apply"):
            reply = self.change(operation, 400, action="remove", id="x")
            self.assertIn("1 active or waiting", reply["error"])
        with self.reopen() as store:
            store.edit(memory, "forget")
        self.change("apply", action="remove", id="x")
        self.assertNotIn("x", self.domains())

    def test_a_stale_version_or_a_bad_request_changes_nothing(self) -> None:
        self.write({"id": "x", "name": "Exports"})
        stale = self.version()
        self.edit("x", description="Exports.")
        before = self.s.catalog_path().read_bytes()
        merge = {"action": "merge", "id": "x", "into": "r"}
        for body in (
            {"version": stale, "operation": "apply", **merge},
            {"operation": "apply", **merge},
            {"version": self.version(), **merge},
            {"version": self.version(), "operation": "apply", "id": "x"},
            {"version": self.version(), "operation": "apply", **merge, "into": "x"},
            {"version": self.version(), "operation": "apply", **merge, "into": "no"},
            {"version": self.version(), "operation": "apply", **merge, "id": 7},
            {
                "version": self.version(),
                "operation": "apply",
                "action": "edit",
                "id": "x",
                "name": " ",
                "description": "",
                "aliases": [],
            },
        ):
            with self.subTest(body=body):
                reply = self.api("POST", "catalog/domains/change", body)
                self.assertEqual(reply.status, 400, reply.body)
        self.assertEqual(self.s.catalog_path().read_bytes(), before)

    def test_the_preview_names_modules_and_tasks_that_lose_the_domain(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv_writer"]})
        (self.s.root / "csv_writer.py").write_text("pass\n")
        subprocess.run(["git", "-C", self.s.root, "add", "csv_writer.py"], check=True)
        with self.reopen() as store:
            for task, prompt in (("one", "Fix the exports"), ("two", "@domain(x) go")):
                store.start(task, prompt)
                store.record_host_turn(task, task, "turn", None)
                store.recall(task, prompt, "turn")
        plan = self.change("preview", action="remove", id="x")
        self.assertEqual(plan["uncovered_modules"], ["csv_writer.py"])
        self.assertEqual(plan["placed_modules"], [])
        self.assertEqual(plan["impact"]["lost"], 2)
        plan = self.change("preview", action="merge", id="x", into="r")
        self.assertEqual(plan["uncovered_modules"], [])

    def test_an_edit_places_only_the_modules_of_its_preview(self) -> None:
        shown = next(
            row
            for row in self.api("GET", "catalog").json()["domains"]
            if row["id"] == "r"
        )
        fields = {
            "action": "edit",
            "id": "r",
            "name": shown["name"],
            "description": "",
            "shown": shown["aliases"],
            "aliases": [*shown["aliases"], "csv_writer"],
        }
        self.assertEqual(self.change("preview", **fields)["placed_modules"], [])
        # The file comes after the preview.
        (self.s.root / "csv_writer.py").write_text("pass\n")
        subprocess.run(["git", "-C", self.s.root, "add", "csv_writer.py"], check=True)
        before = self.s.catalog_path().read_bytes()
        refused = self.change("apply", 400, **fields, modules=[])
        self.assertIn("also places csv_writer.py", refused["error"])
        self.assertEqual(self.s.catalog_path().read_bytes(), before)
        modules = self.change("preview", **fields)["placed_modules"]
        self.assertEqual(modules, ["csv_writer.py"])
        # A folder can hold more paths than the size limit of other requests.
        paths = [f"{'folder/' * 10}{number}.py" for number in range(1000)]
        self.change("apply", **fields, modules=[*modules, *paths])
        self.assertIn("csv_writer", self.domains()["r"]["aliases"])

    def test_a_change_of_a_shared_term_places_no_module(self) -> None:
        self.write(
            {"id": "x", "name": "Exports", "aliases": ["csv_writer"]},
            {"id": "y", "name": "Files", "aliases": ["csv_writer"]},
        )
        (self.s.root / "csv_writer.py").write_text("pass\n")
        subprocess.run(["git", "-C", self.s.root, "add", "csv_writer.py"], check=True)
        drop = {"action": "edit", "id": "y", "name": "Files", "description": ""}
        drop |= {"shown": ["csv_writer"], "aliases": []}
        for fields in (
            drop,
            {"action": "remove", "id": "y"},
            {"action": "merge", "id": "x", "into": "r"},
        ):
            with self.subTest(change=fields["action"]):
                plan = self.change("preview", **fields)
                self.assertEqual(plan["placed_modules"], [])
        # A save without modules thus works for a merge that moves the file.
        self.change("apply", action="merge", id="x", into="r")
        self.assertIn("csv_writer", self.domains()["r"]["aliases"])


class DomainSuggestionTests(ServerFixture):
    def analyze(self, *suggestions: dict) -> list[dict]:
        replies = [{"reason": "The counts show it.", **item} for item in suggestions]
        with (
            patch(
                "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
                return_value=json.dumps({"suggestions": replies}),
            ),
            patch(
                "mem_construct.agents.application.suggest_task_domains.REMOVAL_MIN_TASKS",
                self.minimum,
            ),
        ):
            return self.analyze_domains(10)["suggestions"]

    minimum = 0

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        for key in ("unused", "coded", "held"):
            data["domains"].append({"id": key, "name": key, "aliases": ["old " + key]})
        path.write_text(json.dumps(data))
        with self.server.open_store(self.digest, vectors=True) as store:
            store.submit("old", "One claim.", "Seen.", ["held"])
        (self.s.root / "coded.py").write_text("pass\n")
        subprocess.run(["git", "-C", self.s.root, "add", "coded.py"], check=True)

    def test_a_removal_is_suggested_only_without_memories_and_files(self) -> None:
        removals = [
            {"id": key, "action": "remove"} for key in ("unused", "coded", "held")
        ]
        self.assertEqual([r["id"] for r in self.analyze(*removals)], ["unused"])
        self.minimum = 50
        self.assertEqual(
            self.analyze(*removals, {"id": "r", "action": "keep"})[0]["id"], "r"
        )

    def test_a_merge_needs_a_domain_that_stays(self) -> None:
        kept = self.analyze(
            {"id": "unused", "action": "merge", "merge_into": "coded"},
            {"id": "coded", "action": "merge", "merge_into": "unused"},
            {"id": "held", "action": "merge", "merge_into": "missing"},
        )
        self.assertEqual(
            [(r["id"], r["merge_into"]) for r in kept], [("coded", "unused")]
        )

    def test_alias_changes_keep_only_usable_texts(self) -> None:
        (item,) = self.analyze(
            {
                "id": "unused",
                "action": "aliases",
                "add_aliases": ["night batch", "a b c d", "", 7, "old unused"],
                "drop_aliases": ["old unused", "not there"],
            }
        )
        self.assertEqual(item["add_aliases"], ["night batch"])
        self.assertEqual(item["drop_aliases"], ["old unused"])

    def test_the_schema_requires_each_field(self) -> None:
        item = HEALTH_SCHEMA["properties"]["suggestions"]["items"]
        self.assertEqual(set(item["required"]), set(item["properties"]))


if __name__ == "__main__":
    unittest.main()
