import json
import os
import shutil
import socket
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture

from mem_construct.memory.application.store import Store
from mem_construct.ui.interface.agent_sessions import Companion
from mem_construct.ui.interface.server import UIServer
from mem_construct.workspace.infrastructure.project import store_folder


class CompanionTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.s.db.close)
        self.s.record_host_turn("old", "sid", "turn", None, agent="codex")
        folder = store_folder(self.root)
        self.link = Companion(folder.parent)
        self.digest = folder.name
        self.row = {"project": self.digest, "key": "codex:sid"}
        self.request = {"version": 2, "sessions": [self.row]}

    def test_rejects_unknown_project_formats(self) -> None:
        for version in (1, 4, "2", 3.0, None):
            with self.assertRaisesRegex(ValueError, "project version"):
                self.link.exchange(dict(self.request, project_version=version))

    def test_current_project_format_omits_verdict_data(self) -> None:
        project = self.link.exchange(dict(self.request, project_version=3))["projects"][
            self.digest
        ]
        self.assertNotIn("verdicts", project)
        self.assertNotIn("pass_rate", project["usage"][0])
        for stats in (project["usage"][0]["stats"], project["indicators"]["codex:sid"]):
            self.assertEqual(
                set(stats), {"created", "delivered", "verified", "candidates"}
            )

    def test_isolation(self) -> None:
        self.link.exchange(
            {
                "version": 2,
                "sessions": [
                    dict(self.row, key="claude:sid"),
                    dict(self.row, project="0" * 64),
                ],
            }
        )
        self.assertFalse(self.link.project(self.digest)["tasks"])
        with self.assertRaises(ValueError):
            self.link.exchange(
                {"version": 2, "sessions": [dict(self.row, project="../")]}
            )

    def test_socket(self) -> None:
        directory = self.base / "links"
        with self.link.running(directory), socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(str(next(directory.glob("*.sock"))))
            client.sendall(json.dumps(self.request).encode() + b"\n")
            with client.makefile("rb") as stream:
                project = json.loads(stream.readline())["projects"][self.digest]
            self.assertEqual(project["tasks"], {"codex:sid": ["old"]})
        self.assertFalse(list(directory.iterdir()))

    def test_only_known_routes_open(self) -> None:
        self.link.url = "http://localhost/private/"
        response = self.link.exchange(self.request)
        self.assertNotIn("private", json.dumps(response))
        key = response["projects"][self.digest]["links"]["old"]
        with patch("webbrowser.open", return_value=True) as launch:
            self.assertFalse(
                self.link.exchange({"version": 2, "open": "https://example.org"})[
                    "opened"
                ]
            )
            self.link.exchange({"version": 2, "open": key})
            launch.assert_called_once_with(
                self.link.url + "#/" + self.digest + "/tasks?task=old"
            )

    def test_indicators(self) -> None:
        self.record("Round the charge.", "r")
        self.s.submit("old", "A separate memory.", "Evidence.", ["s"])
        self.s.record_host_turn("new", "sid", "two", None, agent="codex")
        self.s.recall("new", "charge", "first")
        project = self.link.exchange(self.request)["projects"][self.digest]
        self.assertEqual(
            project["indicators"]["codex:sid"],
            dict(
                delivered=1,
                created=2,
                verified=1,
                candidates=1,
                passed=0,
                failed=0,
                unjudged=2,
            ),
        )
        self.assertNotIn("Round the charge", json.dumps(project))

    def test_attention(self) -> None:
        self.s.submit("old", "A memory.", "Evidence.", ["s"])
        self.row["status"] = "waiting"
        project = self.link.exchange(self.request)["projects"][self.digest]
        self.assertEqual(project["sessions"]["codex:sid"]["status"], "waiting")
        # A task without a verdict is not an attention item.
        self.assertEqual([item["count"] for item in project["attention"]], [1])

    def test_subagent_source(self) -> None:
        self.row["parent"] = "claude:parent"
        project = self.link.exchange(self.request)["projects"][self.digest]
        self.assertEqual(project["sessions"]["codex:sid"]["parent"], "claude:parent")
        self.assertEqual(project["tasks"], {"codex:sid": ["old"]})

    def test_domain_suggestions(self) -> None:
        mid = self.record("Use the refund limit.", "r")
        self.record("Ship separately.", "s")
        self.s.submit("old", "A candidate.", "Evidence.", ["r"])
        self.row["files"] = ["src/refund.py"]
        project = self.link.exchange(self.request)["projects"][self.digest]
        self.assertEqual([r["id"] for r in project["related"]["codex:sid"]], [mid])
        self.s.edit(mid, "forget")
        self.assertFalse(
            self.link.exchange(self.request)["projects"][self.digest]["related"]
        )
        self.row["files"] = ["../refund.py"]
        with self.assertRaises(ValueError):
            self.link.exchange(self.request)

    def test_usage_deduplicates_parents(self) -> None:
        self.row["tokens"] = 1234
        self.s.record_host_turn("new", "child", "two", None, agent="codex")
        self.request["sessions"].append(
            dict(self.row, key="codex:child", parent="codex:sid")
        )

        def report() -> dict:
            return self.link.exchange(self.request)["projects"][self.digest]["usage"][0]

        self.assertIsNone(report()["pass_rate"])
        self.assertEqual(report()["tokens"], 1234)
        self.assertEqual(report()["sessions"], 1)

    def test_review_keeps_decisions_separate(self) -> None:
        mid = self.s.submit("old", "A candidate.", "Evidence.", ["s"])["id"]
        self.s.submit("new", "An unrelated candidate.", "Evidence.", ["s"])
        project = self.link.exchange(self.request)["projects"][self.digest]
        self.assertEqual(list(project["review"]), ["old"])
        link = project["review"]["old"][0]["link"]
        self.assertEqual(
            self.link.routes[link], self.digest + "/review?record=" + str(mid)
        )
        self.assertEqual(project["verdicts"]["old"], "unjudged")
        self.s.edit(mid, "verify", "Confirmed.")
        self.assertEqual(
            self.link.exchange(self.request)["projects"][self.digest]["review"]["old"],
            [],
        )
        self.assertNotIn(link, self.link.routes)

    def test_expired_snapshot(self) -> None:
        self.link.exchange(self.request)
        with patch("time.monotonic", return_value=float("inf")):
            self.assertEqual(self.link.project(self.digest), {})

    def test_server_uses_its_own_token(self) -> None:
        with UIServer(self.link.state) as server:
            self.assertEqual(server.companion.url, server.url())
            self.assertNotIn(
                server.token, json.dumps(server.companion.exchange(self.request))
            )

    def test_grouped_task_uses_the_agent_of_each_turn(self) -> None:
        self.s.record_host_turn("old", "second", "two", None, agent="claude")
        self.s.record_host_turn("old", "second", "two", None, agent="codex")
        rows = [
            self.row,
            dict(self.row, key="claude:second"),
            dict(self.row, key="codex:second"),
        ]
        self.link.exchange({"version": 2, "sessions": rows})
        self.assertEqual(
            self.link.project(self.digest)["tasks"],
            {"codex:sid": ["old"], "claude:second": ["old"]},
        )

    def test_legacy_turns_do_not_guess_grouped_agents(self) -> None:
        with self.s.db:
            self.s.db.execute("ALTER TABLE host_turns DROP COLUMN agent")
        self.link.exchange(self.request)
        self.assertEqual(
            self.link.project(self.digest)["tasks"], {"codex:sid": ["old"]}
        )
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO host_turns(task,session,turn) VALUES('old','another','two')"
            )
        self.link.exchange(self.request)
        self.assertFalse(self.link.project(self.digest)["tasks"])
        migrated = Store(self.root)
        self.addCleanup(migrated.close)
        migrated.record_host_turn("old", "sid", "turn", None, agent="codex")
        self.link.exchange(self.request)
        self.assertEqual(
            self.link.project(self.digest)["tasks"], {"codex:sid": ["old"]}
        )

    def test_overlap_uses_server_catalog_override(self) -> None:
        self.record("Use the refund limit.", "r")
        self.row["files"] = ["refund.py"]
        (self.root / ".memory/domains.json").rename(self.root / "override.json")
        with patch.dict(os.environ, {"MEMORY_CATALOG": "override.json"}):
            link = Companion(self.link.state)
        with patch.dict(os.environ, {"MEMORY_CATALOG": "another-project.json"}):
            data = link.exchange(self.request)["projects"][self.digest]
            self.assertIn("codex:sid", data["related"])

    def test_usage_keeps_a_child_from_another_repository(self) -> None:
        self.row.update(parent="claude:other", tokens=19)
        usage = self.link.exchange(self.request)["projects"][self.digest]["usage"]
        self.assertEqual(len(usage), 1)
        self.assertEqual(
            (usage[0]["agent"], usage[0]["tokens"], usage[0]["pass_rate"]),
            ("codex", 19, None),
        )

    def test_browser_link_expires_and_can_only_be_used_once(self) -> None:
        self.link.exchange(self.request)
        url = self.link.browser_link(self.digest, "codex:sid")
        self.assertTrue(
            url.startswith("http://127.0.0.1:7340/s?tool=codex&id=sid#memc=")
        )
        ticket = url.split("#memc=")[1]
        request = {"version": 2, "redeem": ticket}
        self.assertTrue(self.link.exchange(request)["accepted"])
        self.assertFalse(self.link.exchange(request)["accepted"])
        with self.assertRaises(ValueError):
            self.link.browser_link(self.digest, "codex:missing")
        ticket = self.link.browser_link(self.digest, "").split("#memc=")[1]
        with patch("time.monotonic", return_value=float("inf")):
            self.assertFalse(
                self.link.exchange({"version": 2, "redeem": ticket})["accepted"]
            )

    @unittest.skipUnless(
        shutil.which("node"), "Node.js is required for frontend tests."
    )
    def test_child_overview_and_finish_only_for_ready_chats(self) -> None:
        script = (
            Path(__file__).parents[1]
            / "src/mem_construct/ui/interface/static/companion.js"
        )
        subprocess.run(
            [
                "node",
                "-e",
                r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const code = require("node:fs").readFileSync(process.argv[1],"utf8");
const h = (tag, attrs, ...children) => ({tag,attrs,children});
async function check(status, overview=false) {
  let nodes;
  const slot = {dataset:{sessions:"task"},hasAttribute:key=>key==="data-finish",replaceChildren(...args){nodes=args;}};
  const data = {sessions:{"codex:sid":{status}},tasks:{"codex:sid":["task"]},review:{task:[]}};
  if (overview) {
    slot.dataset.sessions = "";
    data.sessions["codex:sid"].parent = "claude:other";
    data.tasks = {};
  }
  const view = {querySelector:()=>slot,querySelectorAll:()=>[slot]};
  vm.runInNewContext(code,{document:{getElementById:()=>view},state:{digest:"project"},
    MutationObserver:class {observe(){}}, setInterval(){}, projectApi:async()=>data, URLSearchParams, h});
  await new Promise(resolve=>setImmediate(resolve));
  if (overview) {
    assert.match(JSON.stringify(nodes),/Connect Agent Sessions/);
    assert.match(JSON.stringify(nodes),/Open codex sub-agent/);
    return;
  }
  assert.match(JSON.stringify(nodes),/Open codex chat/);
  assert.equal(JSON.stringify(nodes).includes("Mark only chats"),status==="review");
}
(async()=>{await check("active",true);for(const status of ["active","waiting","review","archived","idle"]) await check(status);})();
""",
                str(script),
            ],
            check=True,
        )

    def test_legacy_client_cannot_read_or_open(self) -> None:
        self.link.url = "http://localhost/private/"
        response = self.link.exchange(self.request)
        key = response["projects"][self.digest]["links"]["old"]
        with patch("webbrowser.open") as launch:
            for request in (dict(self.request, version=1), {"version": 1, "open": key}):
                with self.assertRaisesRegex(ValueError, "Unsupported protocol"):
                    self.link.exchange(request)
            launch.assert_not_called()

    def test_older_writer_after_agent_migration(self) -> None:
        with self.s.db:
            self.s.db.execute("UPDATE host_turns SET agent=NULL WHERE task='old'")
        self.link.exchange(self.request)
        self.assertEqual(
            self.link.project(self.digest)["tasks"], {"codex:sid": ["old"]}
        )
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO host_turns(task,session,turn) VALUES('old','another','two')"
            )
        self.link.exchange(self.request)
        self.assertFalse(self.link.project(self.digest)["tasks"])
