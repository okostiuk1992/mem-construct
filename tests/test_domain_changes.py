"""Edit, merge and remove a catalog domain with the stored data that names it."""

import json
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
        return self.change(
            "apply", status, action="edit", id=domain, **{**values, **fields}
        )

    def test_an_edit_changes_the_words_and_keeps_other_fields(self) -> None:
        self.write({"id": "x", "name": "Exports", "aliases": ["csv"], "owner": "ann"})
        before = self.s.catalog_path().read_bytes()
        fields = {"name": "Data export", "description": "", "aliases": ["csv", "xlsx"]}
        plan = self.change("preview", action="edit", id="x", **fields)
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
        self.assertEqual(plan["impact"]["lost"], 2)
        plan = self.change("preview", action="merge", id="x", into="r")
        self.assertEqual(plan["uncovered_modules"], [])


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
            reply = self.api("POST", "catalog/domains/analyze", {"recent": 10})
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()["suggestions"]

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
            [(r["id"], r["merge_into"]) for r in kept], [("unused", "coded")]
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
