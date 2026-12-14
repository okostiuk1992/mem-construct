"""The project record of a store, and the HTTP handlers of memc ui, through raw requests."""

import json
import os
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from test_judge import FAKE_CODEX
from test_store import ProjectFixture

from mem_construct.agents.application.suggest_task_domains import (
    CATALOG_PROMPT_MAX_CHARS,
)
from mem_construct.agents.infrastructure.install import install_repository
from mem_construct.agents.infrastructure.judge import EVIDENCE_MAX_CHARS
from mem_construct.classification.domain.catalog import DOMAIN_FIELD_LIMITS
from mem_construct.workspace.infrastructure.project import (
    PROJECT_FILE,
    read_project,
    store_folder,
)
from mem_construct.memory.application.store import SAVED_QUERY_MAX_CHARS, Store
from mem_construct.ui.infrastructure.projects import describe_project, list_projects
from mem_construct.ui.interface import server as server_module
from mem_construct.ui.interface.server import UIServer, stop_at_end_of_stdin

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
        self.assertEqual(listed["fresh"]["changed"], 0)

    def test_a_write_moves_the_last_change(self) -> None:
        folder = self.s.folder
        before = describe_project(folder)["changed"]
        self.assertGreater(before, 0)
        old = before - 100
        for path in folder.glob("store.sqlite3*"):
            os.utime(path, (old, old))
        self.assertEqual(describe_project(folder)["changed"], old)
        self.s.start("later", "refund")
        self.assertGreater(describe_project(folder)["changed"], old)

    def test_an_empty_wal_file_is_not_a_change(self) -> None:
        folder = self.s.folder
        self.s.close()
        wal = folder / "store.sqlite3-wal"
        wal.unlink(missing_ok=True)
        before = describe_project(folder)["changed"]
        wal.touch()
        os.utime(wal, (before + 100, before + 100))
        self.assertEqual(describe_project(folder)["changed"], before)

    def test_a_wal_file_that_disappears_is_not_an_error(self) -> None:
        real_stat = Path.stat

        def vanished(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            if path.name.endswith("-wal"):
                raise FileNotFoundError(path)
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", vanished):
            self.assertGreater(describe_project(self.s.folder)["changed"], 0)

    def test_an_unreadable_wal_file_is_a_problem_of_its_project(self) -> None:
        real_stat = Path.stat

        def refused(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            if path.name.endswith("-wal"):
                raise PermissionError(path)
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", refused):
            project = describe_project(self.s.folder)
        self.assertIn("Cannot read the store files", project["problem"])
        self.assertEqual(project["changed"], 0)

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

    def refund_summary(self) -> dict[str, object]:
        return {
            "title": "Fix the refund export",
            "goal": "Export each refund once.",
            "current_state": "Committed and pushed.",
            "decisions": [],
            "changes": ["Deduplicate refund rows."],
            "validation": [],
            "remaining": [],
        }

    def test_save_and_clear_user_note_without_changing_proof(self) -> None:
        mid = self.candidate()
        version = self.s.inspect(mid)["record_version"]
        path = f"records/{mid}/note"
        body = {"record_version": version, "previous": "", "note": "Check the date."}
        for invalid in (
            {"note": True},
            {"note": "x" * 241},
            {"note": "a\x00b"},
            {"previous": None},
            {"record_version": ""},
        ):
            self.assertEqual(self.api("POST", path, {**body, **invalid}).status, 400)
        self.assertEqual(
            self.api("POST", path, body).json(), {"user_note": body["note"]}
        )
        self.assertEqual(
            self.api("GET", "candidates").json()[0]["user_note"], body["note"]
        )
        self.assertEqual(self.api("POST", path, {**body, "note": ""}).status, 400)
        self.assertEqual(self.s.inspect(mid)["record_version"], version)
        active = self.s.edit(mid, "verify", "Read the test.")
        self.assertEqual(
            self.api(
                "POST", path, {**body, "previous": body["note"], "note": ""}
            ).status,
            400,
        )
        updated = {
            "previous": body["note"],
            "note": "",
            "record_version": active["record_version"],
        }
        self.assertEqual(self.api("POST", path, updated).status, 200)
        saved = self.api("GET", f"records/{mid}").json()
        self.assertIsNone(saved["user_note"])
        self.assertEqual(saved["proof"], "Read the test.")

    def test_summary_draft_apply_and_discard(self) -> None:
        summary = self.refund_summary()

        def decide(action: str, started: object, **extra: object) -> Response:
            body = {"task": "old", "action": action, "started": started, **extra}
            return self.api("POST", "tasks/summary/draft", body)

        self.s.confirm_task_domains("old", ["s"])
        run = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", run, summary, 0, None, [])
        listed = next(t for t in self.api("GET", "tasks").json() if t["id"] == "old")
        self.assertEqual(listed["summary_draft"]["proposal"], summary)
        self.assertFalse(listed["summary_draft"]["stale"])

        applied = decide("apply", listed["summary_draft"]["started"])
        self.assertEqual(applied.status, 200)
        self.assertEqual(
            applied.json()["summary"]["current_state"], "Committed and pushed."
        )
        self.assertIsNone(applied.json()["summary_draft"])
        self.assertEqual(applied.json()["confirmed_domains"], ["s"])

        run = self.s.claim_summary_draft("old")
        suggestions = [
            {"id": "r", "reason": "Refunds changed."},
            {"id": "missing", "reason": "The catalog changed."},
        ]
        revised = {**summary, "goal": "Check the export."}
        self.s.save_summary_draft("old", run, revised, 1, None, suggestions)
        for invalid in ("r", ["s"], ["missing"]):
            self.assertEqual(decide("apply", run, scopes=invalid).status, 400)
            self.assertEqual(self.s.task_summary("old")["revision"], 1)
            self.assertIsNotNone(self.s.summary_draft("old"))
        saved = decide("apply", run, scopes=["r"]).json()
        self.assertEqual(saved["confirmed_domains"], ["r"])
        self.assertEqual(saved["summary"]["revision"], 2)
        self.assertIsNone(saved["summary_draft"])
        self.assertEqual(decide("apply", run, scopes=["r"]).status, 400)

        run = self.s.claim_summary_draft("old")
        self.assertIsNone(decide("discard", run).json()["summary_draft"])
        self.assertEqual(decide("keep", run).status, 400)
        self.assertEqual(decide("apply", None).status, 400)
        self.assertEqual(decide("apply", run).status, 400)

        # Another summary save makes a ready draft stale. Apply refuses it.
        run = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", run, summary, 2, None, [])
        self.s.update_task_summary("old", {**summary, "goal": "Export refunds."}, None)
        listed = next(t for t in self.api("GET", "tasks").json() if t["id"] == "old")
        self.assertTrue(listed["summary_draft"]["stale"])
        refused = decide("apply", run)
        self.assertEqual(refused.json()["recover"], "regenerate")
        self.assertTrue(self.s.summary_draft("old")["stale"])

    def test_task_domain_editing_preserves_lookup(self) -> None:
        self.s.start("later-label", "Fix APS-504.")
        lookup = self.s.recall("later-label", "Fix APS-504.", "initial")
        self.s.recall("later-label", "Improve shipping.", "later")
        relabeled = next(
            task for task in self.s.task_list() if task["id"] == "later-label"
        )
        self.assertEqual(relabeled["scopes"], ["s"])
        self.assertEqual(relabeled["original_lookup_domains"], lookup["scopes"])

        self.s.recall("old", "Refund", "initial")
        before = next(task for task in self.s.task_list() if task["id"] == "old")
        self.assertIsNone(before["confirmed_domains"])
        with patch(
            "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        ) as codex:
            codex.return_value = json.dumps(
                {
                    "suggestions": [
                        {"id": "r", "reason": "The task concerns refunds."},
                        {
                            "id": "missing",
                            "reason": "The catalog does not contain this ID.",
                        },
                    ]
                }
            )
            suggested = self.api("POST", "tasks/domains/suggest", {"task": "old"})
        self.assertEqual(suggested.status, 200)
        self.assertEqual(
            suggested.json(),
            {
                "suggestions": [
                    {"id": "r", "reason": "The task concerns refunds."},
                ]
            },
        )
        self.assertIn("First query:", codex.call_args.args[1])
        self.assertIn("Project catalog:", codex.call_args.args[1])
        self.assertIsNone(
            next(task for task in self.s.task_list() if task["id"] == "old")[
                "confirmed_domains"
            ]
        )

        created = self.api(
            "POST", "catalog/domains", {"id": "inventory", "name": "Inventory"}
        )
        self.assertEqual(created.status, 201)
        self.assertEqual(
            self.api(
                "POST", "catalog/domains", {"id": "inventory", "name": "Different"}
            ).status,
            400,
        )
        self.assertEqual(
            self.api(
                "POST", "tasks/domains", {"task": "old", "scopes": ["missing"]}
            ).status,
            400,
        )
        saved = self.api(
            "POST", "tasks/domains", {"task": "old", "scopes": ["r", "inventory"]}
        )
        self.assertEqual(saved.json(), {"confirmed_domains": ["r", "inventory"]})
        tasks = self.api("GET", "tasks?visibility=all").json()
        updated = next(task for task in tasks if task["id"] == "old")
        self.assertEqual(updated["confirmed_domains"], ["r", "inventory"])
        for field in ("scopes", "scope_source", "original_lookup_domains"):
            self.assertEqual(updated[field], before[field])
        self.assertIsNone(
            next(task for task in tasks if task["id"] == "new")["confirmed_domains"]
        )
        cleared = self.api("POST", "tasks/domains", {"task": "old", "scopes": []})
        self.assertEqual(cleared.json(), {"confirmed_domains": []})

    def test_revalidation_keeps_differences_and_failures_until_a_decision(self) -> None:
        def review(task: str) -> dict | None:
            tasks = self.api("GET", "tasks?visibility=all").json()
            return next(item for item in tasks if item["id"] == task)["domain_review"]

        def revalidate(task: str, answer: object) -> dict:
            target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
            with patch(target) as codex:
                if isinstance(answer, Exception):
                    codex.side_effect = answer
                else:
                    codex.return_value = json.dumps({"suggestions": answer})
                reply = self.api("POST", "tasks/domains/revalidate", {"task": task})
            self.assertEqual(reply.status, 200)
            return reply.json()["review"]

        billing = [{"id": "b", "reason": "The task concerns billing."}]
        self.api("POST", "tasks/domains", {"task": "old", "scopes": ["r"]})
        self.assertEqual(revalidate("old", billing)["status"], "differs")
        self.assertEqual(
            (review("old")["status"], review("old")["suggestions"]),
            ("differs", billing),
        )
        # Saving domains is the decision, so the review goes.
        self.api("POST", "tasks/domains", {"task": "old", "scopes": ["r"]})
        self.assertIsNone(review("old"))

        failed = revalidate("new", RuntimeError("Codex exited with status 3."))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(review("new")["error"], "Codex exited with status 3.")
        self.api("POST", "tasks/domains/review/dismiss", {"task": "new"})
        self.assertIsNone(review("new"))

        # Codex agrees with confirmed domains of an older catalog: they are confirmed again.
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        changed = self.api("GET", "tasks?visibility=all").json()
        self.assertTrue(
            next(t for t in changed if t["id"] == "old")["domains_catalog_changed"]
        )
        refunds = [{"id": "r", "reason": "Refunds."}]
        self.assertEqual(revalidate("old", refunds)["status"], "agrees")
        tasks = self.api("GET", "tasks?visibility=all").json()
        old = next(t for t in tasks if t["id"] == "old")
        self.assertIsNone(old["domain_review"])
        self.assertFalse(old["domains_catalog_changed"])

        # A review of an older catalog is left out.
        revalidate("old", billing)
        self.assertEqual(review("old")["status"], "differs")
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        self.assertIsNone(review("old"))
        self.assertEqual(
            self.api("POST", "tasks/domains/revalidate", {"task": "missing"}).status,
            400,
        )

    def test_a_catalog_edit_marks_confirmed_domains_as_changed(self) -> None:
        def changed() -> dict[str, bool]:
            return {
                task["id"]: task["domains_catalog_changed"]
                for task in self.api("GET", "tasks?visibility=all").json()
            }

        self.assertEqual(changed(), {"old": False, "new": False})
        self.api("POST", "tasks/domains", {"task": "old", "scopes": ["r"]})
        self.assertEqual(changed(), {"old": False, "new": False})
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.assertEqual(changed(), {"old": True, "new": False})
        self.api("POST", "tasks/domains", {"task": "old", "scopes": ["r"]})
        self.assertEqual(changed(), {"old": False, "new": False})
        # An older store has no catalog version for its confirmed domains.
        with self.s.db:
            self.s.db.execute("UPDATE task_domains SET catalog_version=NULL")
        self.assertEqual(changed(), {"old": True, "new": False})

    def test_task_domain_suggestions_omit_other_turns_of_the_source_chat(self) -> None:
        self.s.recall("old", "Refund export", "reviewed-turn")
        transcript = self.base / "source.jsonl"
        transcript.write_text(
            '{"type":"user","message":{"content":"Unrelated later shipping task"}}\n'
        )
        self.s.record_host_turn("old", "source", "reviewed-turn", str(transcript))
        with self.s.db:
            turn = self.s.db.execute("SELECT rowid FROM host_turns").fetchone()[0]
            self.s.db.execute(
                "INSERT INTO change_reviews VALUES ('new','old','tree',?,NULL)", (turn,)
            )
        with patch(
            "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
            return_value='{"suggestions":[]}',
        ) as codex:
            source = self.api("POST", "tasks/domains/suggest", {"task": "old"})
            self.assertEqual(source.status, 200)
            self.assertIn("Unrelated later shipping task", codex.call_args.args[1])
            response = self.api("POST", "tasks/domains/suggest", {"task": "new"})
        self.assertEqual(response.status, 200)
        prompt = codex.call_args.args[1]
        self.assertIn("Refund export", prompt)
        self.assertIn("Transcript:\n(none)", prompt)

    def test_domain_drafts_use_item_evidence_and_require_separate_creation(
        self,
    ) -> None:
        self.s.recall("old", "Keep refund export audit entries.", "lookup")
        record = self.candidate("Keep an audit entry for each refund export.")
        path = "catalog/domains/propose"
        draft = {
            "id": "audit-exports",
            "name": "Audit exports",
            "description": "Evidence for exported audit entries.",
            "reason": "Refund export audit history extends the existing refund domain.",
        }
        original = self.s.catalog_path().read_bytes()
        with patch(
            "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
            return_value=json.dumps({"draft": draft}),
        ) as codex:
            for item, evidence in (
                ({"task": "old"}, "Keep refund export audit entries."),
                ({"record": record}, "Keep an audit entry for each refund export."),
            ):
                response = self.api("POST", path, item)
                self.assertEqual(response.status, 200, response.body)
                self.assertEqual(response.json(), {"draft": draft})
                self.assertIn(evidence, codex.call_args.args[1])
        self.assertEqual(self.s.catalog_path().read_bytes(), original)
        self.assertEqual(
            self.api("POST", path, {"task": "old", "record": record}).status, 400
        )
        edited = {key: draft[key] for key in ("id", "name", "description")}
        edited["description"] = "Reviewed description."
        self.assertEqual(self.api("POST", "catalog/domains", edited).json(), edited)
        catalog = json.loads(self.s.catalog_path().read_text())
        self.assertIn(edited, catalog["domains"])
        legacy = {"id": edited["id"], "name": edited["name"]}
        self.assertEqual(self.api("POST", "catalog/domains", legacy).json(), legacy)
        self.assertEqual(
            self.api("POST", "catalog/domains", {**legacy, "description": ""}).status,
            400,
        )
        self.assertEqual(json.loads(self.s.inspect(record)["scopes"]), ["r"])
        task = next(task for task in self.s.task_list() if task["id"] == "old")
        self.assertIsNone(task["confirmed_domains"])

    def test_domain_suggestions_only_use_background_domains_as_a_fallback(self) -> None:
        memory = self.candidate()
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        for domain in catalog["domains"]:
            if domain["id"] == "s":
                domain["background"] = True
        path.write_text(json.dumps(catalog))
        background = {"id": "s", "reason": "The feature runs in this layer."}
        feature = {"id": "r", "reason": "The change affects refunds."}
        mixed = [background, feature]
        with self.summary_domains(mixed) as agent:
            task = self.api("POST", "tasks/domains/suggest", {"task": "old"}).json()
            self.assertEqual(task["suggestions"], [feature])
            self.assertIn('"background":true', agent.call_args.args[1])
            review = self.api(
                "POST", f"records/{memory}/domains/revalidate", {}
            ).json()["review"]
            self.assertEqual(review["suggestions"], [feature])
            self.assertIn('"background":true', agent.call_args.args[1])
            preview = self.api("POST", "tasks/summary/preview", {"task": "new"}).json()
            with patch(
                "mem_construct.ui.interface.handler.run_summary_generation",
                return_value=self.summary_proposal(),
            ):
                generated = self.api(
                    "POST",
                    "tasks/summary/generate",
                    {"task": "new", "token": preview["token"]},
                ).json()
            self.assertEqual(generated["domain_suggestions"], [feature])
        with self.summary_domains(
            [background, {"id": "missing", "reason": "Invalid ID."}]
        ):
            task = self.api("POST", "tasks/domains/suggest", {"task": "old"}).json()
            self.assertEqual(task["suggestions"], [background])

    def test_domain_skew_uses_catalog_matches_and_waits_for_approval(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        catalog["domains"].append({"id": "app", "name": "App", "background": True})
        catalog["shared_modules"] = ["helpers"]
        path.write_text(json.dumps(catalog))
        original = path.read_bytes()
        self.s.record_host_turn("old", "session", "turn", None)
        self.s.recall("old", "Private prompt about shipping and billing.", "turn")
        memory = self.record("Private claim about shipping and refunds.", "s")
        self.candidate("App shipping and billing.")
        self.candidate("App shipping.")
        self.candidate("Refunds only.")
        self.candidate("No match. @domain(removed)")
        archived = self.candidate("Shipping and billing in the past.")
        self.s.edit(archived, "forget")

        suggestion = {"id": "s", "reason": "Shipping spans multiple features."}
        replies = [suggestion, suggestion]
        for key in ("removed", "app", "r", "project", "unknown"):
            replies.append({"id": key, "reason": "Invalid suggestion."})
        with self.summary_domains(replies) as agent:
            response = self.api("POST", "catalog/domains/analyze", {})
        self.assertEqual(response.status, 200, response.body)
        report = response.json()
        self.assertEqual(report["labeled"], 5)
        self.assertEqual(len(report["suggestions"]), 1)
        proposed = report["suggestions"][0]
        impact = proposed.pop("impact")
        self.assertEqual(
            proposed, {**suggestion, "name": "Shipping", "matched": 4, "shared": 3}
        )
        self.assertEqual(impact["tasks"], 1)
        self.assertEqual(impact["current"]["average_domains"], 2)
        self.assertEqual(impact["background"]["average_domains"], 1)
        prompt = agent.call_args.args[1]
        self.assertNotIn("Private", prompt)
        counts = json.loads(prompt.split("Candidate counts:\n")[1])
        self.assertEqual(counts["s"], {"matched": 4, "shared": 3, "partners": 2})
        self.assertEqual(path.read_bytes(), original)

        approval = {"id": "s", "version": report["version"]}
        for _ in range(2):
            self.assertEqual(
                self.api("POST", "catalog/domains/background", approval).status, 200
            )
        catalog["domains"][2]["background"] = True
        self.assertEqual(json.loads(path.read_text()), catalog)
        self.assertEqual(json.loads(self.s.inspect(memory)["scopes"]), ["s"])
        for text, expected in (("Shipping and billing", ["b"]), ("Shipping", ["s"])):
            preview = self.api("POST", "recall-preview", {"prompt": text}).json()
            self.assertEqual(preview["scopes"], expected)
        with self.summary_domains() as agent:
            response = self.api("POST", "catalog/domains/analyze", {})
            self.assertEqual(response.json()["suggestions"], [])
            agent.assert_not_called()

    def test_domain_health_rejects_lookup_during_format(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        original = path.read_bytes()
        report = self.api("POST", "catalog/domains/health", {}).json()

        def lookup(root: Path, path: Path, text: str, command: str) -> str:
            other = type(self.s)(root)
            try:
                other.record_host_turn("old", "session", "turn", None)
                other.recall("old", "Shipping and billing", "turn")
            finally:
                other.close()
            return text

        with patch(
            "mem_construct.memory.application.store_catalog.format_catalog", lookup
        ):
            response = self.api(
                "POST",
                "catalog/domains/priorities",
                {
                    "version": report["version"],
                    "sample": report["sample"],
                    "changes": {"s": True},
                    "operation": "apply",
                },
            )
        self.assertEqual(response.status, 400, response.body)
        self.assertEqual(path.read_bytes(), original)

    def test_domain_health_rejects_a_changed_judge_before_sending(self) -> None:
        self.addCleanup(self.s.close)
        with self.summary_domains() as agent:
            response = self.api(
                "POST", "catalog/domains/analyze", {"recent": 10, "agent": "Claude"}
            )
            agent.assert_not_called()
        self.assertEqual(response.status, 400)

    def test_domain_health_includes_large_inactive_catalog(self) -> None:
        self.addCleanup(self.s.close)
        domains = [{"id": f"d{i}", "name": f"Area {i}"} for i in range(450)]
        path = self.s.catalog_path()
        path.write_text(
            json.dumps({**json.loads(path.read_text()), "domains": domains})
        )
        with self.summary_domains() as agent:
            response = self.api("POST", "catalog/domains/analyze", {"recent": 10})
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(len(response.json()["usage"]), len(domains))
        self.assertIn('"d449"', agent.call_args.args[1])

    def test_domain_health_checks_hidden_parent_independently(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        catalog["domains"].extend(
            [
                {"id": "account", "name": "Account", "background": True},
                {
                    "id": "settings",
                    "name": "Account settings",
                    "parent": "account",
                    "background": True,
                },
            ]
        )
        path.write_text(json.dumps(catalog))
        prompt = "Account settings and billing"
        self.s.start("parent", prompt)
        self.s.record_host_turn("parent", "parent", "turn", None)
        self.s.recall("parent", prompt, "turn")
        # A separate lookup explicitly requests the background child.
        self.s.nodes = {node["id"]: node for node in catalog["domains"]}
        self.s.start("child", "@domain(settings)")
        self.s.record_host_turn("child", "child", "child-turn", None)
        self.s.recall("child", "@domain(settings)", "child-turn")
        with self.summary_domains():
            response = self.api("POST", "catalog/domains/analyze", {"recent": 10})
        self.assertEqual(response.status, 200, response.body)
        usage = response.json()["usage"]
        self.assertEqual(usage["account"]["hidden"], 1)
        self.assertTrue(usage["settings"]["last_lookup"])
        self.assertIsNone(usage["account"]["last_lookup"])

    def test_domain_health_uses_real_lookups_and_previews_priorities_together(
        self,
    ) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        catalog["domains"].extend(
            [
                {"id": "app", "name": "App", "background": True},
                {"id": "export", "name": "Export", "aliases": ["shipping export"]},
            ]
        )
        path.write_text(json.dumps(catalog))
        memory = self.record("Billing and shipping use cents.", "s")
        for index in range(11):
            task = f"example-{index}"
            prompt = "Private shipping and billing in the app."
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, "turn", None)
            self.s.recall(task, prompt, "turn")
        original = path.read_bytes()
        actions = {
            "s": "background",
            "app": "foreground",
            "b": "split",
            "export": "aliases",
            "r": "keep",
        }
        replies = [
            {"id": key, "action": action, "reason": "Review the evidence."}
            for key, action in actions.items()
        ]
        with self.summary_domains(replies) as agent:
            local = self.api("POST", "catalog/domains/health", {"recent": 10}).json()
            agent.assert_not_called()
            self.assertNotIn("Private", json.dumps(local))
            self.assertEqual(local["tasks"], 10)
            response = self.api("POST", "catalog/domains/analyze", {"recent": 10})
        self.assertEqual(response.status, 200, response.body)
        report = response.json()
        for key in ("agent", "sample", "version", "usage"):
            self.assertEqual(local[key], report[key])
        self.assertEqual(
            report["version"], self.api("GET", "catalog").json()["version"]
        )
        self.assertNotIn("Private", agent.call_args.args[1])
        self.assertNotIn("example-", agent.call_args.args[1])
        self.assertEqual(report["usage"]["app"]["hidden"], 10)
        self.assertEqual(report["usage"]["s"]["hits"], 10)
        self.assertEqual(report["usage"]["s"]["active"], 1)
        self.assertEqual(
            report["suggestions"][0]["overlap_confidence"]["level"], "High"
        )
        self.assertTrue(report["usage"]["export"]["overlaps"])
        self.assertEqual(
            {row["id"]: row["action"] for row in report["suggestions"]}, actions
        )
        self.assertEqual(
            report["suggestions"][1]["impact"]["background"]["matching_tasks"], 10
        )

        route = "catalog/domains/priorities"
        request = {
            "recent": 10,
            "version": report["version"],
            "sample": report["sample"],
            "agent": report["agent"],
            "operation": "preview",
            "changes": {"s": True, "app": False},
        }
        impact = self.api("POST", route, request).json()["impact"]
        self.assertEqual(impact["changed"], 10)
        example = impact["examples"][0]
        self.assertEqual(example["task"], "example-10")
        self.assertEqual(example["current"], ["b", "s"])
        self.assertEqual(example["proposed"], ["app", "b"])
        self.assertIn(memory, example["delivered"])
        self.assertEqual(
            self.api("POST", route, {**request, "sample": "old"}).status, 400
        )
        request["operation"] = "apply"
        for invalid in (
            {"agent": "Claude"},
            {"sample": "old"},
            {"recent": 3},
            {"changes": {"s": 1}},
            {"changes": {"s": True, "missing": False}},
            {"version": "old"},
        ):
            self.assertEqual(
                self.api("POST", route, {**request, **invalid}).status, 400
            )
        self.assertEqual(path.read_bytes(), original)
        for _ in range(2):
            self.assertEqual(self.api("POST", route, request).status, 200)
        updated = self.api("GET", "catalog").json()["domains"]
        self.assertEqual([row["id"] for row in updated if row["background"]], ["s"])

    def test_domain_skew_replays_each_change_independently(self) -> None:
        self.addCleanup(self.s.close)
        original = self.s.catalog_path().read_bytes()
        self.s.create_domain("removed", "Legacy")
        prompts = [
            "Shipping and billing.",
            "Billing and shipping again.",
            "Shipping alone.",
            "Shipping work in refund.py.",
            "@domain(s) Shipping and billing.",
            "Unrelated work.",
            "@domain(removed) Old work.",
            "Shipping and billing. " + "x" * SAVED_QUERY_MAX_CHARS + " @domain(s)",
        ]
        for index, prompt in enumerate(prompts):
            task = f"task-{index}"
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, "turn", None)
            self.s.recall(task, prompt, "turn")
        self.s.catalog_path().write_bytes(original)
        history = self.s.trace_tables()
        suggestions = [
            {"id": key, "reason": "This domain often matches other features."}
            for key in ("s", "b")
        ]
        with self.summary_domains(suggestions) as agent:
            response = self.api("POST", "catalog/domains/analyze", {})
        self.assertEqual(response.status, 200, response.body)
        agent.assert_called_once()
        self.assertNotIn("refund.py", agent.call_args.args[1])
        self.assertNotIn("refund.py", response.body.decode())
        shipping, billing = response.json()["suggestions"]
        impact = shipping["impact"]
        self.assertEqual(impact["tasks"], 6)
        self.assertEqual(impact["skipped"], 2)
        self.assertEqual(impact["changed"], 3)
        self.assertEqual(impact["lost"], 0)
        self.assertEqual(impact["current"]["matching_tasks"], 5)
        self.assertEqual(impact["current"]["average_domains"], 7 / 6)
        self.assertEqual(impact["background"]["matching_tasks"], 2)
        self.assertEqual(impact["background"]["average_domains"], 5 / 6)
        self.assertEqual(impact["background"]["unmatched_tasks"], 1)
        self.assertEqual(billing["impact"]["current"]["matching_tasks"], 2)
        self.assertEqual(billing["impact"]["background"]["matching_tasks"], 0)
        self.assertEqual(billing["impact"]["changed"], 2)
        self.assertEqual(self.s.catalog_path().read_bytes(), original)
        self.assertEqual(self.s.trace_tables(), history)

    def test_domain_skew_accepts_existing_ids_beyond_the_creation_limit(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        domain = "x" * (DOMAIN_FIELD_LIMITS["id"] + 1)
        catalog["domains"].append({"id": domain, "name": "Extension"})
        path.write_text(json.dumps(catalog))
        for index in range(5):
            self.candidate(f"Extension billing rule {index}.")
        suggestion = {"id": domain, "reason": "The extension is a shared platform."}
        with self.summary_domains([suggestion]):
            report = self.api("POST", "catalog/domains/analyze", {}).json()
        proposal = report["suggestions"][0]
        self.assertEqual(proposal["impact"]["tasks"], 0)
        self.assertIsNone(proposal["impact"]["current"]["average_domains"])
        selected = proposal["id"]
        approval = {"id": selected, "version": report["version"]}
        response = self.api("POST", "catalog/domains/background", approval)
        self.assertEqual(response.status, 200, response.body)
        self.assertTrue(json.loads(path.read_text())["domains"][-1]["background"])

    def test_domain_skew_skips_weak_evidence_and_rejects_stale_changes(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        analyze = "catalog/domains/analyze"
        apply = "catalog/domains/background"
        with self.summary_domains() as agent:
            for index in range(4):
                self.candidate(f"Shipping and billing rule {index}.")
            self.assertEqual(self.api("POST", analyze, {}).json()["suggestions"], [])
            agent.assert_not_called()
            self.candidate("Refunds only.")
            agent.side_effect = RuntimeError("The judge did not start.")
            self.assertEqual(self.api("POST", analyze, {}).status, 500)
            agent.side_effect = None
            report = self.api("POST", analyze, {}).json()
            self.assertEqual(report["suggestions"], [])

        approval = {"id": "s", "version": report["version"]}
        edited = json.loads(path.read_text())
        edited["domains"].append({"id": "extra", "name": "Extra"})

        def edit_during_format(root: Path, path: Path, text: str, command: str) -> str:
            path.write_text(json.dumps(edited))
            return text

        with patch(
            "mem_construct.memory.application.store_catalog.format_catalog",
            side_effect=edit_during_format,
        ):
            self.assertEqual(self.api("POST", apply, approval).status, 400)
        for body in (approval, {"id": "s"}, {**approval, "id": "missing"}):
            self.assertEqual(self.api("POST", apply, body).status, 400)
        self.assertEqual(json.loads(path.read_text()), edited)

    def test_large_catalog_preserves_ids_in_task_and_record_proposals(self) -> None:
        record = self.candidate()
        catalog = [
            {
                "id": f"domain-{index}",
                "name": f"Domain {index}",
                "description": "x" * 600,
            }
            for index in range(200)
        ]
        self.s.catalog_path().write_text(json.dumps({"version": 1, "domains": catalog}))
        with patch(
            "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
            return_value='{"draft":null}',
        ) as codex:

            def propose(item):
                response = self.api("POST", "catalog/domains/propose", item)
                self.assertEqual(response.status, 200, response.body)
                prompt = codex.call_args.args[1]
                self.assertLessEqual(len(prompt), 120_000)
                catalog_text = prompt.split("Project catalog:\n", 1)[1]
                payload, end = json.JSONDecoder().raw_decode(catalog_text)
                self.assertLessEqual(end, CATALOG_PROMPT_MAX_CHARS)
                return payload

            ids = [domain["id"] for domain in catalog]
            for item in ({"task": "old"}, {"record": record}):
                payload = propose(item)
                self.assertEqual([domain["id"] for domain in payload], ids)
                self.assertLess(
                    len(payload[0]["description"]), len(catalog[0]["description"])
                )

            for domain in catalog:
                domain["name"] = "x" * 300
            self.s.catalog_path().write_text(
                json.dumps({"version": 1, "domains": catalog})
            )
            self.assertEqual(propose({"task": "old"}), {"ids": ids})
            catalog[0]["background"] = True
            self.s.catalog_path().write_text(
                json.dumps({"version": 1, "domains": catalog})
            )
            self.assertEqual(
                propose({"task": "old"}), {"ids": ids[1:], "background_ids": ids[:1]}
            )

            for index, domain in enumerate(catalog):
                domain["id"] = f"domain-{index}-" + "x" * 250
            self.s.catalog_path().write_text(
                json.dumps({"version": 1, "domains": catalog})
            )
            response = self.api("POST", "catalog/domains/propose", {"task": "old"})
            self.assertEqual(response.status, 400)
            self.assertIn("too many domain IDs", response.json()["error"])
            self.assertEqual(codex.call_count, 4)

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

    def test_export_checks_each_redaction_before_review(self) -> None:
        first = self.record("Use /Users/demo/data.", "r")
        second = self.record("Remove token=abc123 from logs.", "s")
        blocked = self.record("secret=-----BEGIN PRIVATE KEY-----", "s")
        entries = self.api("GET", "sharing").json()["exports"]
        self.assertEqual(entries[0]["findings"][0]["label"], "Local path")
        self.assertEqual(entries[1]["findings"][0]["label"], "Possible credential")
        self.assertTrue(entries[2]["blocked"])
        inspect = "sharing/inspect"
        for ids, redactions in (
            ([first, second], [first]),
            ([first], [second]),
            ([blocked], [blocked]),
        ):
            request = {"ids": ids, "redact_ids": redactions}
            self.assertEqual(self.api("POST", inspect, request).status, 400)
        options = {"ids": [first, second], "redact_ids": [first, second]}
        checked = self.api("POST", inspect, options).json()
        self.assertNotIn("/Users/", str(checked))
        self.assertNotIn("abc123", str(checked))
        self.assertIn("[redacted]", checked["data"])
        request = {**options, "token": checked["token"], "destination": "download"}
        self.assertEqual(
            self.api("POST", "sharing/export", request).json()["data"], checked["data"]
        )
        self.assertEqual(self.api("GET", "sharing").json()["last_export"]["total"], 2)
        self.assertIn("/Users/", self.s.inspect(first)["text"])

    def test_team_transfer_checks_the_reviewed_selection(self) -> None:
        memory = self.record("Retain this claim.", "r")
        status = self.api("GET", "sharing").json()
        self.assertEqual(status["exports"][0]["memory"], memory)
        options = {"ids": [memory], "redact": False}
        self.assertEqual(
            self.api("POST", "sharing/inspect", {"ids": [True]}).status, 400
        )
        prepared = self.api("POST", "sharing/inspect", options).json()
        self.assertEqual(self.s.team_activity(), [])
        request = {**options, "destination": "download", "token": prepared["token"]}
        self.s.edit(memory, "scope", scopes=["s"])
        self.assertEqual(self.api("POST", "sharing/export", request).status, 400)
        self.s.edit(memory, "scope", scopes=["r"])
        reply = self.api("POST", "sharing/export", request).json()
        self.assertEqual(reply["data"], prepared["data"])
        preview = self.api("POST", "sharing/preview", reply).json()
        self.assertEqual(preview["items"][0]["status"], "unchanged")
        self.assertEqual(
            self.api("POST", "sharing/apply", {**reply, "token": "stale"}).status, 400
        )
        self.assertEqual(
            self.api(
                "POST", "sharing/apply", {**reply, "token": preview["token"]}
            ).json()["skipped"],
            1,
        )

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

    def test_record_review_shows_the_reason_before_the_evidence(self) -> None:
        # Node is required for this view-function check; no browser is started.
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is required to check JavaScript view behavior.")
        source = self.request("GET", "app.js").body.decode()
        script = r"""
const vm = require("node:vm");
const source = require("node:fs").readFileSync(0, "utf8");
const context = vm.createContext({document: {addEventListener() {}}});
vm.runInContext(source, context);
vm.runInContext("state.judge = \"Codex\";", context);
vm.runInContext("h = (tag, attrs, ...children) => ({tag, attrs, children});", context);
const review = context.proposedReview({accept: false, stale: false, reason: "No check ran.", evidence: "Review evidence."});
const reviewHistory = context.reviewHistoryList([{event: "recommendation", accept: true, reason: "The test ran.", evidence: "History evidence.", record_version: null, record_snapshot: null}]);
process.stdout.write(JSON.stringify({review, reviewHistory}));
"""
        result = subprocess.run(
            [node, "-e", script],
            input=source,
            capture_output=True,
            text=True,
            check=True,
        )
        views = json.loads(result.stdout)
        for key, reason, evidence in (
            ("review", "No check ran.", "Review evidence."),
            ("reviewHistory", "The test ran.", "History evidence."),
        ):
            view = json.dumps(views[key])
            self.assertLess(view.index(reason), view.index(evidence))

    # Projects.

    def test_expired_session_link_offers_a_return_to_projects(self) -> None:
        reply = self.api("GET", "sessions/open", headers={"Accept": "text/html"})
        self.assertEqual(reply.status, 400)
        self.assertTrue(reply.headers["content-type"].startswith("text/html"))
        self.assertIn(b"../../../../#/projects", reply.body)
        self.assertNotIn(self.server.token.encode(), reply.body)
        self.assertIn("error", self.api("GET", "sessions/open").json())

    def test_project_list_reports_only_live_session_availability(self) -> None:
        link = self.server.companion
        link.exchange(
            {
                "version": 2,
                "sessions": [{"key": "codex:private", "project": self.digest}],
            }
        )
        row = self.request("GET", "api/projects").json()[0]
        self.assertTrue(row["linked_sessions"])
        self.assertNotIn("codex:private", json.dumps(row))
        link.snapshot = (0, link.snapshot[1])
        self.assertFalse(
            self.request("GET", "api/projects").json()[0]["linked_sessions"]
        )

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

    def test_task_origin_preserves_the_first_host(self) -> None:
        self.s.record_host_turn("old", "one", "1", None, agent="codex")
        self.s.record_host_turn("old", "one", "1", None, agent="claude")
        rows = {r["id"]: r for r in self.api("GET", "tasks").json()}
        self.assertEqual(rows["old"]["agent"], "codex")
        self.assertIsNone(rows["new"]["agent"])
        self.assertTrue(rows["old"]["started"])

    def test_named_memory_filters_and_sort_order(self) -> None:
        entry = dict(
            name="Billing",
            q="credit",
            domain="b",
            kind="fact",
            status="",
            issue="",
            memorySort="last_verified",
            memoryTab="active",
        )
        changes = {"savedFilters": [entry]}
        self.assertEqual(self.api("POST", "preferences", changes).json(), changes)
        for bad in [{"q": "x" * 201}, {"memorySort": "invalid"}, {"domain": False}]:
            self.assertEqual(
                self.api(
                    "POST", "preferences", {"savedFilters": [{**entry, **bad}]}
                ).status,
                400,
            )
        self.assertEqual(self.api("GET", "preferences").json(), changes)
        first = self.record("Billing rules.", "b")
        self.record("Refunds expire.", "r")
        self.s.edit(first, "scope", scopes=["s"])
        rows = self.api("GET", "records").json()
        self.assertLess(rows[0]["last_verified"], rows[1]["last_verified"])
        self.assertGreater(rows[0]["last_update"], rows[1]["last_update"])

    def test_project_organization_and_repair(self) -> None:
        path = "api/workspace"
        item = {"label": "Local", "group": "Team", "pinned": True, "hidden": False}
        patch = {"display": {self.digest: item}, "query": "local", "sort": "opened"}
        self.assertEqual(self.request("POST", path, patch).json(), patch)
        self.assertEqual(
            self.request("POST", path, {"display": {"bad": item}}).status, 400
        )
        self.assertEqual(self.request("GET", path).json(), patch)
        record = self.s.folder / PROJECT_FILE
        record.unlink(missing_ok=True)
        other = self.base / "another"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertEqual(
            self.api("POST", "reconnect", {"root": str(other)}).status, 400
        )
        self.assertFalse(record.exists())
        root = {"root": str(self.root)}
        self.assertTrue(self.api("POST", "reconnect", root).json()["available"])
        self.assertEqual(self.api("POST", "reconnect", root).status, 400)

    def test_preview_uses_real_recall_without_recording_lookups(self) -> None:
        active = self.record("Refunds round to cents.", "r")
        candidate = self.candidate("Refund claims need evidence.")
        archived = self.candidate("Retired policy.")
        self.s.edit(archived, "forget")
        before = self.s.trace_tables()
        result = self.api("POST", "recall-preview", {"prompt": "refund"}).json()
        miss = self.api("POST", "recall-preview", {"prompt": "zqxvu"}).json()
        self.assertEqual(miss["scopes"], ["unknown"])
        self.assertEqual(self.s.trace_tables(), before)
        self.assertEqual(result["delivery"], self.s.recall("old", "refund")["records"])
        self.assertEqual(result["ranking"][0]["id"], active)
        self.assertEqual(result["omitted"], 1)
        self.assertNotIn(archived, [row["id"] for row in result["ranking"]])
        self.assertFalse(
            next(r for r in result["ranking"] if r["id"] == candidate)["selected"]
        )
        for bad in ("", " " * 44, 1, "a" * 2001):
            self.assertEqual(
                self.api("POST", "recall-preview", {"prompt": bad}).status, 400
            )

    def test_evidence_tracks_only_named_files(self) -> None:
        file = self.root / "refunds.py"
        file.write_text("before")
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "add", "refunds.py"], check=True)
        subprocess.run(
            [
                *git,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "base",
            ],
            check=True,
        )
        memory = self.candidate()
        self.s.edit(memory, "verify", "Reviewed.")
        self.assertEqual(
            self.api("GET", "evidence").json(), {"changed": {}, "unknown": []}
        )
        file.write_text("after")
        self.assertEqual(
            self.api("GET", "evidence").json()["changed"], {str(memory): ["refunds.py"]}
        )

    def test_project_diagnostics(self) -> None:
        with patch(
            "mem_construct.ui.interface.handler.profile_problems",
            return_value=["Worker offline."],
        ):
            result = self.api("POST", "diagnostics", {}).json()
        self.assertEqual(result["integrity"], [])
        self.assertEqual(result["problems"], ["Worker offline."])
        self.assertIn("codex", result["agents"])
        self.assertNotIn("settings", result)
        self.assertEqual(
            self.request(
                "POST", "api/workspace", {"startup": "inbox", "theme": "dark"}
            ).status,
            200,
        )
        self.assertEqual(
            self.request("POST", "api/workspace", {"startup": "untrusted"}).status, 400
        )

    def test_timeline_links_lookups_and_sources(self) -> None:
        memory = self.record("Refunds round to cents.", "r")
        self.s.record_host_turn("new", "one", "first", None, agent="codex")
        self.s.recall("new", "refund", "first")
        events = self.api("GET", "timeline").json()
        delivery = next(e for e in events if e["action"] == "delivery")
        self.assertEqual(delivery["session"], "one")
        self.assertEqual(delivery["delivered"], [memory])
        self.assertEqual(delivery["domains"], ["r"])
        self.assertEqual(
            next(e for e in events if e["memory"] == memory)["source_task"], "old"
        )
        self.assertNotIn("transcript", delivery)

    def test_workspace_preferences(self) -> None:
        path = "api/workspace"
        self.assertEqual(self.request("GET", path).json(), {})
        self.request("POST", path, {"last": self.digest})
        saved = {"last": self.digest, "navWidth": 215, "recent": [self.digest]}
        self.assertEqual(self.request("POST", path, {"navWidth": 215}).json(), saved)
        for bad in ({"last": "../"}, {"detailWidth": 0}, {"path": "x"}):
            self.assertEqual(self.request("POST", path, bad).status, 400)
        self.assertEqual(self.request("GET", path).json(), saved)

    def test_view_preferences_are_scoped_to_the_project(self) -> None:
        self.assertEqual(self.api("GET", "preferences").json(), {})
        memory = {"memoryTab": "archived", "domain": "r", "status": "forgotten"}
        self.assertEqual(self.api("POST", "preferences", memory).json(), memory)
        self.assertEqual(
            self.api("POST", "preferences", {"taskFilter": "all"}).status, 200
        )
        for bad in [{"q": "private text"}, {"domain": []}, {"memoryTab": "wrong"}]:
            self.assertEqual(self.api("POST", "preferences", bad).status, 400)
        self.assertEqual(
            self.api("GET", "preferences").json(), {**memory, "taskFilter": "all"}
        )
        other = self.repo("other")
        with closing(Store(other)) as store:
            store.start("task", "Check the report.")
        path = f"api/projects/{store_folder(other).name}/preferences"
        self.assertEqual(self.request("GET", path).json(), {})

    def test_an_unknown_project_is_not_found(self):
        self.assertEqual(
            self.request("GET", f"api/projects/{'0' * 64}/records").status, 404
        )
        self.assertEqual(
            self.request("GET", "api/projects/..%2F..%2Fetc/records").status, 404
        )
        self.assertEqual(self.request("GET", "api/projects/abc/records").status, 404)

    def deletion_body(self, memory):
        version = self.s.inspect(memory)["record_version"]
        response = self.api(
            "POST", f"records/{memory}/delete-preview", {"record_version": version}
        )
        self.assertEqual(response.status, 200, response.body)
        preview = response.json()
        self.assertEqual(preview["memory"], memory)
        self.assertEqual(preview["record_version"], version)
        self.assertEqual(preview["text"], self.s.inspect(memory)["text"])
        self.assertEqual(preview["confirmation_text"], f"DELETE {memory}")
        self.assertIsInstance(preview["effects"], list)
        self.assertTrue(preview["allowed"])
        return {
            "confirmation": preview["confirmation"],
            "record_version": version,
            "confirmation_text": preview["confirmation_text"],
        }

    def test_delete_preview_is_read_only_and_requires_exact_single_use_confirmation(
        self,
    ):
        memory = self.candidate("An obsolete candidate.")
        self.s.edit(memory, "forget")
        before = self.s.inspect(memory)
        body = self.deletion_body(memory)
        self.assertEqual(self.s.inspect(memory), before)
        wrong = self.api(
            "POST",
            f"records/{memory}/delete",
            {**body, "confirmation_text": f"DELETE {memory} "},
        )
        self.assertEqual(wrong.status, 400, wrong.body)
        self.assertEqual(self.s.inspect(memory), before)
        self.assertEqual(self.api("POST", f"records/{memory}/delete", body).status, 403)
        body = self.deletion_body(memory)
        deleted = self.api("POST", f"records/{memory}/delete", body)
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.api("POST", f"records/{memory}/delete", body).status, 403)
        self.assertEqual(self.api("GET", f"records/{memory}").status, 404)
        self.assertGreater(self.candidate("A new candidate."), memory)

    def test_delete_confirmation_binds_project_record_version_and_expiry(self):
        memory = self.candidate("Delete this archived candidate.")
        other = self.candidate("Keep this archived candidate.")
        self.s.edit(memory, "forget")
        self.s.edit(other, "forget")
        body = self.deletion_body(memory)
        wrong = self.request(
            "POST", f"api/projects/{'0' * 64}/records/{memory}/delete", body
        )
        self.assertEqual(wrong.status, 403, wrong.body)
        body = self.deletion_body(memory)
        self.assertEqual(self.api("POST", f"records/{other}/delete", body).status, 403)
        body = self.deletion_body(memory)
        self.assertEqual(
            self.api(
                "POST",
                f"records/{memory}/delete",
                {**body, "record_version": "changed"},
            ).status,
            403,
        )
        body = self.deletion_body(memory)
        self.server.pending_deletions[body["confirmation"]]["expires"] = 0
        self.assertEqual(self.api("POST", f"records/{memory}/delete", body).status, 403)
        self.assertEqual(self.s.inspect(memory)["status"], "forgotten")
        self.assertEqual(self.s.inspect(other)["status"], "forgotten")

    def test_delete_refuses_stale_restored_record_and_unrelated_confirmation(self):
        memory = self.candidate("Restore this candidate.")
        self.s.edit(memory, "forget")
        body = self.deletion_body(memory)
        restored = self.api(
            "POST",
            f"records/{memory}/restore",
            {"record_version": body["record_version"]},
        )
        self.assertEqual(restored.status, 200, restored.body)
        refused = self.api("POST", f"records/{memory}/delete", body)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")
        check_token = self.server.confirm_later(
            self.digest,
            memory,
            "proposed",
            ["echo", "ok"],
            self.s.inspect(memory)["record_version"],
        )
        self.assertEqual(
            self.api(
                "POST",
                f"records/{memory}/delete",
                {**body, "confirmation": check_token},
            ).status,
            403,
        )

    def test_delete_confirmation_rechecks_dependency_effects(self):
        memory = self.candidate("Archived claim with changing dependencies.")
        self.s.edit(memory, "forget")
        body = self.deletion_body(memory)
        dependent = self.candidate("A dependent revision appeared after preview.")
        with self.s.db:
            self.s.db.execute(
                "UPDATE memories SET revision_of=?,revision_source_version=? WHERE id=?",
                (memory, body["record_version"], dependent),
            )
        self.assertEqual(
            self.s.inspect(memory)["record_version"], body["record_version"]
        )
        refused = self.api("POST", f"records/{memory}/delete", body)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(refused.json()["code"], "record_changed")
        self.assertEqual(self.s.inspect(memory)["status"], "forgotten")
        preview = self.api(
            "POST",
            f"records/{memory}/delete-preview",
            {"record_version": body["record_version"]},
        ).json()
        self.assertFalse(preview["allowed"])
        self.assertEqual(preview["blockers"], [dependent])
        self.assertIsNone(preview["confirmation"])

    def test_delete_preview_cannot_authorize_current_record_deletion(self):
        memory = self.candidate("Keep the current candidate.")
        for status in ("candidate", "active"):
            if status == "active":
                self.s.edit(memory, "verify", "Verified by the user.")
            response = self.api(
                "POST",
                f"records/{memory}/delete-preview",
                {"record_version": self.s.inspect(memory)["record_version"]},
            )
            self.assertEqual(response.status, 200, response.body)
            self.assertFalse(response.json()["allowed"])
            self.assertIsNone(response.json()["confirmation"])
            self.assertEqual(self.s.inspect(memory)["status"], status)
        self.assertEqual(
            self.api("POST", f"records/{memory}/delete-preview", {}).status, 400
        )

    def test_restore_superseded_record_returns_candidate_without_replacing_active_successor(
        self,
    ):
        original = self.record("Old verified claim.", "r")
        successor = self.candidate("New verified claim.")
        self.s.edit(
            successor, "verify", "The user verified the replacement.", replaces=original
        )
        version = self.s.inspect(original)["record_version"]
        restored = self.api(
            "POST", f"records/{original}/restore", {"record_version": version}
        )
        self.assertEqual(restored.status, 200, restored.body)
        self.assertEqual(restored.json()["status"], "candidate")
        self.assertEqual(self.s.inspect(successor)["status"], "active")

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

    def test_records_flag_removed_domains_and_an_older_catalog(self):
        memory = self.candidate()

        def record() -> dict:
            records = self.api("GET", "records?visibility=all").json()
            return next(r for r in records if r["id"] == memory)

        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )
        self.assertEqual(
            (record()["scopes_catalog_changed"], record()["missing_domains"]),
            (False, []),
        )
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.assertTrue(record()["scopes_catalog_changed"])
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )
        self.assertFalse(record()["scopes_catalog_changed"])

        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"] = [d for d in data["domains"] if d["id"] != "s"]
        path.write_text(json.dumps(data))
        self.assertEqual(record()["missing_domains"], ["s"])

    def test_record_revalidation_keeps_results_until_a_decision(self):
        memory = self.candidate()
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )

        def record() -> dict:
            records = self.api("GET", "records?visibility=all").json()
            return next(r for r in records if r["id"] == memory)

        def revalidate(answer: object) -> dict:
            target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
            with patch(target) as codex:
                if isinstance(answer, Exception):
                    codex.side_effect = answer
                else:
                    codex.return_value = json.dumps({"suggestions": answer})
                reply = self.api("POST", f"records/{memory}/domains/revalidate", {})
            self.assertEqual(reply.status, 200)
            if not isinstance(answer, Exception):
                prompt = codex.call_args.args[1]
                self.assertIn("Classify this memory record", prompt)
                self.assertIn("Record evidence:", prompt)
            return reply.json()["review"]

        billing = [{"id": "b", "reason": "The claim is about billing."}]
        self.assertEqual(revalidate(billing)["status"], "differs")
        self.assertEqual(record()["domain_review"]["suggestions"], billing)
        # A new scope is the decision, so the review goes.
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["b"], "expect": "candidate"}
        )
        self.assertIsNone(record()["domain_review"])

        self.assertEqual(
            revalidate(RuntimeError("Codex timed out."))["status"], "failed"
        )
        self.assertEqual(record()["domain_review"]["error"], "Codex timed out.")

        # Keep counts the scopes as set for the current catalog.
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.assertTrue(record()["scopes_catalog_changed"])
        kept = self.api("POST", f"records/{memory}/domains/keep", {})
        self.assertEqual(kept.status, 200)
        self.assertIsNone(record()["domain_review"])
        self.assertFalse(record()["scopes_catalog_changed"])

        # When Codex agrees, the scopes count as set for the catalog that it read.
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        self.assertEqual(
            revalidate([{"id": "b", "reason": "Billing."}])["status"], "agrees"
        )
        self.assertIsNone(record()["domain_review"])
        self.assertFalse(record()["scopes_catalog_changed"])

        # A review of an older catalog is left out.
        revalidate(billing + [{"id": "s", "reason": "Shipping."}])
        self.assertEqual(record()["domain_review"]["status"], "differs")
        self.api("POST", "catalog/domains", {"id": "loyalty", "name": "Loyalty"})
        self.assertIsNone(record()["domain_review"])
        self.assertEqual(
            self.api("POST", "records/999999/domains/revalidate", {}).status, 404
        )

    def test_older_stores_start_record_scopes_at_the_current_catalog(self):
        memory = self.candidate()
        with self.s.db:
            self.s.db.execute("DROP TABLE record_scope_catalogs")
        with closing(Store(self.root, vectors=False)) as reopened:
            record = next(r for r in reopened.records() if r["id"] == memory)
            self.assertFalse(record["scopes_catalog_changed"])
        # A record that the table does not name counts as changed.
        with self.s.db:
            self.s.db.execute("DELETE FROM record_scope_catalogs")
        record = next(r for r in self.s.records() if r["id"] == memory)
        self.assertTrue(record["scopes_catalog_changed"])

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
        self.assertEqual(self.api("POST", f"records/{memory}/delete", {}).status, 403)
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

    def test_manual_check_has_no_confirmation_and_keeps_review_history(self):
        memory = self.candidate()
        steps = "Run the resolver test with mixed routing."
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_checks(memory,command) VALUES(?,?)",
                (memory, json.dumps([steps])),
            )
        record = self.s.inspect(memory)
        self.assertEqual(record["manual_check"], steps)
        preview = self.api("GET", f"records/{memory}/check?purpose=proposed")
        self.assertEqual(preview.status, 409)
        self.assertNotIn("confirmation", preview.json())
        self.s.propose_review(memory, False, "Check routing.", needs_verification=True)
        changed = self.s.apply_record_improvement(
            memory,
            {
                "text": "Use remote routing.",
                "evidence": "Seen.",
                "example": None,
                "check": [steps],
            },
            expected_version=record["record_version"],
        )
        self.assertEqual(changed["manual_check"], steps)
        self.assertEqual(changed["status"], "candidate")
        self.assertEqual(
            self.s.candidates()[0]["review_history"][0]["record_snapshot"][
                "proposed_check"
            ],
            [steps],
        )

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
        self.assertTrue(self.api("GET", "records").json()[0]["check_failed"])
        events = self.api("GET", "overview").json()["activity"]
        self.assertEqual(events[0]["action"], "check failed")
        self.assertEqual(
            self.request("GET", "api/projects").json()[0]["failed_checks"], 1
        )
        self.s.save_check(memory, self.marking(code=0))
        self.assertFalse(self.api("GET", "records").json()[0]["check_failed"])
        self.assertEqual(
            self.request("GET", "api/projects").json()[0]["failed_checks"], 0
        )
        # This active record has no suggested check.
        self.assertEqual(
            self.api("GET", f"records/{memory}/check?purpose=proposed").status, 404
        )

    def test_active_record_suggested_check_requires_confirmation_and_records_success(
        self,
    ):
        memory = self.candidate(check=PASS)
        self.s.edit(memory, "verify", "I independently verified the claim.")
        original = self.s.inspect(memory)
        preview = self.api(
            "GET",
            f"records/{memory}/check?purpose=proposed&record_version={original['record_version']}",
        )
        self.assertEqual(preview.status, 200, preview.body)
        body = {
            "purpose": "proposed",
            "command": PASS,
            "confirmation": preview.json()["confirmation"],
        }
        refused = self.api(
            "POST", f"records/{memory}/check", {**body, "confirmation": "unknown"}
        )
        self.assertEqual(refused.status, 403)
        checked = self.api("POST", f"records/{memory}/check", body)
        self.assertEqual(checked.status, 200, checked.body)
        self.assertTrue(checked.json()["verified"])
        record = self.api("GET", f"records/{memory}").json()
        self.assertEqual(record["status"], "active")
        self.assertEqual(record["saved_check"], PASS)
        self.assertEqual(record["saved_check_revision"], "unborn")
        self.assertEqual(record["proof"], "I independently verified the claim.")

    def test_failed_suggested_check_preserves_active_verification(self):
        memory = self.candidate(check=FAIL)
        self.s.edit(memory, "verify", "Independent proof stays recorded.")
        preview = self.api("GET", f"records/{memory}/check?purpose=proposed").json()
        checked = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": FAIL,
                "confirmation": preview["confirmation"],
            },
        )
        self.assertEqual(checked.status, 200, checked.body)
        self.assertFalse(checked.json()["verified"])
        self.assertEqual(self.s.inspect(memory)["status"], "active")
        self.assertEqual(
            self.s.inspect(memory)["proof"], "Independent proof stays recorded."
        )

    def test_active_record_revision_creates_a_candidate_before_replacement(self):
        source = self.record("Original active claim.", "r")
        source_before = self.s.inspect(source)
        self.assertEqual(
            self.api(
                "POST", f"records/{source}/assistance/preview", {"mode": "review"}
            ).status,
            200,
        )
        body = self.record_assistance_preview(source, "improve")
        with patch(
            "mem_construct.ui.interface.handler.run_record_improvement",
            return_value=self.record_improvement(),
        ):
            generated = self.api("POST", f"records/{source}/assistance/generate", body)
        self.assertEqual(generated.status, 200, generated.body)
        self.assertEqual(self.s.inspect(source), source_before)
        applied = self.api("POST", f"records/{source}/assistance/apply", body)
        self.assertEqual(applied.status, 200, applied.body)
        revision = applied.json()["record"]
        self.assertNotEqual(revision["id"], source)
        self.assertEqual(revision["status"], "candidate")
        self.assertEqual(revision["revision_of"], source)
        self.assertEqual(self.s.inspect(source), source_before)
        self.assertFalse(
            self.marker.exists(),
            "Creating a revision must not run its suggested check.",
        )
        self.assertEqual(
            self.api("POST", f"records/{source}/assistance/apply", body).json(),
            applied.json(),
        )
        verified = self.api(
            "POST",
            f"records/{revision['id']}/verify",
            {
                "proof": "I independently checked the revised claim.",
                "record_version": revision["record_version"],
            },
        )
        self.assertEqual(verified.status, 200, verified.body)
        self.assertEqual(self.s.inspect(source)["status"], "superseded")
        self.assertEqual(self.s.inspect(source)["replaced_by"], revision["id"])
        self.assertEqual(self.s.inspect(revision["id"])["status"], "active")

    def test_active_revision_refuses_a_changed_source(self):
        source = self.record("Original active claim.", "r")
        body = self.record_assistance_preview(source, "improve")
        with patch(
            "mem_construct.ui.interface.handler.run_record_improvement",
            return_value=self.record_improvement(),
        ):
            self.assertEqual(
                self.api("POST", f"records/{source}/assistance/generate", body).status,
                200,
            )
        self.s.edit(source, "scope", scopes=["s"])
        refused = self.api("POST", f"records/{source}/assistance/apply", body)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(refused.json()["recover"], "regenerate")
        self.assertEqual(len(self.api("GET", "records").json()), 1)
        self.assertEqual(self.s.inspect(source)["status"], "active")

    def test_records_show_explicit_check_states_and_accessible_expansion(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is required to check JavaScript view behavior.")
        source = self.request("GET", "app.js").body.decode()
        script = r"""
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
const context = vm.createContext({document: {addEventListener() {}}});
vm.runInContext(source, context);
vm.runInContext("state.judge = \"Codex\";", context);
vm.runInContext(`h = (tag, attrs, ...children) => ({tag, attrs: attrs || {}, children: children.flat(Infinity).filter(x => x != null && x !== false), addEventListener() {}, append(...next) {this.children.push(...next);}}); state.catalog = {domains: [{id: "r", name: "Refunds"}]};`, context);
const walk = node => [node, ...(node.children || []).flatMap(child => typeof child === "object" ? walk(child) : [])];
const text = node => (node.children || []).map(child => typeof child === "object" ? text(child) : child).join(" ");
assert.equal(context.automatedCheckLabel({}), "No check");
assert.equal(context.automatedCheckLabel({proposed_check: ["test"]}), "Suggested check");
assert.equal(context.automatedCheckLabel({saved_check: ["test"]}), "Previously passed");
const record = {id: 1, status: "active", kind: "fact", scopes: '["r"]', text: "A long claim with full content available in details."};
const table = context.recordTable([record], () => {});
const button = walk(table).find(node => node.tag === "button");
assert.equal(button.attrs.type, "button");
assert.equal(button.attrs["aria-expanded"], "false");
assert.equal(button.attrs["aria-controls"], null, "A collapsed row has no inspector to control.");
assert.equal(walk(table).some(node=>node.tag==="aside"),false);
assert.match(button.attrs["aria-label"], /memory 1/);
assert.equal(walk(table).some(node => node.attrs.class === "record-claim"), true);
assert.match(text(table), /Refunds/);
assert.doesNotMatch(text(table), /r \(Refunds\)/);
assert.equal(context.domainName("r"), "Refunds");
const evidence = context.verificationEvidence({...record, proof: "Owner checked boundary cases.", saved_check: ["test"], saved_check_revision: "abc123"});
assert.match(text(evidence), /Owner checked boundary cases/);
assert.match(text(evidence), /abc123/);
assert.match(text(evidence), /earlier success/);
assert.doesNotMatch(text(evidence), /Last checked/);
"""
        result = subprocess.run(
            [node, "-e", script], input=source, text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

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

        self.assertEqual(ids(), [rule, ship, waiting])
        self.assertEqual(ids("?visibility=current"), [rule, ship, waiting])
        self.assertEqual(ids("?visibility=history"), [gone])
        self.assertEqual(ids("?visibility=all"), [rule, ship, gone, waiting])
        self.assertEqual(self.api("GET", "records?visibility=invalid").status, 400)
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

    def test_overview_lists_current_items_without_record_details(self) -> None:
        pending = self.candidate()
        active = self.candidate("Check the refund deadline.")
        self.s.edit(active, "verify", "Confirmed.")
        self.s.save_check(active, PASS)
        version = self.s.inspect(active)["record_version"]
        self.s.record_recheck(active, PASS, version, False)
        self.s.propose_aliases("old", "s", ["parcel post"])
        self.s.update_task_summary("new", self.refund_summary(), None)
        self.s.dismiss_task("old", True)
        data = self.api("GET", "dashboard").json()
        self.assertEqual({r["id"] for r in data["reviews"]}, {active, pending})
        self.assertNotIn("proof", data["reviews"][0])
        self.assertEqual(data["aliases"][0]["alias"], "parcel post")
        self.assertEqual([t["title"] for t in data["tasks"]], ["Fix the refund export"])
        self.s.record_recheck(active, PASS, version, True)
        self.assertEqual(
            [r["id"] for r in self.api("GET", "dashboard").json()["reviews"]], [pending]
        )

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

    def test_tasks_list_and_no_verdict_endpoint(self):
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
        self.assertNotIn("verdict", first)
        self.assertEqual((tasks[1]["lookups"], tasks[1]["first_query"]), (0, None))

        # The UI records no verdict. Its earlier endpoints are gone.
        body = {"task": "new", "verdict": "pass", "evidence": "Tests pass."}
        self.assertEqual(self.api("POST", "tasks/outcome", body).status, 404)
        body = {"task": "new", "decision": "confirm"}
        self.assertEqual(self.api("POST", "tasks/verdict-decision", body).status, 404)
        self.assertEqual(self.api("GET", "tasks/judge?task=new").status, 404)
        for path in ("tasks/judge", "tasks/judge-many"):
            self.assertEqual(self.api("POST", path, body).status, 404)

    def test_task_commits_stop_at_the_recorded_review(self) -> None:
        commit(self.root)
        self.s.start("history", "Inspect billing.")
        path = "tasks/commits?task=history"
        self.assertEqual(self.api("GET", "tasks/commits").status, 400)
        self.assertEqual(self.api("GET", path).json(), [])
        for subject in ("Billing update", "Later unrelated work"):
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.root),
                    "-c",
                    "user.name=t",
                    "-c",
                    "user.email=t@example.com",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    subject,
                ],
                check=True,
            )
            if subject == "Billing update":
                with self.s.db:
                    self.s.db.execute(
                        "INSERT INTO change_reviews VALUES ('history','history','tree',1,?)",
                        (self.s.head(),),
                    )
        result = self.api("GET", path).json()
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].endswith(" Billing update"))
        self.assertEqual(self.api("GET", "tasks/commits?task=new").json(), [])

    def test_produced_memories_are_loaded_for_one_source_task(self) -> None:
        verified = self.record("Refunds round down.", "r")
        pending = self.s.submit(
            "old", "Refund totals exclude fees.", "Test output.", ["r"]
        )
        self.s.recall("new", "refund rounding")

        tasks = {task["id"]: task for task in self.api("GET", "tasks").json()}
        self.assertEqual(tasks["new"]["delivered"], [verified])
        self.assertNotIn("produced", tasks["old"])
        self.assertEqual(self.api("GET", "tasks/produced?task=new").json(), [])
        self.assertEqual(
            self.api("GET", "tasks/produced?task=old").json(),
            [
                {"id": verified, "status": "active", "preview": "Refunds round down."},
                {
                    "id": pending["id"],
                    "status": "candidate",
                    "preview": "Refund totals exclude fees.",
                },
            ],
        )
        self.s.edit(pending["id"], "verify", "Confirmed by maintainer.")
        produced = self.api("GET", "tasks/produced?task=old").json()
        self.assertEqual(produced[1]["status"], "active")
        self.assertEqual(self.api("GET", "tasks/produced").status, 400)

    def test_candidate_detail_includes_the_same_review_as_the_backlog(self) -> None:
        claim = "Refunds exclude fees. " * 20
        candidate = self.s.submit("old", claim.strip(), "Test output.", ["r"])
        memory = candidate["id"]
        self.s.propose_review(memory, True, "The test supports the claim.")

        with patch.object(
            Store, "records", side_effect=AssertionError("Full record scan")
        ):
            detail = self.api("GET", f"records/{memory}/review").json()
        backlog = self.api("GET", "candidates").json()[0]
        self.assertTrue(detail["proposed_review"]["accept"])
        self.assertEqual(detail["preview"], claim[:180].rstrip() + "…")
        self.assertEqual(
            detail["preview"],
            self.api("GET", "tasks/produced?task=old").json()[0]["preview"],
        )
        listed = self.api("GET", "records").json()
        record = next(item for item in listed if item["id"] == memory)
        for field in ("proposed_review", "review_history", "record_version"):
            self.assertEqual(detail[field], backlog[field])
            self.assertEqual(detail[field], record[field])

    def test_an_accepted_recommendation_keeps_the_longest_judge_evidence(self) -> None:
        memory = self.s.submit("old", "Refunds exclude fees.", "Test output.")["id"]
        proof = "Accepted the judge recommendation: " + "é" * EVIDENCE_MAX_CHARS
        reply = self.api("POST", f"records/{memory}/verify", {"proof": proof})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(self.s.inspect(memory)["proof"], proof)

    def test_candidate_detail_rejects_missing_and_out_of_range_ids(self) -> None:
        for memory in (str(2**63 - 1), str(2**63), "9" * 100):
            with self.subTest(memory=memory):
                self.assertEqual(
                    self.api("GET", f"records/{memory}/review").status, 404
                )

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
        # Dismissal preserves the lookups.
        self.s.recall("new", "refund rounding")
        dismiss({"task": "new", "dismissed": True})
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual((task["dismissed"], task["lookups"]), (True, 1))

    def task_deletion_body(self, task="old"):
        self.s.dismiss_task(task, True)
        preview = self.api("POST", "tasks/delete-preview", {"task": task})
        self.assertEqual(preview.status, 200, preview.body)
        self.assertTrue(preview.json()["allowed"])
        return {
            "task": task,
            "confirmation": preview.json()["confirmation"],
            "confirmation_text": preview.json()["confirmation_text"],
            "effects_version": preview.json()["effects_version"],
        }

    def test_task_deletion_requires_exact_single_use_confirmation(self):
        body = self.task_deletion_body()
        self.assertTrue(any(t["id"] == "old" for t in self.api("GET", "tasks").json()))
        wrong = self.api(
            "POST", "tasks/delete", {**body, "confirmation_text": "DELETE old "}
        )
        self.assertEqual(wrong.status, 400, wrong.body)
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 403)
        body = self.task_deletion_body()
        deleted = self.api("POST", "tasks/delete", body)
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertEqual(deleted.json(), {"task": "old", "deleted": True})
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 403)
        self.assertFalse(any(t["id"] == "old" for t in self.api("GET", "tasks").json()))

    def test_bulk_task_deletion_deletes_only_dismissed_tasks(self):
        tasks = ["new", "old"]
        blocked = self.api("POST", "tasks/delete-many-preview", {"tasks": tasks})
        self.assertEqual(blocked.status, 200, blocked.body)
        self.assertEqual(blocked.json()["blocked"], tasks)
        self.assertIsNone(blocked.json()["confirmation"])
        self.assertEqual(
            self.api("POST", "tasks/delete-many-preview", {"tasks": []}).status, 400
        )

        for task in tasks:
            self.s.dismiss_task(task, True)
        preview = self.api("POST", "tasks/delete-many-preview", {"tasks": tasks}).json()
        self.assertEqual(preview["confirmation_text"], "DELETE 2 TASKS")
        body = {
            "tasks": tasks,
            "confirmation": preview["confirmation"],
            "confirmation_text": "DELETE 2 TASKS",
            "effects_version": preview["effects_version"],
        }
        wrong = self.api("POST", "tasks/delete-many", {**body, "tasks": ["old"]})
        self.assertEqual(wrong.status, 403, wrong.body)

        preview = self.api("POST", "tasks/delete-many-preview", {"tasks": tasks}).json()
        body["confirmation"] = preview["confirmation"]
        self.s.dismiss_task("new", False)  # The store rechecks dismissal.
        self.assertEqual(self.api("POST", "tasks/delete-many", body).status, 400)
        self.assertEqual(len(self.api("GET", "tasks").json()), 2)

        self.s.dismiss_task("new", True)
        preview = self.api("POST", "tasks/delete-many-preview", {"tasks": tasks}).json()
        body["confirmation"] = preview["confirmation"]
        deleted = self.api("POST", "tasks/delete-many", body)
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertEqual(deleted.json(), {"tasks": tasks, "deleted": True})
        self.assertEqual(self.api("GET", "tasks").json(), [])
        self.assertEqual(self.api("POST", "tasks/delete-many", body).status, 403)

    def test_bulk_task_deletion_handles_a_summary_push_review(self):
        # "old" pushed, and "new" holds the review. "new" sorts first.
        self.s.record_summary_push("old")
        self.s.pin_summary_push("old", "new")
        for task in ("new", "old"):
            self.s.dismiss_task(task, True)

        alone = self.api("POST", "tasks/delete-many-preview", {"tasks": ["new"]})
        self.assertEqual(alone.json()["referenced"], ["new"])
        self.assertFalse(alone.json()["allowed"])
        single = self.api("POST", "tasks/delete-preview", {"task": "new"}).json()
        self.assertEqual(single["referenced_by"], ["old"])
        self.assertFalse(single["allowed"])
        self.assertIsNone(single["confirmation"])
        version = self.s.task_deletion_preview("new")["effects_version"]
        with self.assertRaises(ValueError):
            self.s.delete_task("new", expected_effects_version=version)

        preview = self.s.tasks_deletion_preview(["new", "old"])
        self.assertTrue(preview["allowed"])
        self.s.delete_tasks(
            ["new", "old"], expected_effects_version=preview["effects_version"]
        )
        self.assertEqual(self.s.task_list(), [])

    def test_task_deletion_binds_scope_expiry_and_purpose(self):
        for field, wrong in (("task", "new"), ("effects_version", "wrong")):
            body = self.task_deletion_body()
            self.assertEqual(
                self.api("POST", "tasks/delete", {**body, field: wrong}).status, 403
            )
        body = self.task_deletion_body()
        self.server.pending_task_deletions[body["confirmation"]]["expires"] = 0
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 403)
        body = self.task_deletion_body()
        self.server.pending_task_deletions[body["confirmation"]]["digest"] = "other"
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 403)
        body = self.task_deletion_body()
        body["confirmation"] = self.server.confirm_judge_later(self.digest, memory=1)
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 403)

    def test_task_deletion_rechecks_dismissal_and_the_records_to_keep(self):
        body = self.task_deletion_body()
        self.s.dismiss_task("old", False)
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 400)
        body = self.task_deletion_body()
        memory = self.s.submit(
            "old",
            "Linked candidate survives deletion.",
            "Source evidence.",
            scopes=["r"],
        )
        self.assertEqual(self.api("POST", "tasks/delete", body).status, 400)
        preview = self.api("POST", "tasks/delete-preview", {"task": "old"}).json()
        self.assertTrue(preview["allowed"])
        self.assertEqual(preview["preserved_records"], [memory["id"]])
        deleted = self.api("POST", "tasks/delete", self.task_deletion_body())
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertFalse(any(t["id"] == "old" for t in self.api("GET", "tasks").json()))
        record = next(
            r for r in self.api("GET", "records").json() if r["id"] == memory["id"]
        )
        self.assertEqual(record["status"], "candidate")
        self.assertIsNone(record["task"])

    def test_task_and_review_history_filters(self) -> None:
        self.s.dismiss_task("old", True)
        history = self.api("GET", "tasks?visibility=history").json()
        self.assertIn("old", [task["id"] for task in history])
        self.assertNotIn(
            "old",
            [task["id"] for task in self.api("GET", "tasks?visibility=current").json()],
        )
        restored = self.api(
            "POST", "tasks/dismiss", {"task": "old", "dismissed": False}
        ).json()
        self.assertNotIn("verdict", restored)
        candidate = self.candidate("Rejected candidate.")
        accepted = self.record("Accepted candidate.", "r")
        archived = self.record("Archived active record.", "r")
        self.s.edit(candidate, "forget", "The test contradicted the claim.")
        self.s.edit(archived, "forget")
        history = self.api("GET", "records?visibility=all").json()
        self.assertEqual(
            [record["id"] for record in history], [candidate, accepted, archived]
        )
        self.assertEqual(
            [record["review_history"][-1]["event"] for record in history],
            ["rejected", "accepted", "accepted"],
        )
        self.assertEqual(
            history[1]["review_history"][-1]["evidence"], "Confirmed by maintainer."
        )
        self.assertEqual(self.api("GET", "candidates").json(), [])
        version = history[0]["record_version"]
        restored = self.api(
            "POST", f"records/{candidate}/restore", {"record_version": version}
        )
        self.assertEqual(restored.json()["status"], "candidate")
        self.assertEqual(
            [record["id"] for record in self.api("GET", "candidates").json()],
            [candidate],
        )
        self.assertEqual(self.api("GET", "tasks?visibility=invalid").status, 400)

    def test_domain_acceptance_requires_the_reviewed_difference(self):
        self.s.confirm_task_domains("old", ["s"])
        review = self.s.record_domain_review(
            "old", self.s.current_catalog_version(), [{"id": "r", "reason": "Refunds."}]
        )
        body = {
            "task": "old",
            "current": ["s"],
            "scopes": ["r"],
            "checked": review["checked"],
        }
        for change in ({"current": []}, {"scopes": []}, {"checked": 0}):
            self.assertEqual(
                self.api("POST", "tasks/domains", body | change).status, 400
            )
        self.assertEqual(
            self.api("POST", "tasks/domains", body).json(), {"confirmed_domains": ["r"]}
        )
        self.assertEqual(self.api("POST", "tasks/domains", body).status, 400)

    def test_judge_preview_names_the_configured_agent(self):
        self.s.recall("new", "Fix the refund export.")
        self.assertEqual(self.api("GET", "judge").json(), {"agent": "Codex"})
        env = {"MEMORY_JUDGE_PROVIDER": "claude", "MEMORY_JUDGE_CLAUDE": "/bin/claude"}
        with patch.dict(os.environ, env):
            self.assertEqual(self.api("GET", "judge").json(), {"agent": "Claude"})
            preview = self.api("POST", "tasks/summary/preview", {"task": "new"}).json()
            self.assertEqual(preview["agent"], "Claude")
            self.assertEqual(preview["command"][:2], ["/bin/claude", "--print"])
            self.assertIn("<answer schema>", preview["command"])
        with patch.dict(os.environ, {"MEMORY_JUDGE_PROVIDER": "gemini"}):
            reply = self.api("GET", "judge")
            self.assertEqual(reply.status, 400)
            self.assertIn("codex or claude", reply.json()["error"])
        # The settings file of the project selects the agent that its page names.
        settings = {
            "version": 1,
            "profile": "default",
            "settings": {"MEMORY_JUDGE_PROVIDER": "claude"},
        }
        (self.s.folder / "settings.json").write_text(json.dumps(settings))
        self.assertEqual(self.api("GET", "judge").json(), {"agent": "Claude"})
        self.assertNotIn("MEMORY_JUDGE_PROVIDER", os.environ)

    def summary_proposal(self):
        return {
            "title": "Continue the task",
            "goal": "Preserve the accepted requirements.",
            "current_state": "The UI can propose summaries.",
            "decisions": [],
            "changes": ["Added the update action."],
            "validation": ["The focused check passed."],
            "remaining": ["Review the proposal."],
        }

    def summary_domains(self, suggestions=()):
        """Answer the domain run of a summary proposal without a judge CLI."""
        return patch(
            "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
            return_value=json.dumps({"suggestions": list(suggestions)}),
        )

    def generate_summary_proposal(self):
        preview = self.api(
            "POST",
            "tasks/summary/preview",
            {
                "task": "new",
                "additional_context": "Keep the accepted constraints.",
            },
        )
        self.assertEqual(preview.status, 200, preview.body)
        body = {"task": "new", "token": preview.json()["token"]}
        with (
            patch(
                "mem_construct.ui.interface.handler.run_summary_generation",
                return_value=self.summary_proposal(),
            ) as generate,
            self.summary_domains(),
        ):
            generated = self.api("POST", "tasks/summary/generate", body)
        self.assertEqual(generated.status, 200, generated.body)
        self.assertIn("Keep the accepted constraints.", generate.call_args.args[1])
        return body

    def test_summary_proposal_suggests_catalog_domains_once(self):
        preview = self.api("POST", "tasks/summary/preview", {"task": "new"}).json()
        prepared = self.server.pending_summaries[preview["token"]]["prepared"]
        self.assertIsNotNone(prepared.domain_prompt)
        # The disclosed size counts the summary run and the domain run.
        self.assertEqual(
            preview["prompt_chars"],
            len(prepared.prompt) + len(prepared.domain_prompt),
        )
        body = {"task": "new", "token": preview["token"]}
        suggestion = {"id": "r", "reason": "The task concerns refunds."}
        with patch(
            "mem_construct.ui.interface.handler.run_summary_generation",
            return_value=self.summary_proposal(),
        ) as generate:
            with patch(
                "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
                side_effect=RuntimeError("Domain run failed."),
            ):
                failed = self.api("POST", "tasks/summary/generate", body)
            self.assertEqual(failed.status, 500, failed.body)
            with self.summary_domains([suggestion]) as domains:
                generated = self.api("POST", "tasks/summary/generate", body)
            # The retry keeps the summary proposal and runs only the domains again.
            generate.assert_called_once()
        self.assertEqual(generated.status, 200, generated.body)
        self.assertEqual(generated.json()["domain_suggestions"], [suggestion])
        self.assertIn("Project catalog:", domains.call_args.args[1])
        # The suggestions wait for the user. Nothing changes the task domains.
        task = next(task for task in self.s.task_list() if task["id"] == "new")
        self.assertIsNone(task["confirmed_domains"])

    def test_summary_generation_waits_for_apply_and_ignores_browser_content(self):
        body = self.generate_summary_proposal()
        self.assertIsNone(self.s.task_summary("new"))
        wrong_task = self.api("POST", "tasks/summary/apply", {**body, "task": "old"})
        self.assertEqual(wrong_task.status, 403)
        applied = self.api(
            "POST",
            "tasks/summary/apply",
            {
                **body,
                "proposal": {"title": "Injected content"},
                "reassess": True,
            },
        )
        self.assertEqual(applied.status, 200, applied.body)
        self.assertEqual(self.s.task_summary("new")["title"], "Continue the task")
        self.assertEqual(self.s.task_summary("new")["revision"], 1)
        self.assertNotIn("proposed_verdict", applied.json()["task"])
        again = self.api("POST", "tasks/summary/apply", body)
        self.assertEqual(again.json(), applied.json())
        self.assertEqual(self.s.task_summary("new")["revision"], 1)

    def test_summary_apply_refuses_changed_revision_and_expired_tokens(self):
        body = self.generate_summary_proposal()
        changed = {**self.summary_proposal(), "title": "A newer summary"}
        self.s.update_task_summary("new", changed)
        refused = self.api("POST", "tasks/summary/apply", body)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(self.s.task_summary("new")["title"], "A newer summary")
        self.server.pending_summaries[body["token"]]["expires"] = 0
        self.assertEqual(self.api("POST", "tasks/summary/apply", body).status, 403)

    def test_slow_generation_keeps_a_full_review_window(self):
        with patch(
            "mem_construct.ui.interface.server.time.monotonic", return_value=100.0
        ) as clock:
            preview = self.api("POST", "tasks/summary/preview", {"task": "new"}).json()
            body = {"task": "new", "token": preview["token"]}

            def slow_generation(codex, prompt):
                clock.return_value = 710.0
                return self.summary_proposal()

            with (
                patch(
                    "mem_construct.ui.interface.handler.run_summary_generation",
                    side_effect=slow_generation,
                ),
                self.summary_domains(),
            ):
                generated = self.api("POST", "tasks/summary/generate", body)
            self.assertEqual(generated.status, 200, generated.body)
            clock.return_value = 800.0
            applied = self.api("POST", "tasks/summary/apply", body)
            self.assertEqual(applied.status, 200, applied.body)
            self.assertEqual(
                self.server.pending_summaries[body["token"]]["expires"], 1400.0
            )

    def test_summary_generation_can_retry_without_saving(self):
        preview = self.api("POST", "tasks/summary/preview", {"task": "new"}).json()
        body = {"task": "new", "token": preview["token"]}
        self.assertEqual(self.api("POST", "tasks/summary/apply", body).status, 409)
        with patch(
            "mem_construct.ui.interface.handler.run_summary_generation",
            side_effect=RuntimeError("Generator failed."),
        ):
            self.assertEqual(
                self.api("POST", "tasks/summary/generate", body).status, 500
            )
        self.assertIsNone(self.s.task_summary("new"))
        with (
            patch(
                "mem_construct.ui.interface.handler.run_summary_generation",
                return_value=self.summary_proposal(),
            ) as generate,
            self.summary_domains(),
        ):
            self.assertEqual(
                self.api("POST", "tasks/summary/generate", body).status, 200
            )
            self.assertEqual(
                self.api("POST", "tasks/summary/generate", body).status, 200
            )
            generate.assert_called_once()
        self.assertIsNone(self.s.task_summary("new"))

    def test_summary_preview_rejects_reassessment(self) -> None:
        refused = self.api(
            "POST", "tasks/summary/preview", {"task": "new", "reassess": True}
        )
        self.assertEqual(refused.status, 400, refused.body)
        body = self.generate_summary_proposal()
        self.assertEqual(self.api("POST", "tasks/summary/apply", body).status, 200)

    def test_tasks_expose_summaries_and_milestones_without_a_verdict(self):
        summary = {
            "title": "Improve task continuity",
            "goal": "Keep the next iteration informed.",
            "current_state": "The summary is available.",
            "decisions": ["Keep assessments separate from recall training."],
            "changes": ["Added task summaries."],
            "validation": ["The HTTP test passes."],
            "remaining": ["Check the rendered layout."],
        }
        self.s.update_task_summary("new", summary, covered_turn="turn-3")
        self.s.record_milestone(
            "new", "Summary storage", "The store test passes.", "passed"
        )
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual(task["summary"]["title"], summary["title"])
        self.assertEqual(task["summary"]["covered_turn"], "turn-3")
        self.assertEqual(task["summary"]["revision"], 1)
        self.assertEqual(task["milestones"][0]["title"], "Summary storage")
        self.assertNotIn("verdict", task)

    def test_proposal_dialog_recovery_comparison_and_history(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is required to check JavaScript view behavior.")
        source = self.request("GET", "app.js").body.decode()
        script = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(0, "utf8");
const context = vm.createContext({document: {addEventListener() {}, body: {append(node) {context.dialog = node;}}}});
vm.runInContext(source, context);
vm.runInContext("state.judge = \"Codex\";", context);
vm.runInContext(`
h = (tag, attrs, ...children) => {
  const node = {tag, attrs: attrs || {}, children: children.flat(Infinity).filter(x => x != null && x !== false),
    addEventListener() {}, focus() {}, showModal() {}, close() {}, remove() {},
    append(...next) {this.children.push(...next);},
    replaceChildren(...next) {this.children = next;}};
  node.value = attrs?.value ?? (tag === "select" ? node.children[0].value : "");
  return node;
};
confirmCheck = async () => true;
render = () => {};
refreshChrome = () => {};
`, context);
const walk = node => [node, ...(node.children || []).flatMap(child => typeof child === "object" ? walk(child) : [])];
const text = node => node.textContent ?? (node.children || []).map(child => typeof child === "object" ? text(child) : child).join(" ");
const find = (tag, title) => walk(context.dialog).find(node => node.tag === tag && (title === undefined || text(node) === title));
const requests = [];
let answers = [];
context.projectApi = async (path, options) => {
  requests.push({path, body: options?.body});
  const answer = answers.shift();
  if (answer instanceof Error) {throw answer;}
  assert.notEqual(answer, undefined, path);
  return answer;
};
const recovery = message => Object.assign(new Error(message), {recover: "regenerate"});
const current = {text: "Original claim", evidence: "Evidence", proposed_example: null, proposed_check: null};
const proposal = {text: "Changed claim", evidence: "Evidence", example: null, check: null};
const unchanged = {...proposal, text: current.text};
(async () => {
  context.recordAssistanceDialog({id: 7, record_version: "old"}, () => false);
  const input = find("textarea");
  assert.equal(find("select"), undefined);
  const submit = find("button", "Ask Codex");
  const assessment = {record: current, original: current, proposal, review_head: "abcd",
    comparison:"Compare deadlines.", verification:"Read the test.", review:{needs_verification:true,
      reason:"Missing assertion.", evidence:"Read \x60policy.py\x60.", missing_evidence:"No test", questions:"Which date?"}};
  input.value = "Keep my correction.";
  answers = [{token: "first", agent: "Codex", prompt_chars: 10}, assessment];
  await submit.onclick();
  assert.equal(requests.at(-2).body.mode, "assess");
  assert.equal(requests.at(-2).body.include_repository, false);
  assert.ok(find("code", "policy.py"));
  assert.ok(find("span", "Needs verification"));
  assert.ok(find("button", "Improve memory"));
  assert.equal(find("button", "Create verification test"), undefined);
  assert.equal(find("button", "Accept recommendation"), undefined);
  answers = [recovery("The proposal expired.")];
  await find("button", "Apply selected changes").onclick();
  assert.equal(input.value, "Keep my correction.");
  assert.equal(input.disabled, false);
  await find("button", "Verify against repository").onclick();
  answers = [{token: "second", agent:"Claude", prompt_chars: 10, review_head:"def123"}, new Error("Temporary model failure.")];
  await submit.onclick();
  assert.equal(requests.at(-2).body.include_repository, true);
  assert.ok(find("span", "Needs verification"));
  const previews = requests.filter(request => request.path.endsWith("/preview")).length;
  answers = [{...assessment, proposal: unchanged, original: unchanged}];
  await submit.onclick();
  assert.equal(requests.filter(request => request.path.endsWith("/preview")).length, previews);
  assert.equal(requests.at(-1).body.token, "second");
  assert.ok(find("summary", "Previous assessment"));
  assert.match(text(context.dialog), /No changes proposed/);
  assert.equal(find("button", "Apply selected changes"), undefined);

  answers = [{approval:"draft", agent:"Claude"}, {approval:"run",next_step:"run",reason:"Check day 42.",
    diff:"+assert limit == 42",command:["node","--test","tests/a.test.js"],base:"def123"}];
  await find("button", "Create verification test").onclick();
  assert.ok(find("pre", "+assert limit == 42"));
  assert.equal(requests.at(-1).body.approval,"draft");
  assert.equal(find("button", "Create local commit"),undefined);
  const evidence = {run_id:"one",outcome:"passed",command:["node","--test"],paths:["tests/a.test.js"],base:"def123"};
  answers = [{approval:"commit",next_step:"commit",evidence,output:"1 passed",outcome:"passed",branch:"codex/one",message:"test: cover limit"}];
  await find("button","Run test and save result").onclick();
  assert.equal(requests.at(-1).body.approval,"run");
  assert.equal(find("button", "Push branch to origin"),undefined);
  answers = [{approval:"push",next_step:"push",destination:"https://example.org/fork.git",evidence:{...evidence,commit:"abc123"},branch:"codex/one",commit:"abc123"}];
  await find("button","Create local commit").onclick();
  assert.equal(requests.at(-1).body.approval,"commit");
  assert.ok(find("code","abc123"));
  assert.match(text(context.dialog),/unpublished ancestor commits/);
  assert.ok(text(context.dialog).includes("https://example.org/fork.git"));
  answers = [{branch:"codex/one",commit:"abc123",pushed:true}];
  await find("button","Push branch to origin").onclick();
  assert.equal(requests.at(-1).body.approval,"push");
  assert.equal(find("button","Push branch to origin"),undefined);
  assert.match(text(context.dialog),/Pushed codex/);

  const saved = {title: "Old title", goal: "Goal", current_state: "State", decisions: [], changes: [], validation: [], remaining: [], covered_turn: null};
  context.updateSummaryDialog({id: "task", summary: saved}, () => {});
  const summaryInput = find("textarea");
  const summarySubmit = find("button", "Generate proposal");
  summaryInput.value = "Preserve this context too.";
  answers = [{token: "summary-first", prompt_chars: 10}, {current_summary: saved, proposal: {...saved, title: "New title"}, covered_turn: null, domain_suggestions: []}];
  await summarySubmit.onclick();
  assert.equal(summarySubmit.textContent, "Apply summary");
  answers = [recovery("The saved summary changed.")];
  await summarySubmit.onclick();
  assert.equal(summarySubmit.textContent, "Generate again");
  assert.equal(summaryInput.value, "Preserve this context too.");
  assert.equal(requests.filter(request => request.path.endsWith("summary/preview")).at(-1).body.reassess, undefined);
  answers = [{token: "summary-second", prompt_chars: 10}, {current_summary: saved, proposal: saved, covered_turn: null, domain_suggestions: [{id: "r", reason: "Refunds."}]}];
  await summarySubmit.onclick();
  assert.equal(summarySubmit.textContent, "Generate again");
  assert.match(text(context.dialog), /No changes proposed/);
  assert.equal(find("button", "Apply summary"), undefined);
  // Without a summary change, Edit domains saves the suggestions.
  assert.match(text(context.dialog), /Use Edit domains to save them/);
  assert.equal(find("input"), undefined);

  context.updateSummaryDialog({id: "task", summary: saved}, () => {});
  const domainSubmit = find("button", "Generate proposal");
  answers = [{token: "domains", prompt_chars: 10}, {current_summary: saved, proposal: {...saved, title: "New title"}, covered_turn: null, domain_suggestions: [{id: "r", reason: "Refunds."}]}];
  await domainSubmit.onclick();
  assert.match(text(context.dialog), /Suggested domains/);
  find("input").checked = true;
  answers = [{task: {}}, {confirmed_domains: ["r"]}];
  await domainSubmit.onclick();
  assert.equal(JSON.stringify(requests.at(-1)), JSON.stringify({path: "tasks/domains", body: {task: "task", scopes: ["r"]}}));
  assert.equal(text(context.dialog).includes("The summary was saved."), true);

  context.recordAssistanceDialog({id: 42, status: "active", record_version: "old"}, () => false, {revision: true, reload() {}});
  answers = [{token: "revision", agent:"Codex", prompt_chars: 10}, {...assessment,
    original: {...proposal, text: current.text}, proposal: {...proposal, evidence: "Extra evidence"}}];
  await find("button", "Ask Codex").onclick();
  assert.ok(find("h3", "Missing evidence"));
  assert.ok(find("h3", "Open questions"));
  const boxes = walk(context.dialog).filter(node => node.attrs["aria-label"]?.startsWith("Apply "));
  assert.equal(boxes.length, 2);
  boxes[1].checked = false;
  walk(context.dialog).find(n => n.attrs["aria-label"] === "Proposed Claim").value = "My correction.";
  answers = [{record: {id: 43, status: "candidate", revision_of: 42}}];
  await find("button", "Create revision candidate").onclick();
  assert.equal(requests.at(-1).body.fields.join(","), "text");
  assert.equal(requests.at(-1).body.edits.text, "My correction.");
  assert.ok(find("button", "Review revision candidate"));
  assert.match(text(context.dialog), /original remains active/);

  context.recordAssistanceDialog({id:42, status:"active", user_note:"My hint"}, () => false);
  const include = find("input");
  assert.ok(!include.checked);
  include.checked = true;
  answers = [{token:"note",agent:"Codex"}, {...assessment, proposal:null}];
  await find("button","Ask Codex").onclick();
  assert.equal(requests.at(-2).body.expected_note, "My hint");
  assert.match(text(context.dialog), /Read the test/);
  assert.ok(find("button","Close"));
  await find("button","Ask again").onclick();
  assert.equal(include.checked, false);

  const diff = context.proposalComparison({text: "Old", evidence: "Same"}, {text: "New", evidence: "Same"}, [["text", "Claim"], ["evidence", "Evidence"]]);
  assert.equal(diff.changed, 1);
  assert.match(text(diff.node), /Unchanged fields \(1\)/);
  assert.equal(walk(diff.node).find(node => node.tag === "details").attrs.open, undefined);
  const history = context.recordReviewHistory({text: "Current content must not replace history", review_history: [
    {event: "recommendation", accept: true, evidence: "Reason", record_version: "old", record_snapshot: {status: "candidate", kind: "fact", scopes: "[]", text: "Original assessed claim", evidence: "Original evidence", proposed_example: null, example: null, proposed_check: null}},
    {event: "rejected", evidence: "Legacy reason", record_snapshot: null}
  ]});
  assert.match(text(history), /Original assessed claim/);
  assert.match(text(history), /Assessed content is unavailable/);
  assert.doesNotMatch(text(history), /Current content must not replace history/);
  context.fetch = async () => ({ok: false, status: 403, json: async () => ({error: "Expired", code: "proposal_expired", recover: "regenerate"})});
  await assert.rejects(context.api("test"), error => error.code === "proposal_expired" && error.recover === "regenerate");
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(
            [node, "-e", script], input=source, text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_review_refresh_never_binds_new_version_to_old_content(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is required to check JavaScript view behavior.")
        source = self.request("GET", "app.js").body.decode()
        script = r"""
const vm = require("node:vm");
const source = require("node:fs").readFileSync(0, "utf8");
const context = vm.createContext({document: {addEventListener() {}}});
vm.runInContext(source, context);
vm.runInContext("state.judge = \"Codex\";", context);
vm.runInContext("h = (tag, attrs, ...children) => ({tag, attrs, children}); let reloads = 0; render = () => {reloads++;}; say = () => {};", context);
const record = {record_version: "old", text: "Visible claim"};
let replacements = 0;
const slot = {replaceChildren() {replacements++;}};
const reloaded = context.refreshReviewedCandidate(record, {record_version: "new", text: "Changed claim"}, slot);
const stale = {accept: true, evidence: "Earlier evidence", stale: true, record_version: "old"};
const notes = context.reviewNotes({...record, proposed_review: stale});
const sameRecord = {record_version: "same", text: "Stable claim"};
context.refreshReviewedCandidate(sameRecord, {...sameRecord, proposed_review: stale}, slot);
process.stdout.write(JSON.stringify({record, reloaded, reloads: vm.runInContext("reloads", context), replacements, notes}));
"""
        result = subprocess.run(
            [node, "-e", script],
            input=source,
            text=True,
            capture_output=True,
            check=True,
        )
        rendered = json.loads(result.stdout)
        self.assertTrue(rendered["reloaded"])
        self.assertEqual(rendered["reloads"], 1)
        self.assertEqual(
            rendered["record"], {"record_version": "old", "text": "Visible claim"}
        )
        self.assertEqual(rendered["replacements"], 1)
        self.assertIn("Earlier Codex recommendation", json.dumps(rendered["notes"]))

    def record_assistance_preview(self, memory, mode="improve"):
        preview = self.api(
            "POST",
            f"records/{memory}/assistance/preview",
            {
                "mode": mode,
                "additional_context": "Preserve the refund boundary.",
            },
        )
        self.assertEqual(preview.status, 200, preview.body)
        return {"token": preview.json()["token"]}

    def record_improvement(self):
        return {
            "text": "Refunds round down to cents.",
            "evidence": "The boundary test demonstrates rounding.",
            "example": "10.005 becomes 10.00.",
            "check": self.marking(),
        }

    def test_combined_assessment_uses_only_confirmed_excerpts(self) -> None:
        mid = self.candidate("REFUND_LIMIT controls the refund deadline.")
        path = f"records/{mid}/assistance/"
        for name in (
            "refunds.py",
            "test_refunds.py",
            "policy.md",
            "defaults.toml",
            "secrets.json",
        ):
            (self.root / name).write_text(f"REFUND_LIMIT = 42 # {name} example")
            subprocess.run(["git", "-C", str(self.root), "add", name], check=True)
        commit(self.root)
        (self.root / "refunds.py").write_text("REFUND_LIMIT = 999")
        request = {"mode": "assess"}
        self.assertNotIn(
            "REFUND_LIMIT = 42",
            self.api("POST", path + "preview", request).json()["prompt"],
        )
        self.assertEqual(
            self.api(
                "POST", path + "preview", {**request, "include_repository": 1}
            ).status,
            400,
        )
        preview = self.api(
            "POST", path + "preview", {**request, "include_repository": True}
        ).json()
        prompt = preview["prompt"]
        for name in ("refunds.py", "test_refunds.py", "policy.md", "defaults.toml"):
            self.assertIn(name + " example", prompt)
        self.assertNotIn("secrets.json", prompt)
        self.assertNotIn("REFUND_LIMIT = 999", prompt)
        token = {"token": preview["token"]}
        reply = {
            "review": {
                "decision": "needs_verification",
                "reason": "Missing assertion.",
                "evidence": "Only a default.",
                "questions": "",
                "missing_evidence": "Boundary test.",
            },
            "comparison": "No related memory.",
            "verification": "Check day 42.",
            "proposal": self.record_improvement(),
        }
        with patch(
            "mem_construct.agents.infrastructure.record_improvement.run_agent",
            return_value=json.dumps(reply),
        ) as model:
            result = self.api("POST", path + "generate", token)
            self.assertEqual(result.status, 200, result.body)
            self.assertTrue(result.json()["review"]["needs_verification"])
            self.assertEqual(
                result.json(), self.api("POST", path + "generate", token).json()
            )
            model.assert_called_once()
            self.assertEqual(model.call_args.args[1], prompt)
        candidate = self.s.candidates()[0]
        self.assertTrue(candidate["proposed_review"]["needs_verification"])
        self.assertFalse(candidate["proposed_review"]["accept"])
        self.assertEqual(candidate["review_history"][-1]["review_head"], self.s.head())
        self.assertEqual(
            self.api(
                "POST",
                path + "apply",
                {**token, "fields": ["text"], "edits": {"example": "oops"}},
            ).status,
            400,
        )
        applied = self.api(
            "POST",
            path + "apply",
            {**token, "fields": ["text"], "edits": {"text": "Updated deadline."}},
        )
        self.assertEqual(applied.json()["record"]["text"], "Updated deadline.")
        self.assertEqual(self.s.inspect(mid)["status"], "candidate")
        self.assertFalse(self.marker.exists())

    def verification_preview(
        self, memory: int, include: bool = True
    ) -> tuple[str, dict]:
        prefix = f"records/{memory}/assistance/"
        request = {"mode": "assess", "include_repository": include}
        preview = self.api("POST", prefix + "preview", request)
        self.assertEqual(preview.status, 200, preview.body)
        token = {"token": preview.json()["token"]}
        reply = {
            "review": {
                "decision": "needs_verification",
                "reason": "No assertion.",
                "evidence": "Only source.",
            },
            "comparison": "No related memory.",
            "verification": "Check the limit.",
            "proposal": None,
        }
        with patch(
            "mem_construct.agents.infrastructure.record_improvement.run_agent",
            return_value=json.dumps(reply),
        ):
            reviewed = self.api("POST", prefix + "generate", token)
            self.assertEqual(reviewed.status, 200, reviewed.body)
        return prefix + "test/", token

    def verification_draft(self, memory: int, limit: int = 42) -> tuple[str, dict]:
        path, token = self.verification_preview(memory)
        preview = self.api("POST", path + "preview", token)
        self.assertEqual(preview.status, 200, preview.body)
        self.assertIn("REFUND_LIMIT = 42", preview.json()["prompt"])
        body = {**token, "approval": preview.json()["approval"]}
        self.assertEqual(self.api("POST", path + "run", body).status, 400)
        draft = {
            "reason": "Check the boundary.",
            "runner": "unittest",
            "files": [
                {
                    "path": "tests/test_limit.py",
                    "content": "import unittest\nfrom refunds import REFUND_LIMIT\nclass TestLimit(unittest.TestCase):\n    def test_limit(self):\n        self.assertEqual(REFUND_LIMIT, "
                    + str(limit)
                    + ")\n",
                },
                {"path": "tests/fixtures/limits.json", "content": "[42]"},
            ],
        }
        with patch(
            "mem_construct.agents.infrastructure.verification.run_agent",
            return_value=json.dumps(draft),
        ) as model:
            response = self.api("POST", path + "generate", body)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(model.call_args.args[1], preview.json()["prompt"])
        self.assertIn("+import unittest", response.json()["diff"])
        self.assertFalse((self.root / "tests").exists())
        return path, {**token, "approval": response.json()["approval"]}

    def prepare_limit(self) -> int:
        (self.root / "refunds.py").write_text("REFUND_LIMIT = 42\n")
        subprocess.run(["git", "-C", str(self.root), "add", "refunds.py"], check=True)
        commit(self.root)
        return self.candidate("REFUND_LIMIT is 42.")

    def test_verification_approvals_isolate_run_commit_and_push(self) -> None:
        memory = self.prepare_limit()

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-C", str(self.root), *args], text=True
            ).strip()

        head = git("rev-parse", "HEAD")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        remote = self.base / "remote.git"
        git("init", "--bare", "-q", str(remote))
        git("remote", "add", "origin", str(remote))
        (self.root / "refunds.py").write_text("REFUND_LIMIT = 100\n")
        git("add", "refunds.py")
        (self.root / "README.md").write_text("Local notes.")
        status = git("status", "--porcelain")
        path, body = self.verification_draft(memory)
        self.assertEqual(
            self.api("POST", path + "run", {**body, "command": ["echo"]}).status, 400
        )
        self.assertEqual(self.api("POST", path + "commit", body).status, 400)
        run = self.api("POST", path + "run", body)
        self.assertEqual(run.status, 200, run.body)
        self.assertEqual(run.json()["outcome"], "passed", run.body)
        self.assertEqual(self.api("POST", path + "run", body).json(), run.json())
        self.assertEqual(len(self.s.verification_runs(memory)), 1)
        self.assertFalse(git("branch", "--list", "codex/*"))
        approval = {**body, "approval": run.json()["approval"]}
        self.assertEqual(self.api("POST", path + "push", approval).status, 400)
        with patch.object(
            Store, "save_verification_run", side_effect=sqlite3.OperationalError("busy")
        ):
            interrupted = self.api("POST", path + "commit", approval)
            self.assertEqual(interrupted.status, 500)
            self.assertIn("Git created", interrupted.json()["error"])
            created = git("rev-parse", run.json()["branch"])
        saved = self.api("POST", path + "commit", approval)
        self.assertEqual(saved.json()["commit"], created)
        self.assertEqual(saved.json()["destination"], str(remote))
        self.assertEqual(saved.status, 200, saved.body)
        self.assertEqual(
            self.api("POST", path + "commit", approval).json(), saved.json()
        )
        sha = saved.json()["commit"]
        branch = saved.json()["branch"]
        self.assertEqual(git("rev-parse", sha + "^"), head)
        self.assertEqual(
            git("diff", "--name-only", head, sha).splitlines(),
            ["tests/fixtures/limits.json", "tests/test_limit.py"],
        )
        self.assertEqual(git("rev-parse", "HEAD"), head)
        self.assertEqual(git("status", "--porcelain"), status)
        self.assertEqual(self.s.candidates()[0]["verification_runs"][0]["commit"], sha)
        self.assertFalse(git("ls-remote", "--heads", "origin"))
        git("remote", "set-url", "origin", str(self.base / "other.git"))
        refused = self.api(
            "POST", path + "push", {**body, "approval": saved.json()["approval"]}
        )
        self.assertEqual(refused.status, 400)
        git("remote", "set-url", "origin", str(remote))
        push = self.api(
            "POST", path + "push", {**body, "approval": saved.json()["approval"]}
        )
        self.assertEqual(push.status, 200, push.body)
        self.assertEqual(
            git("ls-remote", "--heads", "origin"), sha + "\trefs/heads/" + branch
        )
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")
        self.assertFalse(self.s.stored_checks())

    def test_retry_after_head_moves_only_attaches_the_existing_commit(self) -> None:
        memory = self.prepare_limit()
        path, body = self.verification_draft(memory)
        run = self.api("POST", path + "run", body).json()
        approval = {**body, "approval": run["approval"]}
        with patch(
            "mem_construct.ui.application.verification.commit_test",
            return_value="a" * 40,
        ) as create:
            with patch.object(
                Store,
                "save_verification_run",
                side_effect=sqlite3.OperationalError("busy"),
            ):
                self.assertEqual(
                    self.api("POST", path + "commit", approval).status, 500
                )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.root),
                    "-c",
                    "user.name=t",
                    "-c",
                    "user.email=t@example.com",
                    "commit",
                    "-qm",
                    "change",
                    "--allow-empty",
                ],
                check=True,
            )
            saved = self.api("POST", path + "commit", approval)
            self.assertEqual(saved.status, 200, saved.body)
            self.assertTrue(saved.json()["head_changed"])
            self.assertEqual(saved.json()["next_step"], "")
            create.assert_called_once()
            self.assertEqual(self.s.verification_runs(memory)[0]["commit"], "a" * 40)

    def test_test_preview_gets_the_full_approval_period(self) -> None:
        memory = self.prepare_limit()
        path, token = self.verification_preview(memory)
        pending = self.server.pending_record_assistance[token["token"]]
        pending["expires"] = time.monotonic() + 30
        before = time.monotonic()
        preview = self.api("POST", path + "preview", token)
        self.assertEqual(preview.status, 200, preview.body)
        self.assertGreaterEqual(
            pending["expires"], before + server_module.CONFIRMATION_SECONDS
        )

    def test_push_preview_shows_the_push_url_without_credentials(self) -> None:
        memory = self.prepare_limit()
        path, body = self.verification_draft(memory)
        run = self.api("POST", path + "run", body).json()
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "remote",
                "add",
                "origin",
                "https://example.org/original.git",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "remote",
                "set-url",
                "--push",
                "origin",
                "https://example-user:placeholder@example.org:8080/fork.git?key=hidden#private",
            ],
            check=True,
        )
        with patch(
            "mem_construct.ui.application.verification.commit_test",
            return_value="a" * 40,
        ):
            saved = self.api(
                "POST", path + "commit", {**body, "approval": run["approval"]}
            )
        self.assertEqual(
            saved.json()["destination"], "https://example.org:8080/fork.git"
        )
        for value in ("example-user", "placeholder", "hidden", "private"):
            self.assertNotIn(value, json.dumps(saved.json()))

    def test_changed_memory_after_commit_reports_the_unattached_branch(self) -> None:
        memory = self.prepare_limit()
        path, body = self.verification_draft(memory)
        run = self.api("POST", path + "run", body).json()

        def changed(*args: object) -> str:
            with closing(Store(self.root, self.base / "state", vectors=False)) as other:
                other.edit(memory, "scope", scopes=["b"])
            return "a" * 40

        with patch(
            "mem_construct.ui.application.verification.commit_test", side_effect=changed
        ):
            saved = self.api(
                "POST", path + "commit", {**body, "approval": run["approval"]}
            )
        error = saved.json()["error"]
        self.assertIn("a" * 40, error)
        self.assertIn(run["branch"], error)
        self.assertIn("memory changed", error)
        self.assertNotIn("retry", error.lower())
        self.assertIsNone(self.s.verification_runs(memory)[0]["commit"])

    def test_verification_requires_repository_approval_and_current_head(self) -> None:
        memory = self.prepare_limit()
        path, token = self.verification_preview(memory, False)
        self.assertEqual(self.api("POST", path + "preview", token).status, 400)
        path, body = self.verification_draft(memory)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-qm",
                "change",
                "--allow-empty",
            ],
            check=True,
        )
        with patch("mem_construct.ui.application.verification.run_test") as execute:
            self.assertEqual(self.api("POST", path + "run", body).status, 400)
            execute.assert_not_called()

    def test_verification_refuses_a_changed_memory(self) -> None:
        memory = self.prepare_limit()
        path, body = self.verification_draft(memory)
        self.s.edit(memory, "forget")
        with patch("mem_construct.ui.application.verification.run_test") as execute:
            self.assertEqual(self.api("POST", path + "run", body).status, 400)
            execute.assert_not_called()

    def test_failed_verification_never_authorizes_a_commit(self) -> None:
        memory = self.prepare_limit()
        path, body = self.verification_draft(memory, 41)
        result = self.api("POST", path + "run", body)
        self.assertEqual(result.status, 200, result.body)
        self.assertIn("AssertionError", result.json()["output"])
        self.assertEqual(result.json()["next_step"], "")
        self.assertEqual(self.api("POST", path + "commit", body).status, 400)
        self.assertEqual(self.s.verification_runs(memory)[0]["outcome"], "failed")
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_assessment_includes_only_current_draft_validation(self) -> None:
        mid = self.candidate()
        path = f"records/{mid}/assistance/preview"
        run = self.s.claim_summary_draft("old")
        summary = {**self.refund_summary(), "validation": ["Day 42 passed."]}
        self.s.save_summary_draft("old", run, summary, 0, None, [])
        prompt = self.api("POST", path, {"mode": "assess"}).json()["prompt"]
        self.assertIn("Day 42 passed.", prompt)
        self.assertIn("unapproved", prompt)
        self.s.update_task_summary("old", self.refund_summary(), None)
        self.assertNotIn(
            "Day 42 passed.",
            self.api("POST", path, {"mode": "assess"}).json()["prompt"],
        )

    def test_assessment_rechecks_the_commit_on_retry_and_apply(self) -> None:
        mid = self.candidate()
        token = self.record_assistance_preview(mid, "assess")
        path = f"records/{mid}/assistance/"
        reply = {
            "review": {
                "decision": "accept",
                "reason": "Confirmed.",
                "evidence": "Exact test.",
            },
            "comparison": "No matches.",
            "verification": "Check the limit.",
            "proposal": self.record_improvement(),
        }
        with patch(
            "mem_construct.agents.infrastructure.record_improvement.run_agent",
            return_value=json.dumps(reply),
        ) as model:
            self.assertEqual(self.api("POST", path + "generate", token).status, 200)
            commit(self.root)
            for operation in ("generate", "apply"):
                response = self.api("POST", path + operation, token)
                self.assertEqual(response.status, 400, operation)
                self.assertEqual(response.json()["recover"], "regenerate")
            model.assert_called_once()
        self.assertEqual(self.s.inspect(mid)["text"], "Refunds round down.")

    def test_assessment_detects_new_commits(self) -> None:
        mid = self.candidate()
        token = self.record_assistance_preview(mid, "assess")
        self.s.propose_review(mid, True, "Checked.", review_head=self.s.head())
        commit(self.root)
        review = self.s.candidates()[0]["proposed_review"]
        self.assertTrue(review["repository_changed"])
        self.assertTrue(review["stale"])
        with patch(
            "mem_construct.agents.infrastructure.record_improvement.run_agent"
        ) as model:
            result = self.api("POST", f"records/{mid}/assistance/generate", token)
            self.assertEqual(result.status, 400)
            model.assert_not_called()
        refused = self.api(
            "POST",
            f"records/{mid}/verify",
            {"proof": "Accepted the judge recommendation: Checked."},
        )
        self.assertEqual(refused.status, 400)

    def test_assistance_preview_and_read_only_actions(self) -> None:
        mid = self.candidate("Refunds expire after 30 days.")
        self.record("Refunds expire after 60 days.", "r")
        path = f"records/{mid}/assistance/"
        version = self.s.inspect(mid)["record_version"]
        note = "Local hint from reviewer."
        self.s.save_recall_note(mid, note, "", version)
        advice = {
            "recommendation": "Compare both deadlines.",
            "missing_evidence": "Contract.",
            "questions": "Which policy applies?",
        }
        for invalid in ("true", 1, None):
            self.assertEqual(
                self.api(
                    "POST",
                    path + "preview",
                    {"mode": "compare", "include_note": invalid},
                ).status,
                400,
            )
        stale = {"mode": "review", "include_note": True, "expected_note": "An old note"}
        self.assertEqual(self.api("POST", path + "preview", stale).status, 400)
        for status in ("candidate", "active"):
            if status == "active":
                self.s.edit(mid, "verify", "Checked.")
                self.s.save_check(mid, ["make", "test-refund"])
            original = self.s.inspect(mid)
            for mode in ("compare", "verify"):
                with self.subTest(status=status, mode=mode):
                    request = {"mode": mode}
                    if mode == "verify":
                        request["include_note"] = True
                    preview = self.api("POST", path + "preview", request).json()
                    prompt = preview["prompt"]
                    self.assertEqual(note in prompt, mode == "verify")
                    self.assertIn("60 days", prompt)
                    self.assertEqual("test-refund" in prompt, status == "active")
                    token = {"token": preview["token"]}
                    with patch(
                        "mem_construct.agents.infrastructure.judge.run_agent",
                        return_value=json.dumps(advice),
                    ) as model:
                        result = self.api("POST", path + "generate", token)
                        self.assertEqual(result.json(), {"advice": advice})
                        self.assertEqual(
                            self.api("POST", path + "generate", token).json(),
                            result.json(),
                        )
                        model.assert_called_once()
                        self.assertEqual(model.call_args.args[1], prompt)
                    self.assertEqual(
                        self.api("POST", path + "apply", token).status, 409
                    )
                    self.assertEqual(self.s.inspect(mid), original)
        before = self.s.record_review_history(mid)
        token = self.record_assistance_preview(mid, "review")
        review = {
            "decision": "reject",
            "reason": "Ambiguous.",
            "evidence": "Policy.",
            "missing_evidence": "Contract.",
            "questions": "When?",
        }
        with patch(
            "mem_construct.agents.infrastructure.judge.run_agent",
            return_value=json.dumps(review),
        ):
            result = self.api("POST", path + "generate", token).json()
        self.assertEqual(result["review"]["questions"], "When?")
        self.assertEqual(self.s.record_review_history(mid), before)
        self.assertEqual(self.s.inspect(mid), original)

    def test_apply_only_selected_fields_on_candidates_and_revisions(self) -> None:
        mid = self.candidate(example="Original example.", check=PASS)
        path = f"records/{mid}/assistance/"
        for status in ("candidate", "active"):
            if status == "active":
                self.s.edit(mid, "verify", "Reviewed.", example="Verified example.")
                self.s.save_check(mid, ["make", "test-refund"])
            original = self.s.inspect(mid)
            token = self.record_assistance_preview(mid)
            reply = {
                **self.record_improvement(),
                "missing_evidence": "More cases.",
                "questions": "Which currency?",
            }
            with patch(
                "mem_construct.agents.infrastructure.record_improvement.run_agent",
                return_value=json.dumps(reply),
            ):
                generated = self.api("POST", path + "generate", token).json()
            self.assertEqual(generated["feedback"]["questions"], "Which currency?")
            for invalid in ([], ["id"], "text", [True]):
                self.assertEqual(
                    self.api(
                        "POST", path + "apply", {**token, "fields": invalid}
                    ).status,
                    400,
                )
            field = "text" if status == "candidate" else "evidence"
            applied = self.api(
                "POST", path + "apply", {**token, "fields": [field]}
            ).json()["record"]
            self.assertEqual(applied[field], reply[field])
            self.assertEqual(applied["status"], "candidate")
            self.assertEqual(
                applied["proposed_example"], generated["original"]["example"]
            )
            self.assertEqual(applied["proposed_check"], generated["original"]["check"])
            self.assertFalse(self.marker.exists())
            if status == "active":
                self.assertEqual(self.s.inspect(mid), original)
                self.assertEqual(applied["revision_of"], mid)
                self.assertEqual(applied["proposed_check"], ["make", "test-refund"])
            else:
                self.assertEqual(applied["evidence"], original["evidence"])

    def test_record_improvement_waits_for_apply_and_stays_candidate(self):
        memory = self.candidate()
        other = self.candidate("Another claim.")
        original = self.s.inspect(memory)["text"]
        body = self.record_assistance_preview(memory)
        self.assertEqual(
            self.api("POST", f"records/{memory}/assistance/apply", body).status, 409
        )
        with patch(
            "mem_construct.ui.interface.handler.run_record_improvement",
            return_value=self.record_improvement(),
        ) as generate:
            generated = self.api("POST", f"records/{memory}/assistance/generate", body)
        self.assertEqual(generated.status, 200, generated.body)
        self.assertIn("Preserve the refund boundary.", generate.call_args.args[1])
        self.assertEqual(self.s.inspect(memory)["text"], original)
        self.assertFalse(self.marker.exists())
        self.assertEqual(
            self.api("POST", f"records/{other}/assistance/apply", body).status, 403
        )
        applied = self.api(
            "POST",
            f"records/{memory}/assistance/apply",
            {**body, "proposal": {"text": "Injected"}},
        )
        self.assertEqual(applied.status, 200, applied.body)
        self.assertEqual(
            applied.json()["record"]["text"], self.record_improvement()["text"]
        )
        self.assertEqual(applied.json()["record"]["status"], "candidate")
        self.assertIsNone(applied.json()["record"]["proof"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(
            self.api("POST", f"records/{memory}/assistance/apply", body).json(),
            applied.json(),
        )

    def test_record_improvement_refuses_changed_version(self):
        memory = self.candidate()
        body = self.record_assistance_preview(memory)
        with patch(
            "mem_construct.ui.interface.handler.run_record_improvement",
            return_value=self.record_improvement(),
        ):
            self.assertEqual(
                self.api("POST", f"records/{memory}/assistance/generate", body).status,
                200,
            )
        self.s.edit(memory, "scope", scopes=["s"])
        refused = self.api("POST", f"records/{memory}/assistance/apply", body)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(self.s.inspect(memory)["text"], "Refunds round down.")

    def test_repeat_reviews_keep_history_without_accepting_the_candidate(self):
        memory = self.candidate()
        for accept in (False, True):
            body = self.record_assistance_preview(memory, "review")
            with patch(
                "mem_construct.ui.interface.handler.run_record_judge",
                return_value={
                    "accept": accept,
                    "reason": "The supplied evidence decides it.",
                    "evidence": "Checked supplied evidence.",
                },
            ) as judge:
                response = self.api(
                    "POST", f"records/{memory}/assistance/generate", body
                )
                self.assertEqual(response.status, 200, response.body)
                self.assertEqual(
                    self.api(
                        "POST", f"records/{memory}/assistance/generate", body
                    ).json(),
                    response.json(),
                )
                judge.assert_called_once()
            self.assertEqual(
                self.api("POST", f"records/{memory}/assistance/apply", body).status, 409
            )
        record = self.api("GET", f"records/{memory}").json()
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(
            [item["accept"] for item in record["review_history"]], [False, True]
        )
        accepted = self.api(
            "POST",
            f"records/{memory}/verify",
            {
                "proof": "I independently checked the refund boundary.",
                "record_version": record["record_version"],
            },
        )
        self.assertEqual(accepted.status, 200, accepted.body)
        history = self.api("GET", f"records/{memory}").json()["review_history"]
        self.assertEqual(history[-1]["event"], "accepted")

    def test_record_review_is_stale_if_content_changes_during_generation(self):
        memory = self.candidate()
        body = self.record_assistance_preview(memory, "review")

        def concurrent_edit(codex, prompt):
            with self.server.open_store(self.digest, vectors=False) as store:
                store.edit(memory, "scope", scopes=["s"])
            return {
                "accept": True,
                "reason": "The earlier evidence supported the claim.",
                "evidence": "Earlier evidence supported the claim.",
            }

        with patch(
            "mem_construct.ui.interface.handler.run_record_judge",
            side_effect=concurrent_edit,
        ):
            result = self.api("POST", f"records/{memory}/assistance/generate", body)
        self.assertEqual(result.status, 200, result.body)
        self.assertTrue(result.json()["review"]["stale"])
        self.assertEqual(result.json()["record"]["status"], "candidate")

    def test_late_review_does_not_mix_old_questions_with_a_new_decision(self) -> None:
        memory = self.candidate()
        body = self.record_assistance_preview(memory, "review")
        self.s.edit(memory, "scope", scopes=["s"])
        self.s.propose_review(memory, True, "Confirmed the new scope.")
        late = {
            "accept": False,
            "reason": "The original scope was unclear.",
            "evidence": "Unknown scope.",
            "missing_evidence": "Domain owner.",
            "questions": "Which domain?",
        }
        with patch(
            "mem_construct.ui.interface.handler.run_record_judge", return_value=late
        ):
            response = self.api("POST", f"records/{memory}/assistance/generate", body)
        review = response.json()["review"]
        self.assertTrue(review["retained_current"])
        self.assertNotIn("questions", review)
        self.assertNotIn("missing_evidence", review)

    def test_record_generation_retry_and_full_review_window(self):
        memory = self.candidate()
        with patch(
            "mem_construct.ui.interface.server.time.monotonic", return_value=100.0
        ) as clock:
            body = self.record_assistance_preview(memory)
            with patch(
                "mem_construct.ui.interface.handler.run_record_improvement",
                side_effect=RuntimeError("Generator failed."),
            ):
                self.assertEqual(
                    self.api(
                        "POST", f"records/{memory}/assistance/generate", body
                    ).status,
                    500,
                )

            def slow_generation(codex, prompt):
                clock.return_value = 710.0
                return self.record_improvement()

            with patch(
                "mem_construct.ui.interface.handler.run_record_improvement",
                side_effect=slow_generation,
            ) as generate:
                self.assertEqual(
                    self.api(
                        "POST", f"records/{memory}/assistance/generate", body
                    ).status,
                    200,
                )
                self.assertEqual(
                    self.api(
                        "POST", f"records/{memory}/assistance/generate", body
                    ).status,
                    200,
                )
                generate.assert_called_once()
            clock.return_value = 800.0
            self.assertEqual(
                self.api("POST", f"records/{memory}/assistance/apply", body).status, 200
            )

    def test_stale_displayed_record_cannot_be_verified_or_checked(self):
        memory = self.candidate(check=self.marking())
        version = self.s.inspect(memory)["record_version"]
        preview = self.api(
            "GET", f"records/{memory}/check?purpose=proposed&record_version={version}"
        ).json()
        self.s.edit(memory, "scope", scopes=["s"])
        verify = self.api(
            "POST",
            f"records/{memory}/verify",
            {"proof": "Checked an old version.", "record_version": version},
        )
        self.assertEqual(verify.status, 400, verify.body)
        checked = self.api(
            "POST",
            f"records/{memory}/check",
            {
                "purpose": "proposed",
                "command": preview["command"],
                "confirmation": preview["confirmation"],
            },
        )
        self.assertEqual(checked.status, 409, checked.body)
        self.assertFalse(self.marker.exists())

    def test_passing_check_cannot_activate_a_changed_candidate(self):
        memory = self.candidate(check=PASS)
        preview = self.api("GET", f"records/{memory}/check?purpose=proposed").json()

        def concurrent_edit(command, root):
            with self.server.open_store(self.digest, vectors=False) as store:
                store.edit(memory, "scope", scopes=["s"])
            return {"exit_code": 0, "output": "Passed.", "truncated": False}

        with patch(
            "mem_construct.ui.interface.handler.run_command",
            side_effect=concurrent_edit,
        ):
            checked = self.api(
                "POST",
                f"records/{memory}/check",
                {
                    "purpose": "proposed",
                    "command": preview["command"],
                    "confirmation": preview["confirmation"],
                },
            )
        self.assertEqual(checked.status, 200, checked.body)
        self.assertFalse(checked.json()["verified"])
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_record_judge_request_needs_a_one_time_confirmation(self):
        log, codex = self.base / "codex-log.json", self.base / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, log=str(log)))
        codex.chmod(0o700)
        memory = self.s.submit("new", "A claim that waits.", "Seen in a test.")["id"]
        other = self.s.submit("new", "Another claim.", "Seen in a test.")["id"]
        answer = json.dumps(
            {"decision": "accept", "reason": "A test ran.", "evidence": "The test ran."}
        )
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
            body = {"confirmation": preview["confirmation"]}
            reply = self.api("POST", f"records/{memory}/judge", body)
            self.assertEqual(reply.status, 200, reply.body)
            self.assertTrue(reply.json()["accept"])
            self.assertEqual(reply.json()["evidence"], "The test ran.")
            self.assertFalse(reply.json()["stale"])
            self.assertEqual(self.api("GET", f"records/{memory}/judge").status, 200)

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

    def test_tasks_omit_assessments(self) -> None:
        projects = self.request("GET", "api/projects").json()
        self.assertEqual(projects[0]["pending_verdicts"], 0)
        tasks = self.api("GET", "tasks").json()
        task = next(t for t in tasks if t["id"] == "new")
        for field in ("proposed_verdict", "verdict_history", "verdict"):
            self.assertNotIn(field, task)

    def test_metric_period_excludes_older_and_undated_deliveries(self) -> None:
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        recent = self.api("GET", "metrics?days=7").json()
        self.assertEqual(recent["stats"][0]["id"], memory)
        self.assertEqual(recent["stats"][0]["tasks"], 1)
        self.assertTrue(
            any(event["action"] == "delivery" for event in recent["activity"])
        )
        with self.s.db:
            self.s.db.execute(
                "UPDATE lookup_dates SET created=datetime('now','-15 days')"
            )
        self.assertEqual(
            self.api("GET", "metrics?days=7").json()["stats"][0]["tasks"], 0
        )
        self.assertEqual(
            self.api("GET", "metrics?days=30").json()["stats"][0]["tasks"], 1
        )
        with self.s.db:
            self.s.db.execute("DELETE FROM lookup_dates")
        self.assertEqual(
            self.api("GET", "metrics?days=90").json()["stats"][0]["tasks"], 0
        )
        self.assertEqual(self.api("GET", "metrics").json()["stats"][0]["tasks"], 1)
        self.assertEqual(self.api("GET", "metrics?days=31").status, 400)

    def test_metrics(self):
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        reply = self.api("GET", "metrics")
        self.assertEqual(reply.status, 200)
        data = reply.json()
        self.assertEqual(data["report"]["tasks"]["total"], 2)
        self.assertNotIn("outcomes", data["report"])
        self.assertEqual(data["report"]["reminders"], {"sent": 0, "with_submission": 0})
        self.assertIn("hook_misses", data["report"]["retrieval"])
        self.assertEqual(data["report"], self.s.report())
        self.assertEqual(data["stats"], self.s.utility())
        row = next(s for s in data["stats"] if s["id"] == memory)
        self.assertEqual(row["tasks"], 1)
        self.assertNotIn("pass_rate", row)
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
        # The address opens the overview of the current repository.
        self.assertTrue(url.endswith(f"#/{self.s.folder.name}/overview"), url)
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

    def start_with_a_lifeline(
        self, stdin: int = subprocess.PIPE, path: str | None = None
    ) -> subprocess.Popen[bytes]:
        """Start memc ui as the menu bar app does: --no-browser and --stop-with-stdin."""
        environment = dict(os.environ)
        if path is not None:
            environment["PATH"] = path
        process = subprocess.Popen(
            [sys.executable, "-m", "mem_construct.cli", "--project", str(self.root)]
            + ["ui", "--no-browser", "--stop-with-stdin"],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        assert process.stdout is not None and process.stderr is not None
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        if process.stdin is not None:
            self.addCleanup(process.stdin.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def read_address(self, process: subprocess.Popen[bytes]) -> bytes:
        """Read the address line, and fail after 30 s rather than wait forever."""
        assert process.stdout is not None
        ready, _, _ = select.select([process.stdout], [], [], 30)
        self.assertTrue(ready, "memc ui printed no address")
        return process.stdout.readline()

    def test_memc_ui_stops_when_its_stdin_closes(self) -> None:
        # The menu bar app keeps this pipe open. The kernel closes it when the app exits.
        process = self.start_with_a_lifeline()
        assert process.stdin is not None
        self.assertIn(b"http://127.0.0.1:", self.read_address(process))
        self.assertIsNone(process.poll())
        process.stdin.close()
        self.assertEqual(process.wait(timeout=30), 0)

    def test_memc_ui_with_a_lifeline_makes_no_git_call_at_start(self) -> None:
        # A Git call that hangs would keep memc ui from its server and its stdin watcher.
        fake = self.base / "fake-bin"
        fake.mkdir()
        called = self.base / "git-called"
        (fake / "git").write_text(
            f'#!/bin/sh\necho called > "{called}"\nexec sleep 30\n'
        )
        (fake / "git").chmod(0o755)
        process = self.start_with_a_lifeline(
            path=f"{fake}{os.pathsep}{os.environ['PATH']}"
        )
        assert process.stdin is not None
        address = self.read_address(process)
        self.assertTrue(
            address.rstrip().endswith(b"#/projects") or b"#/" not in address
        )
        self.assertFalse(called.exists())
        process.stdin.close()
        self.assertEqual(process.wait(timeout=30), 0)

    def test_memc_ui_with_a_lifeline_still_stops_on_sigterm(self) -> None:
        # The menu bar app stops its server with SIGTERM when the user quits it.
        process = self.start_with_a_lifeline()
        self.assertIn(b"http://127.0.0.1:", self.read_address(process))
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), -signal.SIGTERM)

    def test_a_stdin_read_error_marks_the_failure_and_stops_the_server(self) -> None:
        stopped = []
        failed = threading.Event()

        class Server:
            def shutdown(self) -> None:
                stopped.append(True)

        with patch.object(server_module.os, "read", side_effect=OSError("read failed")):
            with self.assertRaises(OSError):
                stop_at_end_of_stdin(cast(UIServer, Server()), failed)
        self.assertTrue(failed.is_set(), "serve returns status 1")
        self.assertEqual(stopped, [True])

    def test_memc_ui_refuses_a_missing_report(self):
        run = subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", "ui", "--no-browser"]
            + ["--benchmark-report", str(self.base / "none.html")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 2)
        self.assertIn("does not exist", run.stderr)
