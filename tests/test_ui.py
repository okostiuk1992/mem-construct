"""The project record of a store, and the HTTP handlers of memc ui, through raw requests."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_store import ProjectFixture

from mem_construct.agents.infrastructure.install import install_repository
from mem_construct.workspace.infrastructure.project import (
    PROJECT_FILE,
    STORE_FILE,
    read_project,
    store_folder,
)
from mem_construct.memory.application.store import Store
from mem_construct.ui import UIServer, describe_project, list_projects

PASS = [sys.executable, "-c", "print('1 passed')"]
FAIL = [sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"]
OMIT = object()


def commit(root: Path) -> None:
    (root / "README.md").write_text("x\n")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        + ["commit", "-q", "-m", "init"],
        check=True,
    )


class ProjectRecordTests(ProjectFixture):
    def test_a_new_task_records_the_repository(self):
        record = read_project(self.s.folder)
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(Path(record["root"]).resolve(), self.root.resolve())
        self.assertEqual(record["name"], "main")
        self.assertEqual(
            describe_project(self.s.folder)["name"], "main", "the UI shows the name"
        )

    def test_an_older_store_shows_its_digest_until_the_next_task(self):
        (self.s.folder / PROJECT_FILE).unlink()
        project = describe_project(self.s.folder)
        self.assertIsNone(project["name"])
        self.assertFalse(project["available"])
        self.assertIn("no project record", project["problem"])
        self.assertEqual(project["digest"], self.s.folder.name)

        # A known task changes nothing. A new task writes the record.
        self.s.start("old", "refund again")
        self.assertIsNone(read_project(self.s.folder))
        self.s.start("next", "refund")
        self.assertEqual(describe_project(self.s.folder)["name"], "main")
        self.assertTrue(describe_project(self.s.folder)["available"])

    def test_a_bad_project_file_is_replaced_at_the_next_task(self):
        (self.s.folder / PROJECT_FILE).write_text("[1]")
        self.assertIn("not a version 1", describe_project(self.s.folder)["problem"])
        self.s.start("next", "refund")
        self.assertEqual(read_project(self.s.folder)["name"], "main")

    def test_two_worktrees_of_one_repository_share_one_record(self):
        commit(self.root)
        linked = self.base / "linked"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "worktree",
                "add",
                "-q",
                "-b",
                "f",
                str(linked),
            ],
            check=True,
        )
        (self.s.folder / PROJECT_FILE).unlink()
        other = Store(linked)
        self.assertEqual(other.folder, self.s.folder)
        other.start("from-linked", "refund")
        record = read_project(self.s.folder)
        self.assertEqual(Path(record["root"]).resolve(), self.root.resolve())
        self.assertEqual(record["name"], "main")
        self.assertEqual(len(list_projects(self.base / "state")), 1)

    def test_two_repositories_have_two_records(self):
        second = self.repo("second")
        Store(second).start("t", "refund")
        names = {p["name"]: p for p in list_projects(self.base / "state")}
        self.assertEqual(set(names), {"main", "second"})
        self.assertNotEqual(names["main"]["digest"], names["second"]["digest"])
        self.assertEqual(Path(names["second"]["root"]).resolve(), second.resolve())

    def test_install_records_the_repository(self):
        fresh = self.repo("fresh")
        folder = store_folder(fresh)
        self.assertFalse(folder.exists())
        install_repository(fresh, git_exclude=False)
        self.assertEqual(read_project(folder)["name"], "fresh")
        # The UI lists the store before its first task. It holds no records.
        listed = {p["name"]: p for p in list_projects(self.base / "state")}
        self.assertEqual(listed["fresh"]["records"]["active"], 0)
        self.assertTrue(listed["fresh"]["available"])

    def test_a_moved_repository_is_not_available(self):
        moved = self.repo("moved")
        Store(moved).start("t", "refund")
        folder = store_folder(moved)
        moved.rename(self.base / "elsewhere")
        project = describe_project(folder)
        self.assertFalse(project["available"])
        self.assertIn("does not exist", project["problem"])


class Response:
    def __init__(self, raw: bytes):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {
            k.lower(): v.strip()
            for k, _, v in (line.partition(":") for line in lines[1:])
        }

    def json(self):
        return json.loads(self.body)


class HandlerTests(ProjectFixture):
    def setUp(self):
        super().setUp()
        self.report = self.base / "report.html"
        self.report.write_text("<h1>Benchmark</h1>")
        self.server = UIServer(self.base / "state", benchmark_report=self.report)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.digest = self.s.folder.name
        self.marker = self.base / "ran"

    def request(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        token: str | None = None,
        host: object = None,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> Response:
        """Send one request on a socket, so each header is exactly what the test gives."""
        token = self.server.token if token is None else token
        target = f"/{token}/{path}" if token else f"/{path}"
        lines = [f"{method} {target} HTTP/1.1", "Connection: close"]
        if host is not OMIT:
            lines.append(f"Host: {host or f'127.0.0.1:{self.port}'}")
        data = raw if raw is not None else b""
        if body is not None:
            data = json.dumps(body).encode()
        if body is not None or raw is not None:
            lines.append(f"Content-Length: {len(data)}")
            if not headers or "Content-Type" not in headers:
                lines.append("Content-Type: application/json")
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + data)
            chunks = []
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        return Response(b"".join(chunks))

    def api(self, method: str, path: str, body: object = None, **kw) -> Response:
        return self.request(method, f"api/projects/{self.digest}/{path}", body, **kw)

    def candidate(self, text="Refunds round down.", **kw) -> int:
        return self.s.submit("old", text, "Seen in refunds.py.", ["r"], **kw)["id"]

    def marking(self, code: int = 0) -> list[str]:
        return [
            sys.executable,
            "-c",
            f"import sys; open({str(self.marker)!r}, 'a').write('x'); sys.exit({code})",
        ]

    # The guard.

    def test_every_request_needs_the_session_token(self):
        self.assertEqual(self.request("GET", "api/projects", token="").status, 403)
        self.assertEqual(self.request("GET", "", token="").status, 403)
        wrong = self.request("GET", "api/projects", token="x" * 43)
        self.assertEqual(wrong.status, 403)
        self.assertIn("error", wrong.json())
        self.assertEqual(self.request("GET", "app.js", token="nope").status, 403)
        self.assertEqual(self.request("GET", "api/projects").status, 200)

    def test_the_host_must_be_the_local_server(self):
        self.assertEqual(self.request("GET", "", host="evil.example").status, 403)
        self.assertEqual(
            self.request("GET", "", host=f"evil.example:{self.port}").status, 403
        )
        self.assertEqual(self.request("GET", "", host="127.0.0.1:1").status, 403)
        self.assertEqual(self.request("GET", "", host=OMIT).status, 403)
        self.assertEqual(
            self.request("GET", "", host=f"localhost:{self.port}").status, 200
        )

    def test_a_request_from_another_site_is_refused(self):
        for origin in (
            "https://evil.example",
            "null",
            f"http://127.0.0.1:{self.port + 1}",
        ):
            refused = self.api(
                "POST",
                f"records/{self.candidate()}/pin",
                {},
                headers={"Origin": origin},
            )
            self.assertEqual(refused.status, 403, origin)
        cross = self.request(
            "GET", "api/projects", headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(cross.status, 403)
        same = self.request(
            "GET", "api/projects", headers={"Origin": f"http://127.0.0.1:{self.port}"}
        )
        self.assertEqual(same.status, 200)

    def test_responses_keep_the_token_private(self):
        page = self.request("GET", "")
        self.assertEqual(page.status, 200)
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn(b"<title>MemConstruct</title>", page.body)

    def test_the_server_binds_to_the_loopback_address(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertTrue(self.server.url().startswith(f"http://127.0.0.1:{self.port}/"))
        self.assertIn(self.server.token, self.server.url())

    def test_static_files(self):
        for name, kind in (
            ("app.js", "text/javascript"),
            ("theme.js", "text/javascript"),
            ("ui.css", "text/css"),
            ("index.html", "text/html"),
        ):
            reply = self.request("GET", name)
            self.assertEqual(reply.status, 200, name)
            self.assertTrue(reply.headers["content-type"].startswith(kind), name)
        self.assertEqual(self.request("GET", "missing.js").status, 404)
        self.assertEqual(self.request("GET", "../store.py").status, 404)
        moved = self.request("GET", self.server.token, token="")
        self.assertEqual(moved.status, 301)
        self.assertEqual(moved.headers["location"], f"/{self.server.token}/")

    # Projects.

    def test_projects_list_names_counts_and_older_stores(self):
        self.candidate()
        self.record("Ship in one box.", "s")
        older = self.repo("older")
        Store(older).start("t", "x")
        (store_folder(older) / PROJECT_FILE).unlink()
        reply = self.request("GET", "api/projects")
        self.assertEqual(reply.status, 200)
        projects = {p["digest"]: p for p in reply.json()}
        main = projects[self.digest]
        self.assertEqual(main["name"], "main")
        self.assertEqual(Path(main["root"]).resolve(), self.root.resolve())
        self.assertEqual(main["records"]["candidate"], 1)
        self.assertEqual(main["records"]["active"], 1)
        unnamed = projects[store_folder(older).name]
        self.assertIsNone(unnamed["name"])
        self.assertFalse(unnamed["available"])
        # A store without a record cannot open. Its repository is unknown.
        blocked = self.request(
            "GET", f"api/projects/{store_folder(older).name}/candidates"
        )
        self.assertEqual(blocked.status, 409)

    def test_an_unknown_project_is_not_found(self):
        self.assertEqual(
            self.request("GET", f"api/projects/{'0' * 64}/records").status, 404
        )
        self.assertEqual(
            self.request("GET", "api/projects/..%2F..%2Fetc/records").status, 404
        )
        self.assertEqual(self.request("GET", "api/projects/abc/records").status, 404)

    def test_catalog(self):
        reply = self.api("GET", "catalog").json()
        self.assertEqual([d["id"] for d in reply["domains"]], ["b", "r", "s"])
        self.assertIn("rule", reply["kinds"])
        self.assertTrue(reply["catalog"].endswith("domains.json"))

    # The review queue.

    def test_review_accepts_with_a_proof(self):
        memory = self.candidate(example="10.005 settles to 10.00.", kind="rule")
        listed = self.api("GET", "candidates").json()
        self.assertEqual([c["id"] for c in listed], [memory])
        self.assertEqual(listed[0]["proposed_example"], "10.005 settles to 10.00.")

        missing = self.api("POST", f"records/{memory}/verify", {"expect": "candidate"})
        self.assertEqual(missing.status, 400)
        blank = self.api("POST", f"records/{memory}/verify", {"proof": "  "})
        self.assertEqual(blank.status, 400)
        # A rule needs an example. The Store names the rule.
        no_example = self.api(
            "POST",
            f"records/{memory}/verify",
            {"proof": "Read it.", "expect": "candidate"},
        )
        self.assertEqual(no_example.status, 400)
        self.assertIn("example", no_example.json()["error"])

        accepted = self.api(
            "POST",
            f"records/{memory}/verify",
            {
                "proof": "Read refunds.py.",
                "example": "10.005 settles to 10.00.",
                "expect": "candidate",
            },
        )
        self.assertEqual(accepted.status, 200, accepted.body)
        self.assertEqual(accepted.json()["status"], "active")
        self.assertEqual(accepted.json()["example"], "10.005 settles to 10.00.")
        self.assertEqual(self.api("GET", "candidates").json(), [])

        # A second decision from another window finds the record active.
        again = self.api(
            "POST", f"records/{memory}/verify", {"proof": "x", "expect": "candidate"}
        )
        self.assertEqual(again.status, 400)
        self.assertIn("no longer candidate", again.json()["error"])

    def test_review_changes_domains_and_rejects(self):
        memory = self.candidate()
        changed = self.api(
            "POST",
            f"records/{memory}/scope",
            {"scopes": ["s", "b"], "expect": "candidate"},
        )
        self.assertEqual(changed.status, 200)
        self.assertEqual(json.loads(changed.json()["scopes"]), ["b", "s"])
        for bad in (
            {"scopes": ["nope"]},
            {"scopes": []},
            {"scopes": "s"},
            {"scopes": [1]},
        ):
            self.assertEqual(
                self.api("POST", f"records/{memory}/scope", bad).status, 400, bad
            )

        rejected = self.api("POST", f"records/{memory}/forget", {"expect": "candidate"})
        self.assertEqual(rejected.json()["status"], "forgotten")
        restored = self.api("POST", f"records/{memory}/restore", {})
        self.assertEqual(restored.json()["status"], "candidate")

    def test_body_validation(self):
        memory = self.candidate()
        path = f"api/projects/{self.digest}/records/{memory}/pin"
        self.assertEqual(self.request("POST", path, raw=b"{not json").status, 400)
        self.assertEqual(self.request("POST", path, raw=b"[1]").status, 400)
        self.assertEqual(self.request("POST", path, raw=b"\xff").status, 400)
        wrong_type = self.request(
            "POST", path, raw=b"{}", headers={"Content-Type": "text/plain"}
        )
        self.assertEqual(wrong_type.status, 415)
        big = self.request("POST", path, raw=b" " * 70_000)
        self.assertEqual(big.status, 413)
        replaces = self.api(
            "POST", f"records/{memory}/verify", {"proof": "p", "replaces": True}
        )
        self.assertEqual(replaces.status, 400)
        expect = self.api("POST", f"records/{memory}/pin", {"expect": "forgotten"})
        self.assertEqual(expect.status, 400)
        self.assertEqual(self.api("POST", "records/x/pin", {}).status, 404)
        self.assertEqual(self.api("POST", "records/99/pin", {}).status, 404)
        self.assertEqual(self.api("POST", f"records/{memory}/delete", {}).status, 404)
        self.assertEqual(self.api("GET", f"records/{memory}/pin").status, 404)

    # Checks.

    def test_a_proposed_check_runs_only_after_confirmation(self):
        memory = self.candidate(check=self.marking())
        preview = self.api("GET", f"records/{memory}/check?purpose=proposed")
        self.assertEqual(preview.status, 200)
        shown = preview.json()
        self.assertEqual(shown["command"], self.marking())
        self.assertEqual(Path(shown["cwd"]).resolve(), self.root.resolve())
        self.assertFalse(self.marker.exists(), "a preview runs nothing")

        refused = [
            {"purpose": "proposed", "command": shown["command"]},
            {
                "purpose": "proposed",
                "command": shown["command"],
                "confirmation": "guess",
            },
            {"purpose": "proposed", "command": shown["command"], "confirmation": None},
        ]
        for body in refused:
            reply = self.api("POST", f"records/{memory}/check", body)
            self.assertEqual(reply.status, 403, body)
        self.assertFalse(self.marker.exists())

        # The confirmation names one argument list. Another list does not run.
        other = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": PASS,
                "confirmation": shown["confirmation"],
            },
        )
        self.assertEqual(other.status, 409)
        self.assertFalse(self.marker.exists())

        # A confirmation is good for one run.
        fresh = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        body = {
            "purpose": "proposed",
            "command": fresh["command"],
            "confirmation": fresh["confirmation"],
        }
        ran = self.api("POST", f"records/{memory}/check", body)
        self.assertEqual(ran.status, 200, ran.body)
        result = ran.json()
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["verified"])
        self.assertEqual(result["record"]["status"], "active")
        self.assertEqual(result["record"]["saved_check"], self.marking())
        self.assertEqual(self.marker.read_text(), "x")
        self.assertEqual(self.s.stored_checks()[0]["command"], self.marking())
        self.assertIn("Exit code 0 from", self.s.inspect(memory)["proof"])

        replay = self.api("POST", f"records/{memory}/check", body)
        self.assertEqual(replay.status, 403)
        self.assertEqual(self.marker.read_text(), "x")

    def test_a_failed_check_shows_its_output_and_keeps_the_candidate(self):
        memory = self.candidate(check=FAIL)
        shown = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        result = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": FAIL,
                "confirmation": shown["confirmation"],
            },
        ).json()
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("boom", result["output"])
        self.assertFalse(result["verified"])
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")
        self.assertEqual(self.s.stored_checks(), [])

    def test_a_missing_program_reports_that_it_did_not_start(self):
        command = [str(self.base / "no-such-program")]
        memory = self.candidate(check=command)
        shown = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        result = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": command,
                "confirmation": shown["confirmation"],
            },
        ).json()
        self.assertIsNone(result["exit_code"])
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_a_confirmation_is_for_one_record_and_purpose(self):
        first = self.candidate("First claim.", check=self.marking())
        second = self.candidate("Second claim.", check=self.marking())
        shown = self.api("GET", f"records/{first}/check?purpose=proposed").json()
        reply = self.api(
            "POST",
            f"records/{second}/check",
            {
                "purpose": "proposed",
                "command": shown["command"],
                "confirmation": shown["confirmation"],
            },
        )
        self.assertEqual(reply.status, 403)
        self.assertFalse(self.marker.exists())

    def test_a_rule_needs_an_example_before_its_check_runs(self):
        memory = self.candidate(kind="rule", check=self.marking())
        shown = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        reply = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": shown["command"],
                "confirmation": shown["confirmation"],
            },
        )
        self.assertEqual(reply.status, 400)
        self.assertFalse(self.marker.exists())

        shown = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        ran = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": shown["command"],
                "confirmation": shown["confirmation"],
                "example": "Charge 10 gives refund 10.",
            },
        ).json()
        self.assertTrue(ran["verified"])
        self.assertEqual(ran["record"]["example"], "Charge 10 gives refund 10.")

    def test_check_preview_errors(self):
        plain = self.candidate("No check.")
        self.assertEqual(
            self.api("GET", f"records/{plain}/check?purpose=proposed").status, 404
        )
        self.assertEqual(self.api("GET", f"records/{plain}/check").status, 400)
        self.assertEqual(
            self.api("GET", f"records/{plain}/check?purpose=shell").status, 400
        )
        active = self.record("Ship in one box.", "s")
        self.assertEqual(
            self.api("GET", f"records/{active}/check?purpose=saved").status, 404
        )
        checked = self.candidate("Has a check.", check=PASS)
        self.assertEqual(
            self.api("GET", f"records/{checked}/check?purpose=saved").status, 409
        )

    def test_recheck_reports_drift_and_changes_nothing(self):
        memory = self.record("Ship in one box.", "s")
        self.s.save_check(memory, self.marking(code=4))
        shown = self.api("GET", f"records/{memory}/check?purpose=saved").json()
        self.assertEqual(shown["command"], self.marking(code=4))
        self.assertFalse(self.marker.exists())
        result = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "saved",
                "command": shown["command"],
                "confirmation": shown["confirmation"],
            },
        ).json()
        self.assertEqual(result["exit_code"], 4)
        self.assertFalse(result["verified"])
        self.assertEqual(result["current_revision"], "unborn")
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.s.inspect(memory)["status"], "active")
        # A proposed check of an active record does not run.
        self.assertEqual(
            self.api("GET", f"records/{memory}/check?purpose=proposed").status, 409
        )

    # The record table.

    def test_record_table_filters_and_details(self):
        rule = self.s.submit(
            "old",
            "Refund the full charge.",
            "Seen.",
            ["r"],
            "rule",
            "Charge 10 gives 10.",
        )["id"]
        self.s.edit(rule, "verify", "Owner confirmed.", example="Charge 10 gives 10.")
        ship = self.record("Ship in one box.", "s")
        gone = self.record("Bill monthly.", "b")
        self.s.edit(gone, "forget")
        waiting = self.candidate("Refunds need a ticket.")

        def ids(query: str = "") -> list[int]:
            reply = self.api("GET", "records" + query)
            self.assertEqual(reply.status, 200, reply.body)
            return [r["id"] for r in reply.json()]

        self.assertEqual(ids(), [rule, ship, gone, waiting])
        self.assertEqual(ids("?status=active"), [rule, ship])
        self.assertEqual(ids("?status=forgotten"), [gone])
        self.assertEqual(ids("?kind=rule"), [rule])
        self.assertEqual(ids("?domain=r"), [rule, waiting])
        self.assertEqual(ids("?q=OWNER"), [rule], "search reads the proof, any case")
        self.assertEqual(ids("?q=charge%2010"), [rule], "and the example")
        self.assertEqual(ids("?status=active&domain=s&q=box"), [ship])
        self.assertEqual(self.api("GET", "records?status=gone").status, 400)
        self.assertEqual(self.api("GET", "records?kind=essay").status, 400)
        self.assertEqual(self.api("GET", "records?q=" + "x" * 201).status, 400)

        detail = self.api("GET", f"records/{rule}").json()
        self.assertEqual(detail["proof"], "Owner confirmed.")
        self.assertEqual(detail["example"], "Charge 10 gives 10.")
        self.assertEqual(detail["deliveries"], 0)
        self.assertEqual(self.api("GET", "records/999").status, 404)

    def test_record_actions(self):
        old = self.record("Ship in two boxes.", "s")
        new = self.candidate("Ship in one box.")

        pinned = self.api("POST", f"records/{old}/pin", {}).json()
        self.assertEqual(pinned["pinned"], 1)
        self.assertEqual(
            self.api("POST", f"records/{old}/unpin", {}).json()["pinned"], 0
        )

        replaced = self.api(
            "POST", f"records/{new}/verify", {"proof": "Read the ADR.", "replaces": old}
        )
        self.assertEqual(replaced.status, 200, replaced.body)
        self.assertEqual(self.s.inspect(old)["status"], "superseded")
        self.assertEqual(self.s.inspect(old)["replaced_by"], new)

        forgotten = self.api("POST", f"records/{new}/forget", {}).json()
        self.assertEqual(forgotten["status"], "forgotten")
        self.assertEqual(self.api("POST", f"records/{new}/forget", {}).status, 400)
        restored = self.api("POST", f"records/{new}/restore", {}).json()
        self.assertEqual(restored["status"], "active")
        again = self.api("POST", f"records/{new}/verify", {"proof": "Checked again."})
        self.assertEqual(again.json()["proof"], "Checked again.")

    # Alias proposals.

    def test_alias_proposals_accept_and_reject_many(self):
        self.s.propose_aliases("old", "s", ["parcel post", "freight"])
        self.s.propose_aliases("old", "b", ["invoice run"])
        listed = self.api("GET", "aliases").json()
        self.assertEqual(
            [p["alias"] for p in listed], ["parcel post", "freight", "invoice run"]
        )
        ids = [p["id"] for p in listed]

        accepted = self.api("POST", "aliases/decide", {"ids": ids[:2], "accept": True})
        self.assertEqual(accepted.status, 200)
        self.assertEqual(
            [r["status"] for r in accepted.json()], ["accepted", "accepted"]
        )
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        shipping = next(d for d in catalog["domains"] if d["id"] == "s")
        self.assertEqual(shipping["aliases"], ["parcel post", "freight"])

        # A decided proposal is refused. The other decisions still apply.
        mixed = self.api(
            "POST", "aliases/decide", {"ids": [ids[0], ids[2]], "accept": False}
        )
        results = mixed.json()
        self.assertIn("error", results[0])
        self.assertEqual(results[1]["status"], "rejected")
        self.assertEqual(self.api("GET", "aliases").json(), [])

        for bad in (
            {"ids": [], "accept": True},
            {"ids": [1], "accept": "yes"},
            {"ids": ["1"], "accept": True},
            {"ids": [True], "accept": True},
            {"accept": True},
        ):
            self.assertEqual(self.api("POST", "aliases/decide", bad).status, 400, bad)
        unknown = self.api(
            "POST", "aliases/decide", {"ids": [99], "accept": True}
        ).json()
        self.assertIn("error", unknown[0])

    # Metrics and the benchmark report.

    def test_tasks_list_and_verdicts(self):
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        self.s.recall("new", "refund rounding again")

        tasks = self.api("GET", "tasks").json()
        self.assertEqual([t["id"] for t in tasks], ["new", "old"])
        first = tasks[0]
        self.assertEqual(
            (first["first_query"], first["lookups"], first["delivered"]),
            ("refund rounding", 2, [memory]),
        )
        self.assertIsNone(first["verdict"])
        self.assertEqual((tasks[1]["lookups"], tasks[1]["first_query"]), (0, None))

        def verdict(body):
            return self.api("POST", "tasks/outcome", body)

        reply = verdict({"task": "new", "verdict": "pass", "evidence": "Tests pass."})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(
            reply.json()["verdict"], {"success": True, "evidence": "Tests pass."}
        )
        changed = verdict({"task": "new", "verdict": "fail", "evidence": "A bug."})
        self.assertEqual(changed.json()["verdict"]["success"], False)
        self.assertEqual(self.s.report()["outcomes"]["failed"], 1)

        self.assertEqual(verdict({"task": "new", "verdict": "pass"}).status, 400)
        self.assertEqual(
            verdict({"task": "new", "verdict": "maybe", "evidence": "x"}).status, 400
        )
        self.assertEqual(
            verdict({"task": "nope", "verdict": "pass", "evidence": "x"}).status, 404
        )
        self.assertEqual(verdict({"verdict": "pass", "evidence": "x"}).status, 400)

    def test_task_list_hides_pasted_content_tags(self):
        self.s.recall(
            "new", '<pasted_content id="c303">Fix the refund\nexport.</pasted_content>'
        )
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual(task["first_query"], "Fix the refund\nexport.")

    def test_dismiss_and_restore_a_task(self):
        def dismiss(body):
            return self.api("POST", "tasks/dismiss", body)

        reply = dismiss({"task": "old", "dismissed": True})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertTrue(reply.json()["dismissed"])
        self.assertFalse(
            dismiss({"task": "old", "dismissed": False}).json()["dismissed"]
        )
        self.assertEqual(dismiss({"task": "old", "dismissed": "yes"}).status, 400)
        self.assertEqual(dismiss({"task": "nope", "dismissed": True}).status, 400)
        # Dismissal hides a task only. Its verdict data and lookups stay.
        self.s.recall("new", "refund rounding")
        dismiss({"task": "new", "dismissed": True})
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual((task["dismissed"], task["lookups"]), (True, 1))

    def test_judge_request_needs_a_one_time_confirmation(self):
        log, codex = self.base / "codex-log.json", self.base / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, log=str(log)))
        codex.chmod(0o700)
        self.s.recall("new", "Fix the refund export.")
        with patch.dict(os.environ, {"MEMORY_JUDGE_CODEX": str(codex)}):
            preview = self.api("GET", "tasks/judge?task=new").json()
            self.assertEqual(preview["command"][:2], [str(codex), "exec"])
            self.assertGreater(preview["prompt_chars"], 0)
            self.assertFalse(log.exists(), "The preview runs nothing.")

            wrong = {"task": "old", "confirmation": preview["confirmation"]}
            self.assertEqual(self.api("POST", "tasks/judge", wrong).status, 403)
            body = {"task": "new", "confirmation": preview["confirmation"]}
            # The wrong request used the confirmation, so it is gone.
            self.assertEqual(self.api("POST", "tasks/judge", body).status, 403)

            preview = self.api("GET", "tasks/judge?task=new").json()
            body = {"task": "new", "confirmation": preview["confirmation"]}
            reply = self.api("POST", "tasks/judge", body)
            self.assertEqual(reply.status, 200, reply.body)
            self.assertEqual(reply.json()["proposed_verdict"]["status"], "pending")
            self.assertEqual(self.api("POST", "tasks/judge", body).status, 403)
            self.assertEqual(self.api("GET", "tasks/judge?task=new").status, 400)

    def test_record_judge_request_needs_a_one_time_confirmation(self):
        log, codex = self.base / "codex-log.json", self.base / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, log=str(log)))
        codex.chmod(0o700)
        memory = self.s.submit("new", "A claim that waits.", "Seen in a test.")["id"]
        other = self.s.submit("new", "Another claim.", "Seen in a test.")["id"]
        answer = json.dumps({"decision": "accept", "evidence": "The test ran."})
        env = {"MEMORY_JUDGE_CODEX": str(codex), "FAKE_CODEX_ANSWER": answer}
        with patch.dict(os.environ, env):
            preview = self.api("GET", f"records/{memory}/judge").json()
            self.assertEqual(preview["command"][:2], [str(codex), "exec"])
            self.assertGreater(preview["prompt_chars"], 0)
            self.assertFalse(log.exists(), "The preview runs nothing.")

            # A confirmation of one record does not run the judge of another subject.
            body = {"confirmation": preview["confirmation"]}
            self.assertEqual(
                self.api("POST", f"records/{other}/judge", body).status, 403
            )
            self.assertEqual(
                self.api("POST", f"records/{memory}/judge", body).status, 403
            )
            preview = self.api("GET", f"records/{memory}/judge").json()
            task_body = {"task": "new", "confirmation": preview["confirmation"]}
            self.assertEqual(self.api("POST", "tasks/judge", task_body).status, 403)

            preview = self.api("GET", f"records/{memory}/judge").json()
            body = {"confirmation": preview["confirmation"]}
            reply = self.api("POST", f"records/{memory}/judge", body)
            self.assertEqual(reply.status, 200, reply.body)
            self.assertEqual(
                reply.json(), {"accept": True, "evidence": "The test ran."}
            )
            self.assertEqual(self.api("GET", f"records/{memory}/judge").status, 400)

        waiting = {c["id"]: c for c in self.api("GET", "candidates").json()}
        self.assertEqual(waiting[memory]["status"], "candidate")
        self.assertTrue(waiting[memory]["proposed_review"]["accept"])
        self.assertIsNone(waiting[other]["proposed_review"])

    def test_a_chat_only_task_is_dismissed_until_restored(self):
        self.s.record_stop("old", False)
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "old")
        self.assertEqual((task["chat_only"], task["dismissed"]), (True, True))
        reply = self.api("POST", "tasks/dismiss", {"task": "old", "dismissed": False})
        self.assertEqual(
            (reply.json()["chat_only"], reply.json()["dismissed"]), (True, False)
        )
        reply = self.api("POST", "tasks/dismiss", {"task": "old", "dismissed": True})
        self.assertTrue(reply.json()["dismissed"])
        self.s.record_stop("nope", False)  # An unknown task is ignored.

    def test_the_badge_skips_proposals_of_dismissed_tasks(self):
        def pending() -> int:
            return self.request("GET", "api/projects").json()[0]["pending_verdicts"]

        self.s.propose_outcome("new", True, "Tests pass.")
        self.s.propose_outcome("old", True, "Tests pass.")
        self.assertEqual(pending(), 2)
        self.s.dismiss_task("old", True)
        self.assertEqual(pending(), 1)
        self.s.record_stop("new", False)  # A chat-only task is dismissed.
        self.assertEqual(pending(), 0)
        self.s.dismiss_task("new", False)  # A restored task counts again.
        self.assertEqual(pending(), 1)

        # An older store has no dismissal tables and counts each proposal.
        with sqlite3.connect(self.s.folder / STORE_FILE) as db:
            db.executescript(
                "DROP TABLE dismissed_tasks; DROP TABLE restored_tasks;"
                " DROP TABLE task_stops;"
            )
        self.assertEqual(pending(), 2)

    def test_proposed_verdict_review(self):
        self.s.propose_outcome("new", True, "Tests pass.", ["make", "test"])
        projects = self.request("GET", "api/projects").json()
        self.assertEqual(projects[0]["pending_verdicts"], 1)

        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual(
            task["proposed_verdict"],
            {
                "success": True,
                "evidence": "Tests pass.",
                "check": ["make", "test"],
                "status": "pending",
            },
        )
        self.assertIsNone(task["verdict"])

        def decide(body):
            return self.api("POST", "tasks/verdict-decision", body)

        self.assertEqual(decide({"task": "new", "decision": "maybe"}).status, 400)
        self.assertEqual(decide({"task": "new", "decision": "change"}).status, 400)
        reply = decide({"task": "new", "decision": "change", "evidence": "It fails."})
        self.assertEqual(reply.status, 200, reply.body)
        task = reply.json()
        self.assertEqual(task["verdict"], {"success": False, "evidence": "It fails."})
        self.assertEqual(task["proposed_verdict"]["status"], "changed")
        self.assertEqual(decide({"task": "new", "decision": "confirm"}).status, 400)

    def test_metrics(self):
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        self.s.outcome("new", True, "Tests passed.")
        reply = self.api("GET", "metrics")
        self.assertEqual(reply.status, 200)
        data = reply.json()
        self.assertEqual(data["report"]["tasks"]["total"], 2)
        self.assertEqual(data["report"]["outcomes"]["judged"], 1)
        self.assertEqual(data["report"]["reminders"], {"sent": 0, "with_submission": 0})
        self.assertIn("hook_misses", data["report"]["retrieval"])
        self.assertEqual(data["report"], self.s.report())
        self.assertEqual(data["stats"], self.s.utility())
        row = next(s for s in data["stats"] if s["id"] == memory)
        self.assertEqual((row["tasks"], row["passed"], row["pass_rate"]), (1, 1, 1.0))
        self.assertTrue(data["benchmark_report"])

    def test_benchmark_report_runs_in_a_sandbox(self):
        reply = self.request("GET", "benchmark-report")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body, b"<h1>Benchmark</h1>")
        self.assertTrue(reply.headers["content-security-policy"].startswith("sandbox"))
        self.server.benchmark_report = None
        self.assertEqual(self.request("GET", "benchmark-report").status, 404)

    def test_repository_settings_apply_only_while_the_store_is_open(self):
        settings = self.s.folder / "settings.json"
        other = self.root / "other-domains.json"
        other.write_text(
            json.dumps({"version": 1, "domains": [{"id": "x", "name": "X"}]})
        )
        settings.write_text(
            json.dumps(
                {
                    "version": 1,
                    "profile": "default",
                    "settings": {"MEMORY_CATALOG": str(other)},
                }
            )
        )
        with patch.dict(os.environ):
            os.environ.pop("MEMORY_CATALOG", None)
            reply = self.api("GET", "catalog").json()
            self.assertEqual([d["id"] for d in reply["domains"]], ["x"])
            self.assertNotIn("MEMORY_CATALOG", os.environ)


class CommandTests(ProjectFixture):
    def test_memc_ui_prints_an_address_that_serves_the_page(self):
        process = subprocess.Popen(
            [sys.executable, "-m", "mem_construct.cli", "--project", str(self.root)]
            + ["ui", "--no-browser"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Cleanups run in reverse order: stop the server, wait, then close the pipes.
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        assert process.stdout is not None
        line = process.stdout.readline()
        self.assertIn("http://127.0.0.1:", line)
        url = line.split()[-1]
        # The address opens the review queue of the current repository.
        self.assertTrue(url.endswith(f"#/{self.s.folder.name}/review"), url)
        host, _, path = url.removeprefix("http://").partition("/")
        port = int(host.rpartition(":")[2])
        target = "/" + path.partition("#")[0]
        request = f"GET {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
        with socket.create_connection(("127.0.0.1", port), timeout=30) as sock:
            sock.sendall(request.encode())
            reply = b""
            while chunk := sock.recv(65536):
                reply += chunk
        self.assertEqual(Response(reply).status, 200)
        self.assertIn(b"<title>MemConstruct</title>", reply)

    def test_memc_ui_refuses_a_missing_report(self):
        run = subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", "ui", "--no-browser"]
            + ["--benchmark-report", str(self.base / "none.html")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 2)
        self.assertIn("does not exist", run.stderr)
