"""The project record of a store, and the HTTP handlers of memc ui, through raw requests."""

import io
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from commands import run_cli
from test_judge import FAKE_CODEX
from test_store import ProjectFixture

from mem_construct.agents.application.keep_tidy_plan import (
    tidy_plan_due,
)
from mem_construct.workspace.infrastructure.settings import JudgeAgent
from mem_construct.cli import main as cli_main
from mem_construct.agents.application.review_sources import propose_source_review
from mem_construct.agents.application.suggest_task_domains import (
    CATALOG_PROMPT_MAX_CHARS,
    count_shared_matches,
    suits_background,
)
from mem_construct.agents.infrastructure.domain_suggestions import OVERLAP_SCHEMA
from mem_construct.agents.infrastructure.install import install_repository
from mem_construct.agents.infrastructure.judge import EVIDENCE_MAX_CHARS
from mem_construct.classification.domain.catalog import DOMAIN_FIELD_LIMITS
from mem_construct.memory.application.store import SAVED_QUERY_MAX_CHARS, Store
from mem_construct.memory.domain.records import CheckVerdict, RecordChangedError
from mem_construct.memory.interface.review import reminder
from mem_construct.ui.infrastructure.projects import (
    VIEW_DEFAULTS,
    describe_project,
    list_projects,
)
from mem_construct.ui.interface import server as server_module
from mem_construct.ui.interface.background_checks import (
    CHECK_STOPPED,
    CHECK_STOPPED_BY_REQUEST,
    prepare_plan,
)
from mem_construct.ui.interface.server import UIServer, stop_at_end_of_stdin
from mem_construct.workspace.infrastructure import project as project_module
from mem_construct.workspace.infrastructure.project import (
    git_common_dir,
    PROJECT_FILE,
    read_project,
    store_folder,
)

PASS = [sys.executable, "-c", "print('1 passed')"]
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


# What the server says about a project without a background catalog check.
IDLE_CATALOG_RUN = {
    "wait": 0,
    "running": False,
    "error": None,
    "done": 0,
    "total": 0,
    "stopping": False,
}


def remembered_common_dir() -> Callable[[str | Path], Path]:
    """Return git_common_dir with one Git process for each folder.

    Each request of a server test asks for the same folder. A folder without its own
    .git asks Git each time, because it can move or become a repository.
    """
    known: dict[str, Path] = {}

    def common_dir(cwd: str | Path) -> Path:
        key = str(cwd)
        if not (Path(cwd) / ".git").exists():
            return git_common_dir(cwd)
        if key not in known:
            known[key] = git_common_dir(cwd)
        return known[key]

    return common_dir


class ServerFixture(ProjectFixture):
    def setUp(self):
        super().setUp()
        remembered = patch.object(
            project_module, "git_common_dir", remembered_common_dir()
        )
        remembered.start()
        self.addCleanup(remembered.stop)
        self.report = self.base / "report.html"
        self.report.write_text("<h1>Benchmark</h1>")
        self.server = UIServer(self.base / "state", benchmark_report=self.report)
        thread = threading.Thread(
            target=self.server.serve_forever, args=(0.01,), daemon=True
        )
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

    def stored_record(self, memory: int) -> dict:
        records = self.api("GET", "records?visibility=all").json()
        return next(r for r in records if r["id"] == memory)

    def marking(self, code: int = 0) -> list[str]:
        return [
            sys.executable,
            "-c",
            f"import sys; open({str(self.marker)!r}, 'a').write('x'); sys.exit({code})",
        ]

    def domain_health(self, *args: str) -> tuple[int, dict]:
        """Run memc domain-health in this process, so a test can replace the judge.

        Return the exit code and the printed JSON. A refused command prints no JSON.
        """
        out, err = io.StringIO(), io.StringIO()
        argv = ["memc", "--project", str(self.root), "domain-health", *args]
        code = 0
        with (
            patch.object(sys, "argv", argv),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                cli_main()
            except SystemExit as exc:
                code = int(exc.code or 0)
        if code == 0:
            return code, json.loads(out.getvalue())
        self.assertEqual(out.getvalue(), "")
        return code, {"error": err.getvalue()}

    def analyze_domains(self, recent: int = 50) -> dict:
        code, report = self.domain_health("--recent", str(recent), "--analyze", "codex")
        self.assertEqual(code, 0, report)
        return report


class HandlerTests(ServerFixture):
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

    def test_summary_draft_undo_and_discard(self) -> None:
        summary = self.refund_summary()

        def decide(action: str, started: object) -> Response:
            body = {"task": "old", "action": action, "started": started}
            return self.api("POST", "tasks/summary/draft", body)

        def listed() -> dict:
            return next(t for t in self.api("GET", "tasks").json() if t["id"] == "old")

        self.s.confirm_task_domains("old", ["s"])
        self.s.update_task_summary("old", {**summary, "goal": "Export refunds."}, None)
        run = self.s.claim_summary_draft("old")
        self.s.save_summary_draft("old", run, summary, 1, None)
        saved = listed()
        self.assertEqual(saved["summary"]["goal"], summary["goal"])
        self.assertEqual(
            saved["automatic_summary"]["previous"]["goal"], "Export refunds."
        )
        self.assertEqual(saved["confirmed_domains"], ["s"])

        for action, started in (("apply", run), ("undo", None), ("undo", True)):
            self.assertEqual(decide(action, started).status, 400)
        undone = decide("undo", run).json()
        self.assertEqual(undone["summary"]["goal"], "Export refunds.")
        self.assertIsNone(undone["automatic_summary"])
        self.assertEqual(decide("undo", run).json()["recover"], "regenerate")

        run = self.s.claim_summary_draft("old")
        self.s.fail_summary_draft("old", run, "Codex failed.")
        self.assertEqual(listed()["summary_draft"]["status"], "failed")
        self.assertIsNone(decide("discard", run).json()["summary_draft"])

        # The page saves a draft that an earlier version left for the user.
        with self.s.db:
            self.s.db.execute(
                """INSERT INTO summary_drafts(task,status,started,base_revision,proposal)
                VALUES('old','ready',1,3,?)""",
                (json.dumps(summary),),
            )
        saved = listed()
        self.assertIsNone(saved["summary_draft"])
        self.assertEqual(saved["automatic_summary"]["run"], 1)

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
        with self.summary_domains(
            [background, {"id": "missing", "reason": "Invalid ID."}]
        ):
            task = self.api("POST", "tasks/domains/suggest", {"task": "old"}).json()
            self.assertEqual(task["suggestions"], [background])

    def test_a_kept_overlap_is_listed_apart_until_its_alias_leaves(self) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))

        def health() -> dict:
            return self.api("POST", "catalog/domains/health", {}).json()

        usage = health()["usage"]
        overlaps = [overlap for row in usage.values() for overlap in row["overlaps"]]
        label = {"domain": "b", "alias": "shipping label", "also_labels": "s"}
        self.assertIn(label, overlaps)
        self.assertEqual(health()["kept_overlaps"], [])
        other = {**label, "alias": "parcel"}
        # One row that the catalog does not have refuses the whole request.
        reply = self.api("POST", "catalog/overlaps/keep", {"overlaps": [label, other]})
        self.assertEqual(reply.status, 400)
        self.assertEqual(health()["kept_overlaps"], [])
        local = {**label, "shared": False}
        reply = self.api("POST", "catalog/overlaps/keep", {"overlaps": [label]})
        self.assertEqual(reply.json(), {"kept_overlaps": [local]})
        # The catalog still has the overlap. Only the list of work changes.
        self.assertEqual(health()["usage"], usage)
        self.assertEqual(health()["kept_overlaps"], [local])
        # A second request and a row that the catalog does not have change nothing.
        self.assertEqual(
            self.api("POST", "catalog/overlaps/keep", {"overlaps": [label]}).status, 200
        )
        for body in (
            {"overlaps": []},
            {"overlaps": [{"domain": "b"}]},
            {"overlaps": [{**label, "alias": " "}]},
            {"overlaps": [{**label, "alias": 1}]},
            {"overlaps": ["b"]},
            {"overlaps": [label] * 201},
            {"overlaps": "b"},
            {},
        ):
            for decision in ("keep", "restore"):
                reply = self.api("POST", f"catalog/overlaps/{decision}", body)
                self.assertEqual(reply.status, 400, body)
        self.assertEqual(self.api("GET", "catalog/overlaps/keep").status, 404)
        self.assertEqual(health()["kept_overlaps"], [local])
        reply = self.api("POST", "catalog/overlaps/restore", {"overlaps": [label]})
        self.assertEqual(reply.json(), {"kept_overlaps": []})
        # Without its alias, a kept overlap is no overlap.
        self.api("POST", "catalog/overlaps/keep", {"overlaps": [label]})
        billing["aliases"] = []
        path.write_text(json.dumps(data))
        self.assertEqual(health()["kept_overlaps"], [])

    def test_a_shared_kept_overlap_is_in_the_catalog_file(self) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))
        label = {"domain": "b", "alias": "shipping label", "also_labels": "s"}
        name = {"domain": "s", "alias": "Shipping", "also_labels": "b"}
        self.addCleanup(self.s.close)

        def stored() -> list[tuple]:
            rows = self.s.db.execute("SELECT domain,alias,other FROM kept_overlaps")
            return [tuple(row) for row in rows]

        def in_file() -> list[dict] | None:
            return json.loads(path.read_text()).get("kept_overlaps")

        def keep(*overlaps: dict) -> None:
            reply = self.api("POST", "catalog/overlaps/keep", {"overlaps": [*overlaps]})
            self.assertEqual(reply.status, 200)

        def share() -> dict:
            return self.api("POST", "catalog/overlaps/share", {}).json()

        # Without a kept overlap, the file stays as it is.
        before = path.read_text()
        self.assertEqual(share(), {"kept_overlaps": [], "shared": 0})
        self.assertEqual(path.read_text(), before)
        keep(label)
        self.assertEqual(len(stored()), 1)
        # The file is then the one place of the choice. The catalog version stays.
        version = self.api("GET", "catalog").json()["version"]
        shared = {**label, "shared": True}
        self.assertEqual(share(), {"kept_overlaps": [shared], "shared": 1})
        self.assertEqual((in_file(), stored()), ([label], []))
        self.assertEqual(self.api("GET", "catalog").json()["version"], version)
        # Keep adds no second copy of a shared choice.
        keep(label)
        self.assertEqual(stored(), [])
        # A second pair joins the first one in the file.
        keep(name)
        kept = share()["kept_overlaps"]
        self.assertEqual([row["shared"] for row in kept], [True, True])
        self.assertEqual(in_file(), [label, name])
        # List again takes a shared choice out of the file.
        reply = self.api("POST", "catalog/overlaps/restore", {"overlaps": [label]})
        self.assertEqual(reply.json(), {"kept_overlaps": [{**name, "shared": True}]})
        self.assertEqual(in_file(), [name])
        self.api("POST", "catalog/overlaps/restore", {"overlaps": [name]})
        self.assertIsNone(in_file())
        # A copy of a choice that a teammate shared leaves the store. The file gets no second row.
        keep(label)
        path.write_text(json.dumps({**data, "kept_overlaps": [label]}))
        self.assertEqual(share()["shared"], 0)
        self.assertEqual((in_file(), stored()), ([label], []))
        # An overlap that the catalog file does not have stays in the store: its alias is only local.
        path.write_text(json.dumps(data))
        with self.s.db:
            self.s.db.execute("INSERT INTO kept_overlaps VALUES('b','local alias','s')")
        self.assertEqual(share()["shared"], 0)
        self.assertEqual((in_file(), stored()), (None, [("b", "local alias", "s")]))
        # A file with a broken list is no valid catalog.
        for broken in ([{"domain": "b"}], [{**label, "alias": " "}], "b"):
            path.write_text(json.dumps({**data, "kept_overlaps": broken}))
            reply = self.api("POST", "catalog/overlaps/share", {})
            self.assertEqual(reply.status, 400, broken)

    def test_an_overlap_names_the_recent_tasks_that_got_both_domains(self) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))
        label = {"domain": "b", "alias": "shipping label", "also_labels": "s"}

        def tasks() -> list[dict]:
            found = self.api("POST", "catalog/domains/health", {}).json()
            (row,) = [
                row
                for row in found["overlap_tasks"]
                if row["alias"] == "shipping label"
            ]
            self.assertEqual({**row, "tasks": []}, {**label, "tasks": []})
            return row["tasks"]

        # No task has the term in its prompt, so the overlap had no effect yet.
        self.assertEqual(tasks(), [])
        self.addCleanup(self.s.close)
        for task, prompt in (
            ("label", "Print the shipping label"),
            ("bill", "Billing"),
            # Both domains without the term: another term gave them.
            ("both", "Billing and shipping"),
            # A tag sets the domains of its prompt, so the term did not.
            ("tagged", "Print the shipping label @domain(b) @domain(s)"),
        ):
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, task, None)
            self.s.recall(task, prompt, task)
        # The task has the title that the Tasks page gives a prompt.
        self.assertEqual(
            tasks(), [{"id": "label", "title": "Print the shipping label"}]
        )

    def test_the_judge_suggests_a_fix_for_one_pair_of_overlaps(self) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))
        label = {"domain": "b", "alias": "shipping label", "also_labels": "s"}
        name = {"domain": "s", "alias": "Shipping", "also_labels": "b"}
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"

        def suggest(answer: dict, overlaps: list[dict] | None = None) -> Response:
            body = {"overlaps": overlaps or [label, name]}
            with patch(target, return_value=json.dumps(answer)) as judge:
                reply = self.api("POST", "catalog/overlaps/suggest", body)
            self.sent = judge.call_args.args[1] if judge.called else None
            return reply

        fix = {
            "action": "aliases",
            "id": "b",
            # The judge can add only a term that labels no other domain.
            "add_aliases": ["postage label", "Shipping"],
            "drop_aliases": ["shipping label", "refund"],
            "reason": "Billing prints the label.",
        }
        reply = suggest(fix)
        self.assertEqual(
            reply.json()["suggestion"],
            {
                **fix,
                "add_aliases": ["postage label"],
                "drop_aliases": ["shipping label"],
            },
        )
        # The judge gets the catalog fields of the pair and the number of tasks, and no prompt.
        self.assertIn(
            '"terms":[{"domain":"b","term":"shipping label","is_name":false}', self.sent
        )
        self.assertIn('"recent_tasks":0', self.sent)
        self.assertEqual(json.loads(path.read_text()), data)
        keep = {**fix, "action": "keep"}
        self.assertEqual(
            suggest(keep).json()["suggestion"],
            {
                "action": "keep",
                "id": None,
                "add_aliases": [],
                "drop_aliases": [],
                "reason": fix["reason"],
            },
        )
        # The name of a domain is no alias, and a domain outside the pair is no answer.
        for bad in (
            {**fix, "id": "s", "drop_aliases": ["Shipping"]},
            {**fix, "id": "r"},
            {**fix, "drop_aliases": []},
            {**fix, "action": "merge"},
            {**fix, "reason": " "},
        ):
            self.assertEqual(suggest(bad).status, 500, bad)
        # The request names the current overlaps of one pair.
        refund = {"domain": "r", "alias": "refund", "also_labels": "s"}
        for overlaps in ([{**label, "alias": "parcel"}], [label, refund]):
            reply = suggest(fix, overlaps)
            self.assertEqual(reply.status, 400)
            self.assertIsNone(self.sent)

    def test_the_tidy_plan_gathers_the_changes_and_applies_the_selected_ones(
        self,
    ) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        data["domains"].append({"id": "x", "name": "Exports", "aliases": ["export"]})
        path.write_text(json.dumps(data))

        def suggestion(domain: str, action: str, **fields: object) -> dict:
            blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
            return {"id": domain, "action": action, **blank, **fields}

        health = [
            suggestion(
                "s", "aliases", add_aliases=["parcel post"], reason="Tasks say it."
            ),
            suggestion("x", "merge", merge_into="b", reason="Exports are bills."),
            suggestion("r", "split", reason="Two kinds of refunds."),
        ]
        idle = self.api("GET", "catalog/tidy").json()
        self.assertEqual((idle["plan"], idle["run"]), (None, IDLE_CATALOG_RUN))
        self.assertEqual(idle["memory_run"], IDLE_CATALOG_RUN)
        with self.summary_domains(health) as judge:
            reply = self.api("POST", "catalog/tidy/prepare", {})
        self.assertEqual(reply.status, 200, reply.body)
        plan = reply.json()["plan"]
        # No recent task got both domains of the pair, so the judge reads only the catalog once.
        judge.assert_called_once()
        self.assertEqual((plan["judge"], plan["recent"]), ("Codex", 200))
        # Each plan reads the largest window. A window in the request changes nothing.
        with self.summary_domains(health):
            small = self.api("POST", "catalog/tidy/prepare", {"recent": 10}).json()
        self.assertEqual(small["plan"]["recent"], 200)
        self.assertEqual(len(small["plan"]["items"]), len(plan["items"]))
        plan = small["plan"]
        answered = (plan["problems"], plan["unanswered"], plan["unread_pairs"])
        self.assertEqual(answered, ([], [], 0))
        items = {item["kind"]: item for item in plan["items"]}
        self.assertEqual(
            {kind: item["risk"] for kind, item in items.items()},
            {
                "aliases": "safe",
                "merge": "review",
                "split": "advice",
                "keep_overlap": "safe",
            },
        )
        self.assertEqual(items["aliases"]["add_aliases"], ["parcel post"])
        self.assertEqual(
            (items["merge"]["merge_into"], items["merge"]["memories"]), ("b", 0)
        )
        self.assertEqual(len(items["keep_overlap"]["overlaps"]), 2)
        self.assertEqual(self.api("GET", "catalog/tidy").json()["plan"], plan)

        def saved() -> dict:
            return self.api("GET", "catalog/tidy").json()["plan"]

        def apply(ids: object, token: str | None = None) -> Response:
            body = {"token": token or saved()["token"], "items": ids}
            return self.api("POST", "catalog/tidy/apply", body)

        # The request names changes of this plan that the plan can apply.
        for ids in ([], ["nope"], [items["split"]["id"]], [1], "t1"):
            self.assertEqual(apply(ids).status, 400, ids)
        self.assertEqual(apply([items["aliases"]["id"]], "old").status, 400)
        self.assertEqual(json.loads(path.read_text()), data)
        # The safe changes go together. The other changes stay in the plan with a new token.
        token = plan["token"]
        safe = [item["id"] for item in plan["items"] if item["risk"] == "safe"]
        result = apply(safe).json()
        self.assertEqual((result["applied"], result["failed"]), (2, []))
        left = [item["kind"] for item in result["plan"]["items"]]
        self.assertEqual(left, ["merge", "split"])
        self.assertEqual(apply([items["merge"]["id"]], token).status, 400)
        catalog = {d["id"]: d for d in json.loads(path.read_text())["domains"]}
        self.assertEqual(catalog["s"]["aliases"], ["parcel post"])
        found = self.api("POST", "catalog/domains/health", {}).json()
        self.assertEqual(len(found["kept_overlaps"]), 2)
        # The page showed the plan for an earlier catalog, so its token applies nothing.
        shown = result["plan"]["token"]
        changed = json.loads(path.read_text())
        changed["domains"].append({"id": "y", "name": "Yards"})
        path.write_text(json.dumps(changed))
        merge = items["merge"]["id"]
        self.assertEqual(apply([merge], shown).status, 400)
        self.assertIn("x", {d["id"] for d in json.loads(path.read_text())["domains"]})

        # The user reviews a change in the dialog of its domain. The dialog saves it and names
        # the change of the plan, so the catalog and the plan change in one request.
        with self.summary_domains(health[1:]):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        kinds = {item["kind"]: item["id"] for item in plan["items"]}

        def review(tidy: object, domain: str = "x") -> Response:
            version = self.api("POST", "catalog/domains/health", {}).json()["version"]
            body = {
                "operation": "apply",
                "action": "merge",
                "id": domain,
                "into": "b",
                "version": version,
                "tidy": tidy,
            }
            return self.api("POST", "catalog/domains/change", body)

        named = {"token": plan["token"], "item": kinds["merge"]}
        for refused in (
            review("t1"),
            review({"token": plan["token"]}),
            review({**named, "token": "old"}),
            # Advice has no dialog, and the merge of the plan is of another domain.
            review({**named, "item": kinds["split"]}),
            review(named, domain="y"),
        ):
            self.assertEqual(refused.status, 400, refused.body)
        domains = {d["id"] for d in json.loads(path.read_text())["domains"]}
        self.assertLessEqual({"x", "y"}, domains)
        self.assertEqual(review(named).status, 200)
        self.assertNotIn(
            "x", {d["id"] for d in json.loads(path.read_text())["domains"]}
        )
        # The reviewed change left the plan, and the plan is the plan of the new catalog.
        self.assertEqual([item["kind"] for item in saved()["items"]], ["split"])
        self.assertNotEqual(saved()["token"], plan["token"])
        self.assertEqual(apply([kinds["merge"]]).status, 400)
        self.server.project_work_counts.clear()
        row = self.request("GET", "api/projects").json()[0]
        self.assertEqual(row["tidy_changes"], 0)

    def test_the_tidy_plan_shows_and_saves_a_change_of_the_priority(self) -> None:
        self.addCleanup(self.s.close)
        original = self.s.catalog_path().read_text()
        # More tasks than the middle window: the plan and the overlap list read all of them.
        for number in range(60):
            task = f"k{number}"
            prompt = "Shipping label" if number % 2 else "Shipping and billing refund"
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, task, None)
            self.s.recall(task, prompt, task)
        blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
        wide = {**blank, "id": "s", "action": "background", "reason": "Too wide."}
        bills = {**blank, "id": "b", "action": "background", "reason": "Too wide."}
        with self.summary_domains([wide, bills]):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        item, other = plan["items"]
        self.assertEqual((item["kind"], item["risk"]), ("background", "review"))
        # The replay says how strongly it supports the move.
        self.assertEqual(item["confidence"]["level"], "High")
        # The change shows its effect on the recent tasks before the user saves it.
        impact = item["impact"]
        self.assertEqual(
            (plan["tasks"], impact["tasks"], impact["changed"]), (60, 60, 30)
        )
        self.assertEqual(impact["examples"][0]["proposed"], ["b", "r"])
        body = {"token": plan["token"], "items": [item["id"]]}
        left = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual(left["applied"], 1)
        # The other change shows its effect for the catalog as it is now: Shipping is in the
        # background, so a task with both domains keeps only Billing before the change.
        (other,) = left["plan"]["items"]
        self.assertEqual(other["impact"]["examples"][0]["current"], ["b", "r"])
        self.assertIn("level", other["confidence"])
        shipping = next(
            d
            for d in json.loads(self.s.catalog_path().read_text())["domains"]
            if d["id"] == "s"
        )
        self.assertTrue(shipping["background"])
        # Two priorities in one request change before the memories are read, once.
        refunds = {**bills, "id": "r"}
        with self.summary_domains([bills, refunds]):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        both = {"token": plan["token"], "items": [i["id"] for i in plan["items"]]}
        self.assertEqual(len(both["items"]), 2)
        narrow = "mem_construct.memory.application.store.Store.narrow_background_scopes"
        with patch(narrow, return_value=[]) as narrowed:
            self.assertEqual(
                self.api("POST", "catalog/tidy/apply", both).json()["applied"], 2
            )
        narrowed.assert_called_once()
        # A request that ends early still reads the memories for the priority that it saved.
        # The counts support the background for both domains, so begin with the first catalog.
        self.s.catalog_path().write_text(original)
        with self.summary_domains([wide, bills]):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        both["token"], both["items"] = plan["token"], [i["id"] for i in plan["items"]]
        saved = Store.set_domain_priorities

        def fail_second(store: Store, changes: dict, *args: object) -> None:
            if "b" in changes:
                raise OSError("The disk is full.")
            saved(store, changes, *args)

        priorities = (
            "mem_construct.memory.application.store.Store.set_domain_priorities"
        )
        with patch(narrow, return_value=[]) as narrowed, patch(priorities, fail_second):
            self.assertEqual(self.api("POST", "catalog/tidy/apply", both).status, 500)
        narrowed.assert_called_once()
        left = self.api("GET", "catalog/tidy").json()["plan"]
        self.assertEqual([i["domain"] for i in left["items"]], ["b"])
        # The lookup counts follow the window of the user. The overlaps read all the tasks.
        health = self.api("POST", "catalog/domains/health", {"recent": 10}).json()
        self.assertEqual((health["tasks"], health["overlap_window"]), (10, 200))

    def test_the_tidy_plan_reads_the_pairs_with_the_most_tasks(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        names = ["Amber", "Birch", "Cedar", "Dune", "Elm", "Fern"]
        for number, name in enumerate(names):
            term = f"{name.lower()} tag"
            data["domains"].append({"id": f"p{number}", "name": name})
            data["domains"].append(
                {"id": f"q{number}", "name": f"Queue {number}", "aliases": [term]}
            )
            self.s.start(term, f"Print the {term}")
            self.s.record_host_turn(term, term, term, None)
            self.s.recall(term, f"Print the {term}", term)
        path.write_text(json.dumps(data))
        split = {"id": "r", "action": "split", "reason": "Two kinds of refunds."}
        blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
        keep = {"action": "keep", "id": None, "reason": "Both areas print it."}

        def answer(judge: object, prompt: str, schema: dict) -> str:
            if schema is OVERLAP_SCHEMA:
                return json.dumps({**blank, **keep})
            return json.dumps({"suggestions": [{**blank, **split}]})

        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, side_effect=answer) as judge:
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        # The plan of the user reads the catalog once and each pair that waits.
        self.assertEqual((judge.call_count, plan["unread_pairs"]), (7, 0))
        kinds = [(item["kind"], item["risk"]) for item in plan["items"]]
        # An overlap that changed a task and that the judge keeps needs a look.
        self.assertEqual(
            kinds, [("split", "advice")] + [("keep_overlap", "review")] * 6
        )

        def waiting() -> int:
            self.server.project_work_counts.clear()
            return self.request("GET", "api/projects").json()[0]["tidy_changes"]

        # The project list counts the changes that the user can apply, without advice.
        self.assertEqual(waiting(), 6)
        # The plan in the background reads five pairs, and it counts the sixth.
        with patch(target, side_effect=answer) as judge:
            prepare_plan(self.server.store_opener(self.digest), lambda *_: True)
        self.assertEqual(judge.call_count, 6)
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        self.assertEqual((len(plan["items"]), plan["unread_pairs"]), (6, 1))
        # A plan for an earlier catalog counts the changes that still fit.
        data["domains"].append({"id": "y", "name": "Yards"})
        path.write_text(json.dumps(data))
        self.assertEqual(waiting(), 5)

    def tidy_plan_of(self, aliases: dict[str, list[str]], health: list[dict]) -> dict:
        """Give the domains these aliases, and return the plan with these suggestions."""
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        if all(node["id"] != "x" for node in data["domains"]):
            data["domains"].append({"id": "x", "name": "Exports"})
        for node in data["domains"]:
            if node["id"] in aliases:
                node["aliases"] = aliases[node["id"]]
        path.write_text(json.dumps(data))
        blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
        with self.summary_domains([{**blank, "reason": "R.", **row} for row in health]):
            reply = self.api("POST", "catalog/tidy/prepare", {}).json()
        return reply["plan"]

    def test_the_tidy_plan_keeps_no_overlap_that_another_change_ends(self) -> None:
        drop = {"id": "b", "action": "aliases", "drop_aliases": ["shipping label"]}
        plan = self.tidy_plan_of({"b": ["shipping label"]}, [drop])
        # The removal ends the overlap from both sides, so the plan has no keep for the pair.
        self.assertEqual([item["kind"] for item in plan["items"]], ["aliases"])
        self.assertEqual(plan["refused"], [])
        # Without the removal, the pair waits for a decision in Alias overlaps.
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["overlaps"], 1)
        body = {"token": plan["token"], "items": [plan["items"][0]["id"]]}
        result = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((result["applied"], result["failed"]), (1, []))
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["overlaps"], 0)

    def test_the_tidy_plan_keeps_no_overlap_of_a_domain_that_goes(self) -> None:
        # The test project has no recent task, and a removal needs some.
        minimum = (
            "mem_construct.agents.application.suggest_task_domains.REMOVAL_MIN_TASKS"
        )
        for change in ({"action": "merge", "merge_into": "s"}, {"action": "remove"}):
            with self.subTest(change["action"]), patch(minimum, 0):
                plan = self.tidy_plan_of(
                    {"x": ["shipping export"]}, [{"id": "x", **change}]
                )
                kinds = [item["kind"] for item in plan["items"]]
                self.assertEqual(kinds, [change["action"]])

    def test_a_kept_pair_follows_a_merge_of_the_same_request(self) -> None:
        merge = {"id": "x", "action": "merge", "merge_into": "b"}
        plan = self.tidy_plan_of({"x": ["shipping export"]}, [merge])
        kinds = {item["kind"]: item["id"] for item in plan["items"]}
        self.assertEqual(set(kinds), {"merge", "keep_overlap"})
        body = {"token": plan["token"], "items": list(kinds.values())}
        result = self.api("POST", "catalog/tidy/apply", body).json()
        self.assertEqual((result["applied"], result["failed"]), (2, []))
        # The keep belongs to the merged domain now, so no pair waits.
        self.assertEqual(self.api("GET", "catalog/tidy").json()["left"]["overlaps"], 0)

    def test_a_plan_keeps_the_suggestions_that_fit_a_changed_catalog(self) -> None:
        terms = {"r": ["money back"], "s": ["parcel post"], "x": ["export"]}
        health = [
            {"id": "r", "action": "aliases", "drop_aliases": ["money back"]},
            {"id": "s", "action": "aliases", "drop_aliases": ["parcel post"]},
            {"id": "x", "action": "merge", "merge_into": "b"},
        ]
        plan = self.tidy_plan_of(terms, health)
        self.assertNotIn("outdated", plan)
        path = self.s.catalog_path()

        def change(edit: Callable[[list[dict]], None]) -> None:
            data = json.loads(path.read_text())
            edit(data["domains"])
            path.write_text(json.dumps(data))

        def saved() -> dict:
            return self.api("GET", "catalog/tidy").json()["plan"]

        def apply(token: str, item: str) -> Response:
            body = {"token": token, "items": [item]}
            return self.api("POST", "catalog/tidy/apply", body)

        # Another person removes a domain. Its merge no longer fits, and the other changes stay.
        change(lambda nodes: nodes.remove(next(n for n in nodes if n["id"] == "x")))
        with self.summary_domains([]) as judge:
            now = saved()
        judge.assert_not_called()
        first, second = now["items"]
        self.assertEqual((first["domain"], second["domain"]), ("r", "s"))
        self.assertTrue(now["outdated"])
        self.assertEqual(now["refused"], ["x: The catalog no longer has this domain."])
        # A look at the plan saves nothing, and shows the same plan each time.
        self.assertEqual((saved(), self.s.tidy_plan()), (now, plan))
        # The token names the catalog that the page showed.
        self.assertEqual(apply(plan["token"], first["id"]).status, 400)
        change(lambda nodes: nodes.append({"id": "y", "name": "Yards"}))
        self.assertEqual(apply(now["token"], first["id"]).status, 400)
        result = apply(saved()["token"], first["id"]).json()
        self.assertEqual((result["applied"], result["failed"]), (1, []))
        # The judge did not read the other change, so a new plan stays due.
        self.assertTrue(saved()["outdated"])
        self.assertTrue(tidy_plan_due(self.s, 1000))

    def test_an_outdated_plan_applies_only_the_module_that_the_page_showed(
        self,
    ) -> None:
        for name in ("aaa_tool.py", "zzz_tool.py"):
            (self.root / name).write_text("X = 1\n")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.tidy_plan_of({}, [])
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        data["domains"].append({"id": "y", "name": "Yards"})
        path.write_text(json.dumps(data))

        def suggested(*modules: str) -> Any:
            share = {"domain": None, "new_domain": None, "reason": "R."}
            answer = {module: share for module in modules}
            return patch.object(Store, "module_suggestions", return_value=answer)

        with suggested("zzz_tool.py"):
            shown = self.api("GET", "catalog/tidy").json()["plan"]
        [item] = shown["items"]
        self.assertEqual(item["module"], "zzz_tool.py")
        body = {"token": shown["token"], "items": [item["id"]]}
        # Another suggestion takes the ID of the change that the page showed.
        with suggested("aaa_tool.py", "zzz_tool.py"):
            now = self.api("GET", "catalog/tidy").json()["plan"]
            self.assertEqual(now["items"][0]["id"], item["id"])
            self.assertEqual(now["items"][0]["module"], "aaa_tool.py")
            reply = self.api("POST", "catalog/tidy/apply", body)
            self.assertEqual(reply.status, 400, reply.body)
        self.assertNotIn("shared_modules", json.loads(path.read_text()))
        # The page can apply the change as long as the suggestions stay.
        with suggested("zzz_tool.py"):
            reply = self.api("POST", "catalog/tidy/apply", body)
        self.assertEqual(reply.json()["applied"], 1)

    def test_the_dialog_saves_a_change_of_an_outdated_plan(self) -> None:
        drop = {"id": "s", "action": "aliases", "drop_aliases": ["parcel post"]}
        self.tidy_plan_of({"s": ["parcel post"]}, [drop])
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        data["domains"].append({"id": "y", "name": "Yards"})
        path.write_text(json.dumps(data))
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        body = {
            "operation": "apply",
            "action": "edit",
            "id": "s",
            "name": "Shipping",
            "description": "",
            "aliases": [],
            "shown": ["parcel post"],
            "version": plan["catalog_version"],
            "tidy": {"token": plan["token"], "item": plan["items"][0]["id"]},
        }
        reply = self.api("POST", "catalog/domains/change", body)
        self.assertEqual(reply.status, 200, reply.body)
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        self.assertEqual((plan["items"], plan["outdated"]), ([], True))

    def test_the_tidy_plan_reviews_the_kept_overlaps_again(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))
        health = self.api("POST", "catalog/domains/health", {}).json()
        both = [
            {"domain": "b", "alias": "shipping label", "also_labels": "s"},
            {"domain": "s", "alias": "Shipping", "also_labels": "b"},
        ]
        self.assertEqual(health["kept_overlaps"], [])
        blank = {"add_aliases": [], "drop_aliases": [], "merge_into": None}
        keep = {**blank, "action": "keep", "id": None, "reason": "Both print it."}
        fix = {
            **blank,
            "action": "aliases",
            "id": "b",
            "drop_aliases": ["shipping label"],
            "reason": "Shipping prints it.",
        }
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"

        def prepare(overlap: dict) -> tuple[list[dict], int]:
            def answer(judge: object, prompt: str, schema: dict) -> str:
                reply = overlap if schema is OVERLAP_SCHEMA else {"suggestions": []}
                return json.dumps(reply)

            with patch(target, side_effect=answer) as judge:
                plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
            self.assertEqual(plan["unanswered"], [])
            return plan["items"], judge.call_count

        self.s.nodes = {node["id"]: node for node in data["domains"]}
        self.s.keep_overlaps(both)
        # A kept pair without an effect on a recent task needs no request and no change.
        self.assertEqual(prepare(fix), ([], 1))
        self.s.start("label", "Print the shipping label")
        self.s.record_host_turn("label", "label", "label", None)
        self.s.recall("label", "Print the shipping label", "label")
        # The judge reads the kept pair again. The plan does not repeat a choice that stands.
        self.assertEqual(prepare(keep), ([], 2))
        (item,), calls = prepare(fix)
        self.assertEqual(calls, 2)
        # The change goes against a choice of the user, so it is never a safe change.
        self.assertEqual(
            (item["kind"], item["risk"], item["drop_aliases"], item["drops_kept"]),
            ("aliases", "review", ["shipping label"], True),
        )
        # The same holds when the suggestion for the whole catalog removes the term.
        with patch(target, return_value=json.dumps({"suggestions": [fix]})):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(
            [item["drops_kept"] for item in plan["items"] if item.get("drop_aliases")],
            [True],
        )
        # The plan follows a decision on the overlap that comes after it.
        self.s.restore_overlaps(both)
        (item,) = self.api("GET", "catalog/tidy").json()["plan"]["items"]
        self.assertFalse(item["drops_kept"])
        self.s.keep_overlaps(both)
        (item,) = self.api("GET", "catalog/tidy").json()["plan"]["items"]
        self.assertTrue(item["drops_kept"])
        # The judge reads a pair with one kept overlap once. Only the other overlap waits.
        self.s.restore_overlaps(both[1:])
        (item,), calls = prepare(keep)
        self.assertEqual((calls, item["overlaps"]), (2, both[1:]))

    def test_the_tidy_plan_keeps_the_other_parts_when_the_judge_fails(self) -> None:
        self.addCleanup(self.s.close)
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, return_value="no JSON"):
            plan = self.api("POST", "catalog/tidy/prepare", {}).json()["plan"]
        self.assertEqual(plan["items"], [])
        self.assertEqual((len(plan["unanswered"]), plan["problems"]), (1, []))

    def test_domain_health_rejects_lookup_during_format(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        original = path.read_bytes()
        code, preview = self.domain_health("--background", "s")
        self.assertEqual(code, 0, preview)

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
            code, refused = self.domain_health(
                "--background", "s", "--apply", preview["preview_token"]
            )
        self.assertEqual(code, 1, refused)
        self.assertEqual(path.read_bytes(), original)

    def test_domain_health_includes_large_inactive_catalog(self) -> None:
        self.addCleanup(self.s.close)
        domains = [{"id": f"d{i}", "name": f"Area {i}"} for i in range(450)]
        path = self.s.catalog_path()
        path.write_text(
            json.dumps({**json.loads(path.read_text()), "domains": domains})
        )
        with self.summary_domains() as agent:
            report = self.analyze_domains(10)
        self.assertEqual(len(report["usage"]), len(domains))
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
            usage = self.analyze_domains(10)["usage"]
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
            report = self.analyze_domains(10)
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
            {row["id"]: row["action"] for row in report["suggestions"]},
            # Each match of App has another domain, so its counts speak for the background.
            {key: action for key, action in actions.items() if key != "app"},
        )

        changes = ("--recent", "10", "--background", "s", "--foreground", "app")
        code, preview = self.domain_health(*changes)
        self.assertEqual(code, 0, preview)
        impact = preview["impact"]
        self.assertEqual(impact["changed"], 10)
        example = impact["examples"][0]
        self.assertEqual(example["task"], "example-10")
        self.assertEqual(example["current"], ["b", "s"])
        self.assertEqual(example["proposed"], ["app", "b"])
        self.assertIn(memory, example["delivered"])
        # The command saves only the changes of the preview that it showed.
        codes = []
        for refused in (
            (*changes, "--apply", "old"),
            (
                "--recent",
                "10",
                "--background",
                "s",
                "--apply",
                preview["preview_token"],
            ),
            ("--recent", "10", "--background", "missing"),
        ):
            codes.append(self.domain_health(*refused)[0])
        # The command refuses the first two. Its parser refuses a domain that the catalog lacks.
        self.assertEqual(codes, [1, 1, 2])
        self.assertEqual(path.read_bytes(), original)
        token = preview["preview_token"]
        self.assertEqual(self.domain_health(*changes, "--apply", token)[0], 0)
        updated = self.api("GET", "catalog").json()["domains"]
        self.assertEqual([row["id"] for row in updated if row["background"]], ["s"])

    def test_domain_health_does_not_reverse_a_priority(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        catalog["domains"].append({"id": "app", "name": "App"})
        # App matches beside Shipping in most tasks. Billing matches alone in most tasks.
        prompts = ["Shipping in the app"] * 6 + ["The app"] + ["Billing"] * 6
        prompts += ["Shipping and billing"] * 2
        for number, prompt in enumerate(prompts):
            task = f"task-{number}"
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, "turn", None)
            self.s.recall(task, prompt, "turn")

        def review(domain: str, background: bool, action: str) -> tuple[dict, list]:
            """Return the counts that the judge gets, and the actions that stay."""
            for node in catalog["domains"]:
                if node["id"] == domain:
                    node["background"] = background
            path.write_text(json.dumps(catalog))
            reply = {"id": domain, "action": action, "reason": "Review the counts."}
            with self.summary_domains([reply]) as agent:
                report = self.analyze_domains()
            sent = json.loads(agent.call_args.args[1].splitlines()[-1])[domain]
            counts = {key: sent.get(key) for key in ("matched", "shared", "with")}
            self.assertNotIn("hidden", sent)
            return counts, [row["action"] for row in report["suggestions"]]

        for domain, suits, counts in (
            ("app", "background", {"matched": 7, "shared": 6, "with": {"s": 6}}),
            ("b", "foreground", {"matched": 8, "shared": 2, "with": {"s": 2}}),
        ):
            with self.subTest(domain=domain):
                before = review(domain, False, "background")
                after = review(domain, True, "foreground")
                self.assertEqual((before[0], after[0]), (counts, counts))
                # The counts support one priority, whichever one the domain has now.
                self.assertEqual(
                    (before[1], after[1]),
                    (["background"], [])
                    if suits == "background"
                    else ([], ["foreground"]),
                )
        # Two background domains that match together keep the counts of both.
        for node in catalog["domains"]:
            node["background"] = node["id"] in ("app", "s")
        counts, left = review("app", True, "foreground")
        self.assertEqual(counts, {"matched": 7, "shared": 6, "with": {"s": 6}})
        self.assertEqual(left, [])

    def test_the_counts_support_one_priority_beside_other_background_domains(
        self,
    ) -> None:
        app = {"id": "app", "name": "App", "background": True}
        parent = {"id": "o", "name": "Orders"}
        child = {"id": "x", "name": "Orders export", "parent": "o", "background": True}
        shipping = {"id": "s", "name": "Shipping"}
        billing = {"id": "b", "name": "Billing"}
        for key, nodes, text in (
            # The classifier reads the file names only without a match of the words.
            ("s", (app, shipping, billing), "Fix app in shipping.py and billing.py"),
            # A child in the foreground hides its parent.
            ("o", (parent, child, shipping), "Shipping the orders export"),
        ):
            with self.subTest(key=key):
                catalog = {node["id"]: node for node in nodes}
                before = count_shared_matches(catalog, [text] * 6)
                catalog[key] = {**catalog[key], "background": True}
                after = count_shared_matches(catalog, [text] * 6)
                self.assertTrue(suits_background(before, key))
                self.assertTrue(suits_background(after, key))
        # One plan can move two domains that match only through their file names.
        catalog = {node["id"]: node for node in (app, shipping, billing)}
        for key in ("s", "b"):
            catalog[key] = {**catalog[key], "background": True}
        texts = ["Fix app in shipping.py and billing.py"] * 6
        after = count_shared_matches(catalog, texts)
        self.assertTrue(suits_background(after, "s") and suits_background(after, "b"))
        # The count that supports no removal wins when a child hides its parent.
        catalog = {"o": {**parent, "background": True}, "x": child}
        self.assertEqual(
            count_shared_matches(catalog, ["The orders export"] * 6).matched["o"], 6
        )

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
            {
                "id": key,
                "action": "background",
                "reason": "This domain often matches other features.",
            }
            for key in ("s", "b")
        ]
        with self.summary_domains(suggestions) as agent:
            report = self.analyze_domains()
        agent.assert_called_once()
        self.assertNotIn("refund.py", agent.call_args.args[1])
        self.assertNotIn("refund.py", json.dumps(report))
        shipping, billing = report["suggestions"]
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
        suggestion = {
            "id": domain,
            "action": "background",
            "reason": "The extension is a shared platform.",
        }
        with self.summary_domains([suggestion]):
            report = self.analyze_domains()
        proposal = report["suggestions"][0]
        self.assertEqual(proposal["impact"]["tasks"], 0)
        self.assertIsNone(proposal["impact"]["current"]["average_domains"])
        # The user previews and saves the change of the priority with the command.
        code, preview = self.domain_health("--background", proposal["id"])
        self.assertEqual(code, 0, preview)
        saved = ("--background", proposal["id"], "--apply", preview["preview_token"])
        self.assertEqual(self.domain_health(*saved)[0], 0)
        self.assertTrue(json.loads(path.read_text())["domains"][-1]["background"])

    def test_domain_health_reports_a_failed_judge_and_rejects_stale_changes(
        self,
    ) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        with self.summary_domains() as agent:
            agent.side_effect = RuntimeError("The judge did not start.")
            code, refused = self.domain_health("--analyze", "codex")
            self.assertEqual(code, 1, refused)
            self.assertIn("The judge did not start.", refused["error"])
            agent.side_effect = None
            self.assertEqual(self.analyze_domains()["suggestions"], [])

        code, preview = self.domain_health("--background", "s")
        self.assertEqual(code, 0, preview)
        edited = json.loads(path.read_text())
        edited["domains"].append({"id": "extra", "name": "Extra"})

        def edit_during_format(root: Path, path: Path, text: str, command: str) -> str:
            path.write_text(json.dumps(edited))
            return text

        saved = ("--background", "s", "--apply", preview["preview_token"])
        with patch(
            "mem_construct.memory.application.store_catalog.format_catalog",
            side_effect=edit_during_format,
        ):
            self.assertEqual(self.domain_health(*saved)[0], 1)
        # The preview was for the earlier catalog, so the command saves nothing later.
        self.assertEqual(self.domain_health(*saved)[0], 1)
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
        # Split the synthetic header so the private key check accepts the fixture.
        blocked = self.record("secret=-----BEGIN " + "PRIVATE KEY-----", "s")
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

    def test_the_styles_use_the_shared_sizes(self) -> None:
        css = self.request("GET", "ui.css").body.decode()
        rules = css.split("--layout-width", 1)[1]
        for name, allowed in (
            ("font-size", r"var\(--text-\w+\)|0\.88em|inherit"),
            ("border-radius", r"var\(--radius-\w+\)|50%|0"),
        ):
            values = set(re.findall(rf"(?<![-\w]){name}: *([^;}}]+)", rules))
            self.assertTrue(values, name)
            for value in values:
                self.assertRegex(value.strip(), rf"^(?:{allowed})$", name)
        gaps = " ".join(re.findall(r"(?<![-\w])gap: *([^;}]+)", rules))
        self.assertLessEqual(
            set(re.findall(r"(\d+)px", gaps)),
            {"2", "4", "6", "8", "12", "16", "24", "32"},
        )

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

    def test_legacy_memory_filters_and_sort_order(self) -> None:
        entry = dict(
            name="Billing",
            q="credit",
            domain="b",
            kind="fact",
            status="",
            issue="suggestions",
            memorySort="last_verified",
            memoryTab="active",
        )
        path = self.s.folder / "ui-preferences.json"
        legacy = {"savedFilters": [entry]}
        path.write_text(json.dumps({**legacy, "domain": "b"}), encoding="utf-8")
        shown = {**VIEW_DEFAULTS, "domain": "b"}
        self.assertEqual(self.api("GET", "preferences").json(), shown)
        self.assertEqual(self.api("POST", "preferences", legacy).status, 400)
        changes = {"memorySort": "last_verified"}
        expected = {"domain": "b", **changes}
        reply = self.api("POST", "preferences", changes).json()
        self.assertEqual(reply, {**shown, **changes})
        self.assertEqual(self.api("GET", "preferences").json(), reply)
        # The file keeps only the choices of the user, not the defaults.
        self.assertEqual(json.loads(path.read_text()), {**legacy, **expected})
        newest = self.api("POST", "preferences", {"memorySort": "id_desc"}).json()
        self.assertEqual(newest["memorySort"], "id_desc")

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
        handler = "mem_construct.ui.interface.handler"
        with (
            patch(f"{handler}.profile_problems", return_value=["Worker offline."]),
            patch(f"{handler}.codex_worktree_warnings", return_value=["No hooks."]),
        ):
            result = self.api("POST", "diagnostics", {}).json()
        self.assertEqual(result["integrity"], [])
        self.assertEqual(result["problems"], ["Worker offline.", "No hooks."])
        self.assertIn("codex", result["agents"])
        self.assertNotIn("settings", result)
        settings = json.loads(self.request("GET", "api/settings").body)
        self.assertTrue(settings["version"])
        self.assertIn("commit", settings)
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
        # A project without a saved choice checks its memories. The module check waits for an answer.
        defaults = {"autoDomainCheck": "on"}
        self.assertEqual(self.api("GET", "preferences").json(), defaults)
        memory = {"memoryTab": "archived", "domain": "r", "status": "forgotten"}
        reply = self.api("POST", "preferences", memory).json()
        self.assertEqual(reply, {**defaults, **memory})
        self.assertEqual(
            self.api("POST", "preferences", {"taskFilter": "all"}).status, 200
        )
        for bad in [{"q": "private text"}, {"domain": []}, {"memoryTab": "wrong"}]:
            self.assertEqual(self.api("POST", "preferences", bad).status, 400)
        self.assertEqual(
            self.api("GET", "preferences").json(),
            {**defaults, **memory, "taskFilter": "all"},
        )
        off = {"autoDomainCheck": "off"}
        self.assertEqual(
            self.api("POST", "preferences", off).json()["autoDomainCheck"], "off"
        )
        other = self.repo("other")
        with closing(Store(other)) as store:
            store.start("task", "Check the report.")
        path = f"api/projects/{store_folder(other).name}/preferences"
        self.assertEqual(self.request("GET", path).json(), defaults)

    def test_preferences_accept_the_issue_filter_of_an_earlier_version(self) -> None:
        saved = {"memoryTab": "attention", "issue": "changed"}
        path = store_folder(self.root) / "ui-preferences.json"
        path.write_text(json.dumps(saved), encoding="utf-8")
        shown = {**VIEW_DEFAULTS, **saved}
        self.assertEqual(self.api("GET", "preferences").json(), shown)
        self.assertEqual(
            self.api("POST", "preferences", {"domain": "r"}).json(),
            {**shown, "domain": "r"},
        )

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
        judge_token = self.server.confirm_judge_later(self.digest, memory)
        self.assertEqual(
            self.api(
                "POST",
                f"records/{memory}/delete",
                {**body, "confirmation": judge_token},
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
        self.s.save_check(original, PASS)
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
        # The restored candidate shows its saved check.
        (queued,) = self.api("GET", "candidates").json()
        self.assertEqual(queued["saved_check"], PASS)
        review = self.api("GET", f"records/{original}/review").json()
        self.assertEqual(review["saved_check"], PASS)

    def test_catalog(self):
        reply = self.api("GET", "catalog").json()
        self.assertEqual([d["id"] for d in reply["domains"]], ["b", "r", "s"])
        self.assertIn("rule", reply["kinds"])
        self.assertEqual(reply["source_batch_max"], 6)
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
            return self.stored_record(memory)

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
        # The review card gets the same field, because Needs attention leaves candidates out.
        (waiting,) = self.api("GET", "candidates").json()
        self.assertEqual(waiting["missing_domains"], ["s"])

    def test_only_catalog_fields_of_the_judge_flag_a_record(self) -> None:
        memory = self.candidate()
        path = self.root / ".memory/domains.json"

        def edit(**fields: object) -> dict:
            data = json.loads(path.read_text())
            data["domains"][0].update(fields)
            path.write_text(json.dumps(data))
            return self.stored_record(memory)

        self.assertFalse(self.stored_record(memory)["scopes_catalog_changed"])
        version = self.s.current_catalog_version()
        self.s.save_record_domain_review(
            memory, version, [{"id": "s", "reason": "Shipping."}]
        )
        # An alias edit keeps the flag and the review that waits for the user.
        record = edit(aliases=["one more alias"])
        self.assertFalse(record["scopes_catalog_changed"])
        self.assertEqual(record["domain_review"]["status"], "differs")
        # A missing background flag means false.
        self.assertFalse(edit(background=False)["scopes_catalog_changed"])

        for fields in (
            {"name": "Another name"},
            {"description": "Another purpose."},
            {"background": True},
        ):
            with self.subTest(fields=fields):
                record = edit(**fields)
                self.assertTrue(record["scopes_catalog_changed"])
                self.assertIsNone(record["domain_review"])
                self.api("POST", f"records/{memory}/domains/keep", {})
                self.assertFalse(self.stored_record(memory)["scopes_catalog_changed"])

    def test_a_domain_suggestion_reaches_the_overview(self) -> None:
        memory = self.record("Ship in one box.", "s")
        version = self.s.current_catalog_version()
        path = self.root / ".memory/domains.json"

        def queued() -> list[tuple[int, str]]:
            reviews = self.api("GET", "dashboard").json()["reviews"]
            return [(r["id"], r["review"]) for r in reviews]

        self.s.save_record_domain_review(memory, version, None, "Judge down.")
        self.assertEqual(queued(), [(memory, "domain_check_failed")])
        self.s.save_record_domain_review(
            memory, version, [{"id": "r", "reason": "Refunds."}]
        )
        self.assertEqual(queued(), [(memory, "domains")])
        # The review is dated by the judge check, not by the older verification.
        (row,) = self.api("GET", "dashboard").json()["reviews"]
        checked = self.stored_record(memory)["domain_review"]["checked"]
        self.assertEqual(
            row["created"],
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(checked))),
        )
        # A check review comes first, and the memory appears once.
        with patch.object(Store, "open_check_reviews", return_value=[memory]):
            self.assertEqual(queued(), [(memory, "check")])
        # An archived memory waits for no domain decision.
        self.s.edit(memory, "forget")
        self.assertEqual(queued(), [])
        self.s.edit(memory, "restore", "The rule holds again.")
        self.assertEqual(queued(), [(memory, "domains")])
        # A review of an earlier catalog does not wait for the user.
        data = json.loads(path.read_text())
        data["domains"][0]["description"] = "Another purpose."
        path.write_text(json.dumps(data))
        self.assertEqual(queued(), [])

    def test_the_project_list_counts_open_reviews_for_the_tray(self) -> None:
        def listed() -> int | None:
            (row,) = self.request("GET", "api/projects").json()
            return row["open_reviews"]

        memory = self.record("Ship in one box.", "s")
        self.assertEqual(listed(), 0)
        version = self.s.current_catalog_version()
        self.s.save_record_domain_review(
            memory, version, [{"id": "r", "reason": "Refunds."}]
        )
        # The count follows a store change.
        self.assertEqual(listed(), 1)
        # Without a store change, the list reuses the count and opens no store.
        with patch.object(Store, "overview_reviews", side_effect=AssertionError):
            self.assertEqual(listed(), 1)
        # A failed count names its error, and the next poll counts again.
        self.s.save_record_domain_review(
            memory, version, [{"id": "r", "reason": "Refund terms."}]
        )
        with patch.object(
            Store,
            "overview_reviews",
            side_effect=subprocess.CalledProcessError(128, "git"),
        ):
            (row,) = self.request("GET", "api/projects").json()
        self.assertEqual(row["open_reviews"], None)
        self.assertIn("128", row["open_reviews_error"])
        (row,) = self.request("GET", "api/projects").json()
        self.assertEqual((row["open_reviews"], row["open_reviews_error"]), (1, None))
        # Another review with the same count gives the list a new version.
        before = row["open_reviews_version"]
        self.s.keep_record_scopes(memory)
        self.s.save_record_domain_review(memory, version, None, "Judge down.")
        (row,) = self.request("GET", "api/projects").json()
        self.assertEqual(row["open_reviews"], 1)
        self.assertNotEqual(row["open_reviews_version"], before)

    def test_every_reason_of_needs_attention_reaches_the_overview(self) -> None:
        failed = self.record("Ship in one box.", "s")
        removed = self.record("Refund in five days.", "r")
        contradicted = self.record("Bill on the first day.", "s")
        with self.s.db:
            self.s.db.execute(
                "UPDATE memories SET status='contradicted' WHERE id=?", (contradicted,)
            )
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"] = [d for d in data["domains"] if d["id"] != "r"]
        path.write_text(json.dumps(data))
        with closing(Store(self.root, vectors=False)) as store:
            version = store.current_catalog_version()
            store.save_record_domain_review(failed, version, None, "Judge down.")
        reviews = self.api("GET", "dashboard").json()["reviews"]
        self.assertEqual(
            sorted((r["id"], r["review"]) for r in reviews),
            [
                (failed, "domain_check_failed"),
                (removed, "removed_domain"),
                (contradicted, "contradicted"),
            ],
        )

    def test_an_agreement_counts_after_an_alias_edit_during_the_check(self) -> None:
        memory = self.candidate()
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"][0]["description"] = "Another purpose."
        path.write_text(json.dumps(data))
        self.assertTrue(self.stored_record(memory)["scopes_catalog_changed"])
        with closing(Store(self.root, vectors=False)) as store:
            version = store.current_catalog_version()
        data["domains"][0]["aliases"] = ["one more alias"]
        path.write_text(json.dumps(data))
        with closing(Store(self.root, vectors=False)) as store:
            store.save_record_domain_review(
                memory, version, [{"id": "r", "reason": "Refunds."}]
            )
        self.assertFalse(self.stored_record(memory)["scopes_catalog_changed"])

    def test_the_catalog_history_leaves_the_standard_input_alone(self) -> None:
        # Git does not track the catalog. An MCP server has its messages in the input.
        code = (
            "import sys; from pathlib import Path; "
            "from mem_construct.classification.infrastructure.catalog_files "
            "import committed_catalogs; "
            "print(committed_catalogs(Path(sys.argv[1]))); print(sys.stdin.readline())"
        )
        with subprocess.Popen(
            [sys.executable, "-c", code, str(self.root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as process:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write("client message\n")
            process.stdin.flush()
            self.assertEqual(process.stdout.readline(), "[]\n")
            self.assertEqual(process.stdout.readline(), "client message\n")

    def test_an_older_store_reads_alias_edits_from_the_git_history(self) -> None:
        memory = self.candidate()
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())

        def run_git(*args: str) -> None:
            subprocess.run(["git", "-C", str(self.root), *args], check=True)

        def commit_catalog(message: str) -> None:
            path.write_text(json.dumps(data))
            run_git("add", "-f", ".memory/domains.json")
            run_git("commit", "-qm", message)

        def reopened() -> dict:
            with self.s.db:
                self.s.db.execute("DROP TABLE IF EXISTS judged_catalogs")
            return self.stored_record(memory)

        commit_catalog("Add the catalog.")
        path.write_text("{")
        run_git("commit", "-qam", "Break the catalog.")
        data["domains"][0]["aliases"] = ["one more alias"]
        commit_catalog("Add an alias.")
        self.assertFalse(reopened()["scopes_catalog_changed"])
        # A merge can hold a catalog that neither parent has.
        run_git("checkout", "-qb", "side")
        data["domains"][0]["aliases"] = ["side alias"]
        commit_catalog("Add a side alias.")
        run_git("checkout", "-q", "-")
        data["domains"][0]["aliases"] = ["main alias"]
        commit_catalog("Add a main alias.")
        run_git("merge", "-q", "--no-commit", "-s", "ours", "side")
        data["domains"][0]["aliases"] = ["main alias", "side alias"]
        commit_catalog("Merge both aliases.")
        self.api("POST", f"records/{memory}/domains/keep", {})
        data["domains"][0]["aliases"] = []
        commit_catalog("Remove the aliases.")
        self.assertFalse(reopened()["scopes_catalog_changed"])
        data["domains"][0]["description"] = "Another purpose."
        commit_catalog("Change a description.")
        self.assertTrue(reopened()["scopes_catalog_changed"])

    def quiet_catalog(self) -> None:
        catalog = self.root / ".memory/domains.json"
        os.utime(catalog, (time.time() - 600, time.time() - 600))

    def finish_catalog_check(self) -> dict:
        reply = self.api("POST", "catalog/auto-check", {}).json()
        check = self.server.catalog_checks.checks.get(self.digest)
        run = check.running if check else None
        if run is not None:
            run.join(30)
        return reply

    def test_the_automatic_domain_check_waits_for_a_quiet_catalog(self) -> None:
        idle = {**IDLE_CATALOG_RUN}
        # Without a memory that waits, no check starts.
        self.assertEqual(self.finish_catalog_check(), idle)
        memory = self.candidate()
        self.s.edit(memory, "verify", "Read it.")
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        # The reply names the seconds until the catalog counts as quiet.
        wait = self.finish_catalog_check()["wait"]
        self.assertTrue(290 < wait <= 300, wait)
        self.quiet_catalog()
        with self.summary_domains() as judge:
            self.assertTrue(self.finish_catalog_check()["running"])
            judge.assert_called_once()
            # A check that ended a moment ago does not start again.
            self.assertEqual(self.finish_catalog_check(), idle)
            judge.assert_called_once()

    def test_the_background_check_judges_and_applies_only_with_the_preferences(
        self,
    ) -> None:
        memory = self.candidate()
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )
        self.s.edit(memory, "verify", "Read it.")
        billing = json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"

        def check(domain: str, **preferences: str) -> dict:
            self.api("POST", "preferences", preferences)
            self.api("POST", "catalog/domains", {"id": domain, "name": domain.title()})
            self.quiet_catalog()
            self.server.catalog_checks.checks.clear()
            with patch(target, return_value=billing) as judge:
                self.assertTrue(self.finish_catalog_check()["running"])
            record = self.stored_record(memory)
            return {**record, "judged": judge.called}

        # A project without a saved choice runs the check.
        self.assertTrue(check("orders")["judged"])
        # With the preference off, the judge reads nothing.
        off = check("inventory", autoDomainCheck="off")
        self.assertFalse(off["judged"])
        # With it, a difference waits for the user.
        waits = check("returns", autoDomainCheck="on")
        self.assertEqual(waits["domain_review"]["status"], "differs")
        self.assertEqual(json.loads(waits["scopes"]), ["s"])
        self.assertIsNone(waits["automatic_domains"])
        # With both, the suggested domains are saved, and Undo restores the earlier ones.
        applied = check("loyalty", autoDomainApply="on")
        self.assertEqual(json.loads(applied["scopes"]), ["b"])
        self.assertEqual(
            applied["automatic_domains"],
            {"previous": ["s"], "reasons": {"b": "Billing."}},
        )
        self.assertIsNone(applied["domain_review"])
        self.assertFalse(applied["scopes_catalog_changed"])
        undo = f"records/{memory}/domains/undo"
        restored = self.api("POST", undo, {}).json()
        self.assertEqual(json.loads(restored["scopes"]), ["s"])
        self.assertIsNone(restored["automatic_domains"])
        self.assertFalse(restored["scopes_catalog_changed"])
        self.assertEqual(self.api("POST", undo, {}).status, 400)
        # Keep drops the Undo and leaves the saved domains.
        again = check("vouchers", autoDomainApply="on")
        self.assertEqual(again["automatic_domains"]["previous"], ["s"])
        # A change of an earlier version has no reasons.
        self.s.db.execute("UPDATE automatic_domain_changes SET reasons=NULL")
        self.s.db.commit()
        self.assertEqual(self.stored_record(memory)["automatic_domains"]["reasons"], {})
        keep = f"records/{memory}/domains/automatic/keep"
        kept = self.api("POST", keep, {}).json()
        self.assertEqual(json.loads(kept["scopes"]), ["b"])
        self.assertIsNone(kept["automatic_domains"])
        self.assertEqual(self.api("POST", undo, {}).status, 400)
        self.assertEqual(self.api("POST", keep, {}).status, 200)

    def settle_memories(self) -> dict:
        """Start the memory check of Tidy up, and wait for its end."""
        reply = self.api("POST", "catalog/tidy/memories", {})
        self.assertEqual(reply.status, 200, reply.body)
        checks = self.server.catalog_checks.checks[self.digest]
        while (run := checks.running) is not None:
            run.join(30)
        return self.api("GET", "catalog/tidy").json()

    def test_tidy_up_settles_the_memories_at_once_and_keeps_their_undo(self) -> None:
        memories = [self.candidate(f"Rule {number}.") for number in range(3)]
        for memory in memories:
            scopes = {"scopes": ["s"], "expect": "candidate"}
            self.api("POST", f"records/{memory}/scope", scopes)
            self.s.edit(memory, "verify", "Read it.")
        # The checks of the project stay as the user set them.
        self.api("POST", "preferences", {"autoDomainCheck": "off"})
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        left = self.api("GET", "catalog/tidy").json()["left"]
        self.assertEqual((left["memories"], left["judged"]), (3, 0))
        billing = json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        answers = [billing, RuntimeError("Codex timed out."), billing]
        with patch(target, side_effect=answers) as judge:
            found = self.settle_memories()
        # The catalog changed a moment ago, and the check did not wait.
        self.assertEqual(judge.call_count, 3)
        self.assertEqual((found["left"]["memories"], found["left"]["judged"]), (1, 2))
        # The next run reads only the memory without an answer.
        with patch(target, return_value=billing) as judge:
            found = self.settle_memories()
        judge.assert_called_once()
        self.assertEqual((found["left"]["memories"], found["left"]["judged"]), (0, 3))
        self.assertEqual(found["memory_run"], IDLE_CATALOG_RUN)
        undo = f"records/{memories[0]}/domains/undo"
        restored = self.api("POST", undo, {}).json()
        self.assertEqual(json.loads(restored["scopes"]), ["s"])
        # The user decided, so another run leaves the memory alone.
        with patch(target, return_value=billing) as judge:
            self.settle_memories()
        judge.assert_not_called()
        self.assertEqual(json.loads(self.stored_record(memories[0])["scopes"]), ["s"])

    def test_tidy_up_saves_the_suggestions_that_already_wait(self) -> None:
        memory = self.candidate()
        self.s.edit(memory, "verify", "Read it.")
        before = json.loads(self.stored_record(memory)["scopes"])
        other = next(key for key in ("b", "s") if [key] != before)
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.quiet_catalog()
        answer = json.dumps({"suggestions": [{"id": other, "reason": "It fits."}]})
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, return_value=answer) as judge:
            self.finish_catalog_check()
            self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), before)
            found = self.settle_memories()
        judge.assert_called_once()
        self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), [other])
        self.assertEqual((found["left"]["memories"], found["left"]["judged"]), (0, 1))

    def test_one_judge_reads_the_memories_and_a_newer_decision_stays(self) -> None:
        memories = [self.candidate(f"Rule {number}.") for number in range(2)]
        for memory in memories:
            self.s.edit(memory, "verify", "Read it.")
            self.s.edit(memory, "scope", "", scopes=["s"])
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        billing = json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})
        names = []

        def answer(judge: JudgeAgent, *args: object) -> str:
            names.append(judge.name)
            if len(names) == 1:
                # The user selects another judge and corrects the memory meanwhile.
                os.environ["MEMORY_JUDGE_PROVIDER"] = "claude"
                for memory in memories:
                    if "Rule 0." in str(args) and memory == memories[0]:
                        body = {"scopes": ["r"], "expect": "active"}
                        self.api("POST", f"records/{memory}/scope", body)
            return billing

        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with (
            patch.dict(os.environ, {"MEMORY_JUDGE_PROVIDER": "codex"}),
            patch(target, side_effect=answer),
        ):
            found = self.settle_memories()
        self.assertEqual(names, ["Codex", "Codex"])
        saved = [
            json.loads(self.stored_record(memory)["scopes"]) for memory in memories
        ]
        self.assertEqual(saved, [["r"], ["b"]])
        self.assertEqual((found["left"]["memories"], found["left"]["judged"]), (0, 1))

    def test_a_decision_on_a_queued_memory_stays(self) -> None:
        memories = [self.candidate(f"Rule {number}.") for number in range(2)]
        for memory in memories:
            self.s.edit(memory, "verify", "Read it.")
            self.s.edit(memory, "scope", "", scopes=["project"])
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        read = []

        def answer(judge: object, prompt: str, *args: object) -> str:
            read.append(next(n for n in range(2) if f"Rule {n}." in prompt))
            other = memories[1 - read[0]]
            body = {"scopes": ["r"], "expect": "active"}
            self.api("POST", f"records/{other}/scope", body)
            return json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})

        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, side_effect=answer):
            self.settle_memories()
        self.assertEqual(len(read), 1)
        first, other = memories[read[0]], memories[1 - read[0]]
        self.assertEqual(json.loads(self.stored_record(other)["scopes"]), ["r"])
        # Undo restores the scope of the whole project, which is no domain of the catalog.
        self.assertEqual(json.loads(self.stored_record(first)["scopes"]), ["b"])
        self.api("POST", f"records/{first}/domains/undo", {})
        self.assertEqual(json.loads(self.stored_record(first)["scopes"]), ["project"])

    def test_undo_leaves_out_a_domain_that_left_the_catalog(self) -> None:
        memory = self.candidate()
        self.s.edit(memory, "verify", "Read it.")
        self.s.edit(memory, "scope", "", scopes=["r", "s"])
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        data["domains"] = [node for node in data["domains"] if node["id"] != "r"]
        path.write_text(json.dumps(data))
        billing = json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, return_value=billing):
            self.settle_memories()
        self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), ["b"])
        reply = self.api("POST", f"records/{memory}/domains/undo", {})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), ["s"])

    def test_a_requested_memory_check_follows_the_check_that_runs(self) -> None:
        for number in range(2):
            self.s.edit(self.candidate(f"Rule {number}."), "verify", "Read it.")
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.quiet_catalog()
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        checks = self.server.catalog_checks
        ran = []

        def requested(open_store: object, proceed: Callable[[int, int], bool]) -> None:
            ran.append(checks.checks[self.digest].running)
            proceed(0, 2)
            checks.stop(self.digest)
            proceed(0, 2)

        def judge(*args: object, **kwargs: object) -> str:
            checks.start_requested(self.digest, requested, CHECK_STOPPED_BY_REQUEST)
            self.assertEqual(ran, [])
            return json.dumps({"suggestions": []})

        with patch(target, side_effect=judge):
            self.api("POST", "catalog/auto-check", {})
            while (run := checks.checks[self.digest].running) is not None:
                run.join(30)
        self.assertEqual(len(ran), 1)
        # A stop of a requested run names no later start.
        self.assertEqual(
            checks.describe(self.digest)["error"], CHECK_STOPPED_BY_REQUEST
        )

    def test_a_background_check_stops_after_three_judge_failures(self) -> None:
        for number in range(4):
            self.s.edit(self.candidate(f"Rule {number}."), "verify", "Read it.")
        self.api("POST", "preferences", {"autoDomainCheck": "on"})
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.quiet_catalog()
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, side_effect=RuntimeError("Codex timed out.")) as judge:
            self.finish_catalog_check()
        self.assertEqual(judge.call_count, 3)
        # The reason shows, and a broken judge is not asked again at once.
        self.server.catalog_checks.checks[self.digest].ended -= 120
        self.assertEqual(
            self.finish_catalog_check(),
            {**IDLE_CATALOG_RUN, "error": "Codex timed out."},
        )
        # The project list names the reason for the Overview.
        project = self.request("GET", "api/projects").json()[0]
        self.assertEqual(project["catalog_check_error"], "Codex timed out.")

    def test_apply_keeps_an_undo_for_a_domain_suggestion(self) -> None:
        memory = self.candidate()
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )
        self.s.edit(memory, "verify", "Read it.")
        apply = f"records/{memory}/domains/apply"
        # Without a suggestion of the judge, nothing applies.
        self.assertEqual(self.api("POST", apply, {}).status, 409)
        self.api("POST", "preferences", {"autoDomainCheck": "on"})
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.quiet_catalog()
        billing = json.dumps({"suggestions": [{"id": "b", "reason": "Billing."}]})
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, return_value=billing):
            self.finish_catalog_check()
        self.assertEqual(json.loads(self.stored_record(memory)["scopes"]), ["s"])

        # Apply all of the Memories page saves the suggestion with its Undo.
        applied = self.api("POST", apply, {}).json()
        self.assertEqual(json.loads(applied["scopes"]), ["b"])
        self.assertEqual(
            applied["automatic_domains"],
            {"previous": ["s"], "reasons": {"b": "Billing."}},
        )
        # The project list counts the memory for the Overview.
        project = self.request("GET", "api/projects").json()[0]
        self.assertEqual(project["automatic_domains"], 1)
        self.assertIsNone(project["catalog_check_error"])
        # The Active tab cannot list an archived memory, so the count leaves it out until a restore.
        for operation, count in (("forget", 0), ("restore", 1)):
            self.s.edit(memory, operation, "")
            project = self.request("GET", "api/projects").json()[0]
            self.assertEqual(project["automatic_domains"], count, operation)
        self.assertEqual(self.api("POST", apply, {}).status, 409)
        # New domains from the user end the change, and the earlier choice brings it back.
        for scopes, count in ((["s", "b"], 0), (["b"], 1)):
            self.s.edit(memory, "scope", "", scopes=scopes)
            project = self.request("GET", "api/projects").json()[0]
            self.assertEqual(project["automatic_domains"], count, scopes)
        restored = self.api("POST", f"records/{memory}/domains/undo", {}).json()
        self.assertEqual(json.loads(restored["scopes"]), ["s"])
        project = self.request("GET", "api/projects").json()[0]
        self.assertEqual(project["automatic_domains"], 0)

    def test_the_user_stops_a_background_check_after_its_current_memory(self) -> None:
        for number in range(4):
            self.s.edit(self.candidate(f"Rule {number}."), "verify", "Read it.")
        self.api("POST", "preferences", {"autoDomainCheck": "on"})
        self.api("POST", "catalog/domains", {"id": "inventory", "name": "Inventory"})
        self.quiet_catalog()
        seen = []

        def judge(*args: object, **kwargs: object) -> str:
            # The page reads the progress while the judge works, and then asks for the stop.
            seen.append(self.server.catalog_checks.checks[self.digest].describe_run())
            self.server.catalog_checks.stop(self.digest)
            seen.append(self.server.catalog_checks.checks[self.digest].describe_run())
            return json.dumps({"suggestions": []})

        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, side_effect=judge):
            self.finish_catalog_check()
        running = {**IDLE_CATALOG_RUN, "running": True, "total": 4}
        self.assertEqual(seen, [running, {**running, "stopping": True}])
        # The other three memories wait, and the check does not start again at once.
        self.server.catalog_checks.checks[self.digest].ended -= 120
        stopped = {**IDLE_CATALOG_RUN, "error": CHECK_STOPPED}
        self.assertEqual(self.finish_catalog_check(), stopped)
        # A stop without a running check changes nothing, also for an unknown project.
        stop = "catalog/auto-check/stop"
        self.assertEqual(self.api("POST", stop, {}).json(), stopped)
        unknown = "0" * 64
        reply = self.request("POST", f"api/projects/{unknown}/{stop}", {})
        self.assertEqual(reply.json(), IDLE_CATALOG_RUN)
        self.assertNotIn(unknown, self.server.catalog_checks.checks)

        # A later catalog change ends the wait of the stopped check.
        self.api("POST", "catalog/domains", {"id": "returns", "name": "Returns"})
        waiting = self.finish_catalog_check()
        self.assertGreater(waiting["wait"], 0)
        self.assertIsNone(waiting["error"])
        self.quiet_catalog()
        calls = []

        def last(*args: object, **kwargs: object) -> str:
            # A stop during the last memory leaves nothing to check.
            run = self.server.catalog_checks.checks[self.digest].describe_run()
            calls.append(run["done"])
            if run["done"] == run["total"] - 1:
                self.server.catalog_checks.stop(self.digest)
            return json.dumps({"suggestions": []})

        with patch(target, side_effect=last):
            self.assertTrue(self.finish_catalog_check()["running"])
        self.assertTrue(calls)
        self.server.catalog_checks.checks[self.digest].ended -= 120
        self.assertEqual(self.finish_catalog_check(), IDLE_CATALOG_RUN)

    def test_the_judge_sorts_the_latest_failed_check_run(self) -> None:
        memory = self.record("Ship in one box.", "s")
        self.s.save_check(memory, PASS)
        version = self.s.inspect(memory)["record_version"]
        path = f"records/{memory}/check/sort"
        # Nothing failed, so nothing waits for the judge.
        self.assertEqual(self.api("POST", path, {}).status, 400)
        self.s.record_recheck(
            memory, PASS, version, exit_code=4, output="ERROR: not found: t.py::box"
        )

        def sort(answer: object) -> dict:
            target = "mem_construct.agents.infrastructure.check_verdict.run_agent"
            with patch(target) as codex:
                if isinstance(answer, Exception):
                    codex.side_effect = answer
                else:
                    codex.return_value = json.dumps(answer)
                reply = self.api("POST", path, {})
            self.assertEqual(reply.status, 200, reply.body)
            if not isinstance(answer, Exception):
                prompt = codex.call_args.args[1]
                self.assertIn("Ship in one box.", prompt)
                self.assertIn("not found: t.py::box", prompt)
                # The judge can read the repository at the current commit.
                self.assertEqual(codex.call_args.args[3].commit, self.s.head())
            return reply.json()["check_verdict"]

        moved = ["pytest", "t.py::test_box[one]"]
        broken = sort(
            {"verdict": "broken", "reason": "The test moved.", "command": moved}
        )
        self.assertEqual(
            (broken["verdict"], broken["reason"], broken["command"]),
            ("broken", "The test moved.", moved),
        )
        # An invalid answer is kept as a failed verdict, so the user can ask again.
        for answer in (
            {"verdict": "disproved", "reason": "No.", "command": moved},
            {"verdict": "unknown", "reason": "No.", "command": None},
            {"verdict": "broken", "reason": "", "command": None},
            # The schema requires every field and no other.
            {"verdict": "disproved", "reason": "No."},
            {"verdict": "environment", "reason": "No.", "command": None, "x": 1},
            RuntimeError("Codex timed out."),
        ):
            self.assertEqual(sort(answer)["verdict"], "failed", answer)
        self.assertEqual(
            self.stored_record(memory)["check_verdict"]["reason"], "Codex timed out."
        )
        # A saved check runs in every worktree, so a machine-bound command is dropped.
        local = ["pytest", str(self.root / "t.py")]
        kept = sort({"verdict": "broken", "reason": "Moved.", "command": local})
        self.assertEqual((kept["verdict"], kept["command"]), ("broken", None))
        self.assertIn("non-portable argument", kept["reason"])

        # A judge failure keeps a verdict that another request saved meanwhile.
        seq = self.s.latest_check_failure(memory)["seq"]
        started = self.stored_record(memory)["check_verdict"]["checked"]
        newer = CheckVerdict(
            verdict="disproved", reason="Read.", command=None, checked=9.0
        )
        self.s.save_check_verdict(memory, seq, newer, started)
        late = CheckVerdict(
            verdict="failed", reason="Timed out.", command=None, checked=10.0
        )
        self.s.save_check_verdict(memory, seq, late, started)
        self.assertEqual(
            self.stored_record(memory)["check_verdict"]["verdict"], "disproved"
        )
        # A request that saw the newer verdict records its own failure.
        self.s.save_check_verdict(memory, seq, late, 9.0)
        self.assertEqual(
            self.stored_record(memory)["check_verdict"]["verdict"], "failed"
        )

        # A secret in the saved command stays out of the prompt.
        secret = [*PASS, "--token=abc123secret"]
        self.s.save_check(memory, secret)
        self.s.record_recheck(memory, secret, version, exit_code=1, output="boom")
        with patch(
            "mem_construct.agents.infrastructure.check_verdict.run_agent",
            return_value=json.dumps(
                {"verdict": "environment", "reason": "Tools.", "command": None}
            ),
        ) as codex:
            self.api("POST", path, {})
        self.assertNotIn("abc123secret", codex.call_args.args[1])
        self.s.save_check(memory, PASS)

        # A later run of the check has no verdict yet.
        self.s.record_recheck(memory, PASS, version, exit_code=1, output="boom")
        self.assertIsNone(self.stored_record(memory)["check_verdict"])

        # A run that ends while the judge reads replaces the judged failure.
        def rerun(*_: object) -> str:
            # The server thread needs its own store connection.
            with closing(Store(self.root)) as store:
                store.record_recheck(memory, PASS, version, exit_code=1, output="again")
            return json.dumps(
                {"verdict": "environment", "reason": "Flaky.", "command": None}
            )

        target = "mem_construct.agents.infrastructure.check_verdict.run_agent"
        with patch(target, side_effect=rerun):
            replaced = self.api("POST", path, {})
        self.assertEqual(replaced.status, 400)
        self.assertIn("newer run", replaced.json()["error"])
        self.assertIsNone(self.stored_record(memory)["check_verdict"])
        self.s.record_recheck(memory, PASS, version, exit_code=0)
        self.assertEqual(self.api("POST", path, {}).status, 400)

    def test_a_check_verdict_that_needs_a_decision_reaches_the_user(self) -> None:
        memory = self.record("Ship in one box.", "s")
        self.s.save_check(memory, PASS)
        path = f"records/{memory}/check/contradict"

        def judge(verdict: str, command: list[str] | None = None) -> None:
            version = self.s.inspect(memory)["record_version"]
            self.s.record_recheck(memory, PASS, version, exit_code=1, output="E")
            seq = self.s.latest_check_failure(memory)["seq"]
            answer = CheckVerdict(
                verdict=verdict, reason="Read.", command=command, checked=1.0
            )
            self.s.save_check_verdict(memory, seq, answer)

        def queued() -> tuple[bool, list[bool]]:
            (summary,) = self.api("GET", "attention").json()["records"]
            reviews = self.api("GET", "dashboard").json()["reviews"]
            return summary["check_review_open"], [
                r["review"] == "check" for r in reviews
            ]

        for verdict, command in (
            ("environment", None),
            ("broken", None),
            ("unrelated", None),
            ("failed", None),
        ):
            judge(verdict, command)
            self.assertEqual(queued(), (False, []), verdict)
        for verdict in ("broken", "unrelated"):
            judge(verdict, ["pytest", "t.py::new"])
            self.assertEqual(queued(), (True, [True]), verdict)
        version = self.s.inspect(memory)["record_version"]
        body = {"record_version": version, "verdict_checked": 1.0}
        self.assertEqual(self.api("POST", path, body).status, 400)
        # A passing run ends the review.
        self.s.record_recheck(memory, PASS, version, exit_code=0)
        self.assertEqual(queued(), (False, []))
        # A new proof ends the review too.
        judge("disproved")
        self.assertEqual(queued(), (True, [True]))
        self.s.edit(memory, "verify", "The box rule still holds.")
        self.assertEqual(queued(), (False, []))

        judge("disproved")
        version = self.s.inspect(memory)["record_version"]
        # The user read an earlier verdict.
        stale = self.api(
            "POST", path, {"record_version": version, "verdict_checked": 0.5}
        )
        self.assertEqual(stale.json()["code"], "record_changed")
        contradicted = self.api(
            "POST", path, {"record_version": version, "verdict_checked": 1.0}
        )
        self.assertEqual(contradicted.status, 200, contradicted.body)
        self.assertEqual(contradicted.json()["status"], "contradicted")
        history = self.s.record_review_history(memory)[-1]
        self.assertEqual((history["event"], history["reason"]), ("contradict", "Read."))
        self.assertIn("Exit code: 1", history["evidence"])
        self.assertEqual(self.s.open_check_reviews(), [])

    def test_record_revalidation_keeps_results_until_a_decision(self):
        memory = self.candidate()
        self.api(
            "POST", f"records/{memory}/scope", {"scopes": ["s"], "expect": "candidate"}
        )

        def record() -> dict:
            return self.stored_record(memory)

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

    def test_the_server_never_runs_a_check(self):
        memory = self.candidate(check=self.marking())
        active = self.record("Ship in one box.", "s")
        self.s.save_check(active, self.marking())
        for record, purpose in ((memory, "proposed"), (active, "saved")):
            path = f"records/{record}/check"
            body = {"purpose": purpose, "command": self.marking()}
            self.assertEqual(self.api("GET", f"{path}?purpose={purpose}").status, 404)
            self.assertEqual(self.api("POST", path, body).status, 404)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_manual_check_keeps_review_history(self):
        memory = self.candidate()
        steps = "Run the resolver test with mixed routing."
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO proposed_checks(memory,command) VALUES(?,?)",
                (memory, json.dumps([steps])),
            )
        record = self.s.inspect(memory)
        self.assertEqual(record["manual_check"], steps)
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

    def test_metrics_separate_explicit_skips_and_missing_decisions(self):
        self.s.record_stop("new", True)
        self.s.record_stop("old", True)
        self.s.skip_memory("old", "Only existing knowledge.")
        self.assertEqual(
            self.api("GET", "metrics").json()["capture"],
            {"submitted": 0, "skipped": 1, "missing": 1, "extracted": 0},
        )
        self.s.submit("old", "A refund needs a reason.", "Verified.")
        self.assertEqual(self.api("GET", "metrics").json()["capture"]["submitted"], 1)
        self.assertEqual(self.api("GET", "metrics").json()["capture"]["skipped"], 0)

    def test_a_failed_recheck_warns_without_a_project_badge(self):
        memory = self.record("Ship in one box.", "s")
        self.s.save_check(memory, PASS)
        version = self.s.inspect(memory)["record_version"]
        self.s.record_recheck(memory, PASS, version, exit_code=1)
        self.assertEqual(self.s.inspect(memory)["status"], "active")
        self.assertTrue(self.api("GET", "records").json()[0]["check_failed"])
        events = self.api("GET", "timeline").json()
        self.assertEqual(events[0]["action"], "check failed")
        # A failed check alone waits for no decision of the user.
        self.assertEqual(self.api("GET", "dashboard").json()["reviews"], [])
        (summary,) = self.api("GET", "attention").json()["records"]
        self.assertNotIn("check_failed", summary)
        self.s.save_check(memory, PASS)
        self.assertFalse(self.api("GET", "records").json()[0]["check_failed"])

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
assert.equal(button.attrs["aria-controls"], "record-detail-1");
assert.ok(walk(table).find(node => node.attrs.id === "record-detail-1").attrs.hidden);
assert.equal(walk(table).some(node=>node.tag==="aside"),false);
assert.match(text(button), /A long claim/);
assert.equal(walk(table).some(node => node.attrs.class === "record-claim"), true);
assert.match(text(table), /Refunds/);
assert.doesNotMatch(text(table), /r \(Refunds\)/);
assert.equal(context.domainName("r"), "Refunds");
const evidence = context.verificationEvidence({...record, proof: "Owner checked boundary cases.", saved_check: ["test"], saved_check_revision: "abc123"});
assert.match(text(evidence), /Owner checked boundary cases/);
assert.match(text(evidence), /abc123/);
assert.match(text(evidence), /passed at revision abc123.*for a current result|for a current result.*passed at revision abc123/s);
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
        self.s.record_recheck(active, PASS, version, exit_code=1)
        self.s.propose_aliases("old", "s", ["parcel post"])
        self.s.update_task_summary("new", self.refund_summary(), None)
        self.s.dismiss_task("old", True)
        data = self.api("GET", "dashboard").json()
        # A failed check alone stays out of the overview.
        self.assertEqual([r["id"] for r in data["reviews"]], [pending])
        self.assertNotIn("proof", data["reviews"][0])
        self.assertEqual(data["aliases"][0]["alias"], "parcel post")
        self.assertEqual([t["title"] for t in data["tasks"]], ["Fix the refund export"])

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
        # Accepting keeps the catalog file untouched and exposes local aliases.
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        shipping = next(d for d in catalog["domains"] if d["id"] == "s")
        self.assertNotIn("aliases", shipping)
        local = self.api("GET", "aliases/local").json()
        self.assertEqual([p["alias"] for p in local], ["parcel post", "freight"])
        # The Overview counts the aliases that apply only here.
        self.assertEqual(self.api("GET", "dashboard").json()["unshared_aliases"], 2)
        (project,) = self.request("GET", "api/projects").json()
        self.assertEqual(project["unshared_aliases"], 2)

        # Promoting writes selected local aliases to the catalog file. The plan of Tidy up
        # stays the plan of the catalog, because this computer used the aliases already.
        target = "mem_construct.agents.infrastructure.domain_suggestions.run_agent"
        with patch(target, return_value=json.dumps({"suggestions": []})):
            self.api("POST", "catalog/tidy/prepare", {})
        promoted = self.api("POST", "aliases/promote", {"ids": [ids[0]]})
        self.assertEqual(promoted.status, 200)
        self.assertEqual(
            [p["alias"] for p in promoted.json()["promoted"]], ["parcel post"]
        )
        catalog = json.loads((self.root / ".memory/domains.json").read_text())
        shipping = next(d for d in catalog["domains"] if d["id"] == "s")
        self.assertEqual(shipping["aliases"], ["parcel post"])
        plan = self.api("GET", "catalog/tidy").json()["plan"]
        health = self.api("POST", "catalog/domains/health", {"recent": 10}).json()
        self.assertEqual(plan["catalog_version"], health["version"])
        self.assertEqual(
            [p["alias"] for p in self.api("GET", "aliases/local").json()], ["freight"]
        )
        # A promotion writes no store, so the project list counts again.
        (project,) = self.request("GET", "api/projects").json()
        self.assertEqual(project["unshared_aliases"], 1)
        promoted_all = self.api("POST", "aliases/promote", {"all": True})
        self.assertEqual(promoted_all.status, 200)
        self.assertEqual(self.api("GET", "aliases/local").json(), [])
        self.assertEqual(self.api("GET", "dashboard").json()["unshared_aliases"], 0)
        for bad_promote in (
            {},
            {"ids": []},
            {"ids": [1], "all": True},
            {"all": False},
            {"ids": [ids[2]]},
        ):
            self.assertEqual(
                self.api("POST", "aliases/promote", bad_promote).status,
                400,
                bad_promote,
            )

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
        for field in ("proposed_verdict", "verdict_history", "verdict"):
            self.assertNotIn(field, first)
        projects = self.request("GET", "api/projects").json()
        self.assertEqual(projects[0]["pending_verdicts"], 0)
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

    def test_deliveries_keep_one_preview_per_memory_until_deletion(self) -> None:
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        self.s.recall("new", "refund rounding again")
        path = "tasks/delivered?task=new"
        self.assertEqual(
            self.api("GET", path).json(), {str(memory): "Refunds round down."}
        )
        self.assertEqual(self.api("GET", "tasks/delivered?task=old").json(), {})
        self.assertEqual(self.api("GET", "tasks/delivered").status, 400)
        self.s.edit(memory, "forget")
        response = self.api(
            "POST", f"records/{memory}/delete", self.deletion_body(memory)
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.api("GET", path).json(), {})
        self.assertEqual(self.s.task_item("new")["delivered"], [memory])

    def test_produced_memories_are_loaded_for_one_source_task(self) -> None:
        verified = self.record("Refunds round down.", "r")
        pending = self.s.submit(
            "old", "Refund totals exclude fees.", "Test output.", ["r"]
        )
        self.s.recall("new", "refund rounding")

        tasks = {task["id"]: task for task in self.api("GET", "tasks").json()}
        self.assertEqual(tasks["new"]["delivered"], [verified])
        self.assertNotIn("produced", tasks["old"])
        self.assertEqual(tasks["old"]["created_count"], 2)
        self.assertEqual(tasks["new"]["created_count"], 0)
        self.assertEqual(self.api("GET", "tasks/produced?task=new").json(), [])
        self.assertEqual(
            self.api("GET", "tasks/produced?task=old").json(),
            [
                {
                    "id": verified,
                    "status": "active",
                    "preview": "Refunds round down.",
                    "held_by": None,
                },
                {
                    "id": pending["id"],
                    "status": "candidate",
                    "preview": "Refund totals exclude fees.",
                    "held_by": None,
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

        for missing in (str(2**63 - 1), str(2**63), "9" * 100):
            with self.subTest(memory=missing):
                self.assertEqual(
                    self.api("GET", f"records/{missing}/review").status, 404
                )

    def test_an_accepted_recommendation_keeps_the_longest_judge_evidence(self) -> None:
        memory = self.s.submit("old", "Refunds exclude fees.", "Test output.")["id"]
        proof = "Accepted the judge recommendation: " + "é" * EVIDENCE_MAX_CHARS
        reply = self.api("POST", f"records/{memory}/verify", {"proof": proof})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(self.s.inspect(memory)["proof"], proof)

    def test_task_title_uses_the_request_after_a_long_attachment_list(self) -> None:
        prompt = (
            "# Files mentioned by the user:\n"
            + "file.png\n" * 50
            + "## My request:\nfix&#x20; # Show A &amp; B **Description:** Details"
        )
        self.s.recall("new", prompt)
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual(task["query_title"], "Show A & B")
        self.assertTrue(task["query_shortened"])
        self.assertEqual(task["first_query"], prompt[:300])
        self.assertEqual(self.api("GET", "tasks/query?task=new").json(), prompt)
        self.assertEqual(self.api("GET", "tasks/query").status, 400)
        self.assertEqual(self.s.task_title("new"), "Show A & B")

    def test_task_query_uses_only_the_reviewed_turn(self) -> None:
        self.s.recall("old", "Unrelated first request", "first")
        self.s.recall("old", "fix&#x20;\n# **Refund export**", "reviewed")
        self.s.record_host_turn("old", "source", "reviewed", None)
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO change_reviews SELECT 'new','old','tree',rowid,NULL "
                "FROM host_turns WHERE task='old' AND turn='reviewed'"
            )
        task = next(t for t in self.api("GET", "tasks").json() if t["id"] == "new")
        self.assertEqual(task["query_title"], "Refund export")
        self.assertEqual(
            self.api("GET", "tasks/query?task=new").json(),
            "fix&#x20;\n# **Refund export**",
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
        with self.s.db:
            self.s.db.execute("UPDATE summary_pushes SET review='new'")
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

    def test_catalog_requests_accept_the_judge_of_the_project_settings(self) -> None:
        path = self.root / ".memory/domains.json"
        data = json.loads(path.read_text())
        billing = next(d for d in data["domains"] if d["id"] == "b")
        billing["aliases"] = ["shipping label"]
        path.write_text(json.dumps(data))
        settings = {
            "version": 1,
            "profile": "custom",
            "settings": {"MEMORY_JUDGE_PROVIDER": "claude"},
        }
        (self.s.folder / "settings.json").write_text(json.dumps(settings))
        agent = self.api("GET", "judge").json()["agent"]
        self.assertEqual(agent, "Claude")

        overlap = {"domain": "b", "alias": "shipping label", "also_labels": "s"}
        keep = {
            "action": "keep",
            "id": "b",
            "add_aliases": [],
            "drop_aliases": [],
            "reason": "Both domains use the term.",
        }
        for path_name, body, answer in (
            ("catalog/tidy/prepare", {}, {"suggestions": []}),
            ("catalog/overlaps/suggest", {"overlaps": [overlap]}, keep),
        ):
            with (
                self.subTest(path_name),
                patch(
                    "mem_construct.agents.infrastructure.domain_suggestions.run_agent",
                    return_value=json.dumps(answer),
                ) as judge,
            ):
                reply = self.api("POST", path_name, {**body, "agent": agent})
                self.assertEqual(reply.status, 200, reply.body)
                self.assertTrue(judge.called)
                self.assertEqual(judge.call_args.args[0].name, "Claude")
                judge.reset_mock()
                refused = self.api("POST", path_name, {**body, "agent": "Codex"})
                self.assertEqual(refused.status, 400)
                judge.assert_not_called()

    def summary_domains(self, suggestions=()):
        """Return domain suggestions without a judge CLI."""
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
        with patch(
            "mem_construct.ui.interface.handler.run_summary_generation",
            return_value=self.summary_proposal(),
        ) as generate:
            generated = self.api("POST", "tasks/summary/generate", body)
        self.assertEqual(generated.status, 200, generated.body)
        self.assertIn("Keep the accepted constraints.", generate.call_args.args[1])
        return body

    def test_summary_generation_waits_for_apply_and_ignores_browser_content(self):
        refused = self.api(
            "POST", "tasks/summary/preview", {"task": "new", "reassess": True}
        )
        self.assertEqual(refused.status, 400, refused.body)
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

            with patch(
                "mem_construct.ui.interface.handler.run_summary_generation",
                side_effect=slow_generation,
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
        prepared = self.server.pending_summaries[preview["token"]]["prepared"]
        self.assertEqual(preview["prompt_chars"], len(prepared.prompt))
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
            self.summary_domains() as domains,
        ):
            for _ in range(2):
                reply = self.api("POST", "tasks/summary/generate", body)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.json()["domain_suggestions"], [])
            generate.assert_called_once()
            domains.assert_not_called()
        self.assertIsNone(self.s.task_summary("new"))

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
confirmRequest = async () => true;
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
  context.navigator = {clipboard: {writeText: async value => {context.copied = value;}}};
  const sent = requests.length;
  await find("button", "Check with agent").onclick();
  assert.match(context.copied, /memory #7[^]*Missing assertion[^]*No test[^]*Which date\?[^]*Read the test/);
  assert.match(text(context.dialog), /Task copied/);
  context.navigator.clipboard.writeText = async () => {throw new Error("Clipboard blocked.");};
  await find("button", "Check with agent").onclick();
  assert.match(text(context.dialog), /Clipboard blocked/);
  assert.equal(requests.length, sent);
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

  // Repository evidence gives the same hand-off and no test steps in the dialog.
  await find("button", "Check with agent").onclick();
  assert.doesNotMatch(text(context.dialog), /Or select Verify against repository/);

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
  assert.doesNotMatch(text(context.dialog), /Edit domains|Suggested domains/);
  assert.equal(find("input"), undefined);

  context.updateSummaryDialog({id: "task", summary: saved}, () => {});
  const domainSubmit = find("button", "Generate proposal");
  answers = [{token: "domains", prompt_chars: 10}, {current_summary: saved, proposal: {...saved, title: "New title"}, covered_turn: null, domain_suggestions: [{id: "r", reason: "Refunds."}]}];
  await domainSubmit.onclick();
  assert.doesNotMatch(text(context.dialog), /Suggested domains/);
  assert.equal(find("input"), undefined);
  answers = [{task: {}}];
  await domainSubmit.onclick();
  assert.equal(requests.at(-1).path, "tasks/summary/apply");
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

    def test_candidates_name_their_source_task(self) -> None:
        memory = self.candidate()
        first = self.api("GET", "candidates").json()[0]
        self.assertEqual(first["task_title"], self.s.task_title("old"))
        self.s.update_task_summary("old", self.refund_summary(), None)
        self.assertEqual(
            self.api("GET", "candidates").json()[0]["task_title"],
            "Fix the refund export",
        )
        review = self.api("GET", f"records/{memory}/review")
        self.assertEqual(review.json()["task_title"], "Fix the refund export")
        self.assertIsNone(self.s.task_title("absent"))

    def test_assessment_names_a_saved_draft_as_agent_reported(self) -> None:
        mid = self.candidate()
        run = self.s.claim_summary_draft("old")
        summary = {**self.refund_summary(), "validation": ["Day 42 passed."]}
        self.s.save_summary_draft("old", run, summary, 0, None)
        path = f"records/{mid}/assistance/preview"
        prompt = self.api("POST", path, {"mode": "assess"}).json()["prompt"]
        self.assertRegex(
            prompt, r"Latest task summary \(agent-reported\):\n.*Day 42 passed\."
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

    def test_stale_displayed_record_cannot_be_verified(self):
        memory = self.candidate(check=self.marking())
        version = self.s.inspect(memory)["record_version"]
        self.s.edit(memory, "scope", scopes=["s"])
        verify = self.api(
            "POST",
            f"records/{memory}/verify",
            {"proof": "Checked an old version.", "record_version": version},
        )
        self.assertEqual(verify.status, 400, verify.body)
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

    def test_a_removed_source_line_stays_out_of_the_overview(self) -> None:
        commit(self.root)
        memory = self.record("The project has a title.", "s")
        path = f"records/{memory}/source-lines"
        (self.root / "README.md").write_text("title = Refunds\n")
        git = ["git", "-C", str(self.root), "-c", "user.name=t"]
        git += ["-c", "user.email=t@example.com", "commit", "-qam", "Change"]
        subprocess.run(git, check=True)
        lines = [{"path": "README.md", "line": "title = Refunds"}]
        saved = self.api("POST", path, {"lines": lines, "previous": []})
        self.assertEqual(saved.status, 200, saved.body)
        self.assertEqual(saved.json()["source_lines"][0]["state"], "current")
        self.assertEqual(self.api("GET", "dashboard").json()["reviews"], [])

        # Another window still shows the memory without source lines.
        stale = self.api("POST", path, {"lines": [], "previous": []})
        self.assertEqual(stale.status, 400)
        self.assertEqual(stale.json()["code"], "record_changed")
        self.assertEqual(self.api("POST", path, {"previous": lines}).status, 400)

        (self.root / "README.md").write_text("title = Payments\n")
        subprocess.run(git, check=True)
        self.assertEqual(self.api("GET", "dashboard").json()["reviews"], [])
        self.s.save_check(memory, PASS)
        version = self.s.inspect(memory)["record_version"]
        self.s.record_recheck(memory, PASS, version, exit_code=1)
        self.assertEqual(self.api("GET", "dashboard").json()["reviews"], [])
        for previous in (None, "none"):
            body = {"lines": [], "previous": previous}
            self.assertEqual(self.api("POST", path, body).status, 400)
        self.assertEqual(self.s.inspect(memory)["status"], "active")

    def changed_group(
        self, count: int, drafts: list[int] | None = None
    ) -> tuple[list[int], dict, dict]:
        old = {"path": "rules.md", "line": "Refunds round down."}
        new = {"path": "rules.md", "line": "Refunds always round down."}
        ids = []
        for source in (old, new):
            (self.root / "rules.md").write_text(source["line"] + "\n")
            subprocess.run(["git", "-C", str(self.root), "add", "rules.md"], check=True)
            commit(self.root)
            if source == old:
                for index in range(count):
                    memory = self.record(f"Refunds round down for item {index}.", "r")
                    self.s.save_source_lines(memory, [source])
                    ids.append(memory)
                    if drafts is not None:
                        draft = self.s.create_record_revision(
                            memory,
                            dict(
                                text="Round down refunds.",
                                evidence="See rules.md.",
                                example=None,
                                check=None,
                            ),
                            expected_version=self.s.inspect(memory)["record_version"],
                        )
                        drafts.append(draft["id"])
        return ids, {"commit": self.s.head(), "memories": ids}, new

    def decision(self, memory: int, action: str, **fields: object) -> dict:
        return {
            "memory": memory,
            "action": action,
            "meaning_change": "New requirement." if action == "revise" else "",
            "reason": "See rules.md.",
            "verification": "Test a fractional refund.",
            "lines": [],
            "revision": None,
            **fields,
        }

    def test_direct_approval_without_lines_ignores_only_unrelated_commits(self) -> None:
        candidates = []
        _, _, new = self.changed_group(1, candidates)
        memory = candidates[0]
        self.s.save_source_lines(memory, [])
        path = f"records/{memory}/verify"
        body = {
            "expect": "candidate",
            "record_version": self.s.inspect(memory)["record_version"],
            "proof": "UI",
        }
        embed = "mem_construct.memory.application.store_records.embed"

        def add_line(texts: list[str]) -> None:
            with closing(Store(self.root)) as writer:
                writer.save_source_lines(memory, [new])

        with patch(embed, add_line):
            self.assertEqual(self.api("POST", path, body).status, 400)
        self.s.save_source_lines(memory, [])

        def unrelated_commit(texts: list[str]) -> None:
            (self.root / "other.md").write_text("Separate work.")
            subprocess.run(["git", "-C", str(self.root), "add", "other.md"], check=True)
            commit(self.root)

        with patch(embed, unrelated_commit):
            self.assertEqual(self.api("POST", path, body).status, 200)

    def test_direct_approval_cannot_activate_a_revision_with_removed_sources(
        self,
    ) -> None:
        candidates = []
        ids, _, new = self.changed_group(1, candidates)
        draft = self.s.inspect(candidates[0])
        path = f"records/{draft['id']}/verify"
        body = {
            "expect": "candidate",
            "record_version": draft["record_version"],
            "proof": "UI",
        }
        refused = self.api("POST", path, body)
        self.assertEqual(refused.status, 400)
        self.assertEqual(refused.json()["code"], "record_changed")
        self.assertEqual(self.s.inspect(ids[0])["status"], "active")
        self.assertEqual(self.s.inspect(draft["id"])["status"], "candidate")
        self.s.save_source_lines(draft["id"], [new])

        def remove_line(texts: list[str]) -> None:
            (self.root / "rules.md").write_text("Another policy.\n")
            subprocess.run(["git", "-C", str(self.root), "add", "rules.md"], check=True)
            commit(self.root)

        with patch("mem_construct.memory.application.store_records.embed", remove_line):
            self.assertEqual(self.api("POST", path, body).status, 400)
        self.assertEqual(self.s.inspect(draft["id"])["status"], "candidate")
        self.s.save_source_lines(draft["id"], [{**new, "line": "Another policy."}])
        self.assertEqual(self.api("POST", path, body).status, 200)

    def test_saved_proposal_reuses_the_review_and_requires_approval(self) -> None:
        drafts = []
        ids, request, new = self.changed_group(2, drafts)
        first, second = ids
        attention = self.api("GET", "attention").json()
        self.assertEqual(len(attention["records"]), 2)
        self.assertTrue(all("text" not in row for row in attention["records"]))
        self.assertNotIn(
            "records",
            self.api("GET", "attention?version=" + attention["version"]).json(),
        )
        original = self.s.inspect_details(first)
        self.assertEqual(original["source_review"]["drafts"][0]["id"], drafts[0])
        snapshot = self.s.source_snapshot(first)
        decision = dict(
            memory=first,
            action="keep",
            reason="The policy still applies.",
            verification="Check rounding.",
            lines=[new],
            revision=None,
        )
        self.assertTrue(self.s.propose_sources(self.s.head(), snapshot, decision))
        self.assertFalse(self.s.propose_sources(self.s.head(), snapshot, decision))
        self.assertTrue(self.s.inspect_details(first)["source_removed"])
        route = "source-reviews/"
        mixed = self.api("POST", route + "preview", request).json()
        self.assertEqual(mixed["saved"], [first])
        self.assertNotIn(original["text"], mixed["prompt"])
        single = {**request, "memories": [first]}
        preview = self.api("POST", route + "preview", single).json()
        self.assertEqual(preview["prompt"], "")
        fresh = self.api("POST", route + "preview", {**single, "fresh": True}).json()
        self.assertEqual(fresh["saved"], [])
        token = {"token": preview["token"]}
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps(
                {"decisions": [self.decision(second, "keep", lines=[new])]}
            ),
        ) as judge:
            result = self.api("POST", route + "assess", token).json()
            self.assertEqual(result["decisions"], [decision])
            judge.assert_not_called()
            combined = self.api(
                "POST", route + "assess", {"token": mixed["token"]}
            ).json()
            self.assertEqual([item["memory"] for item in combined["decisions"]], ids)
            judge.assert_called_once()
        body = {**token, "memories": [first], "confirm_resolution": True}
        self.assertEqual(self.api("POST", route + "apply", body).status, 200)
        self.assertFalse(self.s.inspect_details(first)["source_removed"])
        self.assertEqual(self.s.inspect(first)["proof"], original["proof"])
        self.assertEqual(self.s.inspect(drafts[0])["status"], "forgotten")
        self.assertEqual(self.s.inspect(drafts[1])["status"], "candidate")

    def test_saved_proposal_expires_when_check_changes(self) -> None:
        ids, request, new = self.changed_group(1)
        memory = ids[0]
        self.s.propose_sources(
            self.s.head(),
            self.s.source_snapshot(memory),
            self.decision(memory, "keep", lines=[new]),
        )
        self.s.save_check(memory, ["pytest"])
        preview = self.api("POST", "source-reviews/preview", request).json()
        self.assertEqual(preview["saved"], [])
        self.assertFalse(self.s.inspect_details(memory)["source_review"]["pending"])

    def test_linked_draft_and_original_share_one_decision(self) -> None:
        candidates = []
        ids, request, new = self.changed_group(2, candidates)
        original, revised = ids
        draft = dict(
            text="Round down refunds.",
            evidence="See rules.md.",
            example=None,
            check=None,
        )
        route = "source-reviews/"
        preview = self.api("POST", route + "preview", request).json()
        self.assertEqual(
            [[d["id"] for d in r["drafts"]] for r in preview["records"]],
            [[c] for c in candidates],
        )
        self.assertIn(draft["text"], preview["prompt"])
        token = {"token": preview["token"]}
        decisions = [
            self.decision(
                original, "revise", meaning_change="", lines=[new], revision=draft
            ),
            self.decision(
                revised,
                "revise",
                lines=[new],
                revision={**draft, "text": "Round all refunds down."},
            ),
        ]
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": decisions}),
        ) as judge:
            assessed = self.api("POST", route + "assess", token).json()["decisions"]
            self.assertEqual([d["action"] for d in assessed], ["keep", "revise"])
            judge.assert_called_once()
        body = {**token, "memories": ids}
        self.assertEqual(self.api("POST", route + "apply", body).status, 400)
        self.assertEqual(self.s.candidate_count(), 2)
        body["confirm_resolution"] = True
        result = self.api("POST", route + "apply", body).json()
        self.assertEqual(self.api("POST", route + "apply", body).json(), result)
        self.assertEqual(result[str(original)], original)
        self.assertEqual(self.s.inspect(original)["proof"], "Confirmed by maintainer.")
        self.assertEqual(self.s.inspect(revised)["status"], "superseded")
        self.assertEqual(self.s.inspect(result[str(revised)])["status"], "active")
        self.assertEqual(
            self.s.record_review_history(revised)[-1]["event"], "revision_approved"
        )
        self.assertEqual(self.s.candidate_count(), 0)
        for candidate in candidates:
            self.assertEqual(self.s.inspect(candidate)["status"], "forgotten")
            self.assertEqual(
                self.s.record_review_history(candidate)[-1]["event"], "rejected"
            )

    def test_a_proof_alone_keeps_the_claim_example_and_warning(self) -> None:
        memory = self.changed_group(1)[0][0]
        path = f"records/{memory}/verify"
        body = {"proof": "Confirmed.", "example": "1.5 gives 1.", "expect": "active"}
        self.assertEqual(self.api("POST", path, body).status, 200)
        before = self.s.inspect_details(memory)
        body = {"proof": "I read the code.", "example": None, "expect": "active"}
        self.assertEqual(self.api("POST", path, body).status, 200)
        after = self.s.inspect_details(memory)
        self.assertEqual(after["proof"], "I read the code.")
        for key in ("text", "example", "source_removed", "source_lines"):
            self.assertEqual(after[key], before[key])
        self.assertTrue(after["source_removed"])

    def test_a_changed_source_reaches_the_user_only_with_a_decision(self) -> None:
        ids, _, new = self.changed_group(2)
        memory, quiet = ids

        def queued() -> list[int]:
            with closing(Store(self.root, vectors=False)) as store:
                return [row["id"] for row in store.overview_reviews()]

        # The warning reaches agents, and the user sees no new work.
        self.assertTrue(self.s.inspect_details(memory)["source_removed"])
        self.assertEqual(queued(), [])
        self.assertNotIn("source reviews", reminder(self.s))
        rows = self.api("GET", "attention").json()["records"]
        self.assertFalse(
            any(row["proposal_ready"] or row["investigation_open"] for row in rows)
        )

        # An agent meets the warning and suggests a fix.
        fingerprint = self.s.inspect_details(memory)["source_review"]["fingerprint"]
        fields = self.decision(memory, "keep", lines=[new])
        propose_source_review(self.s, memory, fingerprint, fields)
        self.assertEqual(queued(), [memory])
        self.assertIn("1 source reviews wait for a decision", reminder(self.s))
        rows = self.api("GET", "attention").json()["records"]
        self.assertEqual(sum(row["proposal_ready"] for row in rows), 1)

        # A saved investigation also waits for the user.
        investigation = self.decision(quiet, "investigate")
        self.s.save_investigations(
            self.s.head(),
            [self.s.source_snapshot(quiet)],
            {},
            {quiet: investigation},
        )
        self.assertEqual(queued(), ids)

        # A commit makes both outdated. Only the unfinished investigation still waits.
        (self.root / "other.md").write_text("Other.\n")
        subprocess.run(["git", "-C", str(self.root), "add", "other.md"], check=True)
        commit(self.root)
        self.assertEqual(queued(), [quiet])
        record = self.stored_record(quiet)
        self.assertFalse(record["investigation_open"])
        self.assertEqual(
            record["earlier_investigation"]["reason"], investigation["reason"]
        )
        self.assertNotIn("last_check", record)

        # A new proof finishes both reviews, and the warning stays.
        for reviewed in ids:
            body = {"proof": "I read the code.", "example": None, "expect": "active"}
            path = f"records/{reviewed}/verify"
            self.assertEqual(self.api("POST", path, body).status, 200)
            self.assertTrue(self.s.inspect_details(reviewed)["source_removed"])
        self.assertEqual(queued(), [])

    def test_an_outdated_investigation_continues_after_a_commit(self) -> None:
        ids, request, new = self.changed_group(1)
        memory = ids[0]
        route = "source-reviews/"
        finding = self.decision(
            memory, "investigate", reason="Rounding is unclear.", clarification="Down."
        )
        self.s.save_investigations(
            self.s.head(), [self.s.source_snapshot(memory)], {}, {memory: finding}
        )

        def commit_other(name: str) -> None:
            (self.root / name).write_text("Other.\n")
            subprocess.run(["git", "-C", str(self.root), "add", name], check=True)
            commit(self.root)

        def review(answer: dict) -> tuple[str, dict]:
            with patch(
                "mem_construct.agents.infrastructure.source_assessment.run_agent",
                return_value=json.dumps({"decisions": [answer]}),
            ):
                preview = self.api("POST", route + "preview", request).json()
                reply = self.api("POST", route + "assess", {"token": preview["token"]})
            return preview["prompt"], reply.json()["decisions"][0]

        # The judge continues with the findings, and a tool failure does not replace them.
        commit_other("one.md")
        prompt, result = review(
            self.decision(
                memory,
                "investigate",
                reason="The tools failed.",
                verification="Try again.",
            )
        )
        self.assertIn(finding["verification"], result["reason"])
        self.assertIn("Rounding is unclear.", prompt)
        self.assertIn("Down.", prompt)
        self.assertIn("The tools failed.", result["reason"])
        self.assertIn("Rounding is unclear.", result["reason"])
        self.assertEqual(result["clarification"], "Down.")

        # An agent continues an outdated investigation. The user still decides.
        commit_other("two.md")
        details = self.s.inspect_details(memory)["source_review"]
        self.assertFalse(details["pending"])
        self.assertIn("Rounding is unclear.", details["investigation"]["reason"])
        fields = self.decision(memory, "keep", lines=[new], reason="The rule moved.")
        self.assertEqual(
            propose_source_review(self.s, memory, details["fingerprint"], fields),
            "proposed",
        )
        self.assertTrue(self.stored_record(memory)["proposal_ready"])
        commit_other("three.md")
        record = self.stored_record(memory)
        self.assertFalse(record["proposal_ready"])
        earlier = record["earlier_investigation"]
        self.assertIn("The rule moved.", earlier["reason"])
        self.assertEqual(earlier["clarification"], "Down.")
        self.assertEqual(self.s.open_source_reviews(), [memory])

    def test_replaced_source_lines_finish_a_saved_investigation(self) -> None:
        ids, _, new = self.changed_group(1)
        memory = ids[0]
        finding = self.decision(memory, "investigate")
        self.s.save_investigations(
            self.s.head(), [self.s.source_snapshot(memory)], {}, {memory: finding}
        )
        self.assertEqual(self.s.open_source_reviews(), [memory])
        self.s.save_source_lines(memory, [new])
        self.assertEqual(self.s.open_source_reviews(), [])
        # A later removal only warns agents.
        (self.root / "rules.md").write_text("Another rule.\n")
        commit_all = ["git", "-C", str(self.root), "commit", "-qam", "Change a rule."]
        subprocess.run(commit_all, check=True)
        self.assertTrue(self.stored_record(memory)["source_removed"])
        self.assertEqual(self.s.open_source_reviews(), [])

    def test_the_latest_save_wins_and_an_old_review_cannot_replace_it(self) -> None:
        ids, _, new = self.changed_group(1)
        memory = ids[0]

        def save(text: str, *, started: dict | None = None) -> dict:
            latest = started or self.s.latest_source_decision(memory)
            decision = self.decision(memory, "investigate", clarification=text)
            self.s.save_investigations(
                self.s.head(),
                [self.s.source_snapshot(memory)],
                {memory: latest} if latest else {},
                {memory: decision},
            )
            return decision

        def checkout(*args: str) -> None:
            git = ["git", "-C", str(self.root), "checkout", "-q", *args]
            subprocess.run(git, check=True)

        # The user returns to the first commit and clarifies there last.
        first = save("First.")
        checkout("-b", "later")
        (self.root / "other.md").write_text("Other.\n")
        subprocess.run(["git", "-C", str(self.root), "add", "other.md"], check=True)
        commit(self.root)
        save("Second.")
        checkout("-")
        latest = save("Latest.")
        self.assertEqual(self.s.earlier_investigation(memory), latest)

        # A review that started from the first answer cannot replace the latest one.
        (self.root / "more.md").write_text("More.\n")
        subprocess.run(["git", "-C", str(self.root), "add", "more.md"], check=True)
        commit(self.root)
        with self.assertRaises(RecordChangedError):
            save("Outdated.", started=first)
        # The same applies to an approval and to a recommendation without the investigation.
        snapshot = self.s.source_snapshot(memory)
        keep = self.decision(memory, "keep", lines=[new])
        with self.assertRaises(RecordChangedError):
            self.s.apply_source_decisions(
                self.s.head(), [snapshot], [keep], {memory: first}
            )
        with self.assertRaises(RecordChangedError):
            self.s.propose_sources(self.s.head(), snapshot, keep)
        self.assertEqual(self.s.earlier_investigation(memory), latest)

    def test_a_failed_fresh_review_keeps_the_saved_findings(self) -> None:
        ids, request, _ = self.changed_group(1)
        memory = ids[0]
        finding = self.decision(
            memory, "investigate", reason="Rounding is unclear.", clarification="Down."
        )
        self.s.save_investigations(
            self.s.head(), [self.s.source_snapshot(memory)], {}, {memory: finding}
        )
        failed = self.decision(memory, "investigate", reason="The tools failed.")
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": [failed]}),
        ):
            route = "source-reviews/"
            body = {**request, "fresh": True}
            token = self.api("POST", route + "preview", body).json()["token"]
            reply = self.api("POST", route + "assess", {"token": token}).json()
        result = reply["decisions"][0]
        self.assertIn("The tools failed.", result["reason"])
        self.assertIn("Rounding is unclear.", result["reason"])
        self.assertEqual(result["clarification"], "Down.")

    def test_a_busy_store_does_not_lose_the_findings_of_the_judge(self) -> None:
        memory = self.changed_group(1)[0][0]
        snapshot = self.s.source_snapshot(memory)
        finding = self.decision(memory, "investigate")
        locked = threading.Event()

        def hold() -> None:
            with closing(Store(self.root, vectors=False)) as other, other.db:
                other.db.execute("BEGIN IMMEDIATE")
                locked.set()
                time.sleep(0.5)

        writer = threading.Thread(target=hold)
        writer.start()
        locked.wait(5)
        self.s.save_investigations(self.s.head(), [snapshot], {}, {memory: finding})
        writer.join()
        self.assertEqual(self.s.source_proposal(self.s.head(), snapshot), finding)

    def test_an_unclear_review_keeps_the_reason_of_a_recommendation(self) -> None:
        ids, request, new = self.changed_group(1)
        route = "source-reviews/"
        answers = [
            self.decision(ids[0], "keep", lines=[new], reason="The rule moved."),
            self.decision(ids[0], "investigate", reason="The tools failed."),
        ]
        fingerprint = self.s.inspect_details(ids[0])["source_review"]["fingerprint"]
        propose_source_review(self.s, ids[0], fingerprint, answers[0])
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": [answers[1]]}),
        ):
            token = self.api(
                "POST", route + "preview", {**request, "fresh": True}
            ).json()["token"]
            reply = self.api("POST", route + "assess", {"token": token}).json()
        reason = reply["decisions"][0]["reason"]
        self.assertIn("The tools failed.", reason)
        self.assertIn("Earlier review (keep): The rule moved.", reason)

    def test_a_proof_after_a_failed_check_closes_that_failure(self) -> None:
        memory = self.record("Refunds round down.", "r")

        def state() -> tuple[bool, bool]:
            record = self.stored_record(memory)
            return bool(record["check_failed"]), record["check_reviewed"]

        with self.s.db:
            self.s.db.execute(
                "INSERT INTO memory_activity(memory,action) VALUES(?,'check failed')",
                (memory,),
            )
        self.assertEqual(state(), (True, False))
        body = {"proof": "The test was wrong.", "expect": "active"}
        body["example"] = "1.5 gives 1."
        self.assertEqual(self.api("POST", f"records/{memory}/verify", body).status, 200)
        self.assertEqual(state(), (True, True))
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO memory_activity(memory,action) VALUES(?,'check failed')",
                (memory,),
            )
        self.assertEqual(state(), (True, False))

    def test_a_review_corrects_a_wrong_example_of_an_unchanged_claim(self) -> None:
        ids, request, new = self.changed_group(1)
        memory = ids[0]
        self.api(
            "POST",
            f"records/{memory}/verify",
            {
                "proof": "Confirmed by maintainer.",
                "example": "10.01 becomes 10.01.",
                "expect": "active",
            },
        )
        self.assertEqual(self.s.inspect(memory)["example"], "10.01 becomes 10.01.")
        claim = self.s.inspect(memory)["text"]
        revision = dict(
            text=claim,
            evidence="See rules.md.",
            example="10.01 becomes 10.01",
            check=None,
        )
        route = "source-reviews/"
        token = {"token": self.api("POST", route + "preview", request).json()["token"]}
        answer = {
            "decisions": [
                self.decision(memory, "revise", lines=[new], revision=revision)
            ]
        }
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps(answer),
        ):
            assessed = self.api("POST", route + "assess", token).json()["decisions"]
        self.assertEqual(assessed[0]["action"], "revise")
        body = {**token, "memories": ids, "confirm_resolution": True}
        target = self.api("POST", route + "apply", body).json()[str(memory)]
        corrected = self.s.inspect(target)
        self.assertEqual(
            (corrected["status"], corrected["text"], corrected["example"]),
            ("active", claim, "10.01 becomes 10.01"),
        )
        self.assertEqual(self.s.inspect(memory)["status"], "superseded")

    def test_source_revision_preserves_a_disputed_draft(self) -> None:
        candidates = []
        ids, request, new = self.changed_group(1, candidates)
        draft = self.s.inspect(candidates[0])
        self.s.propose_review(
            draft["id"], False, "Missing independent proof.", review_head="a" * 40
        )
        route = "source-reviews/"
        preview = self.api("POST", route + "preview", request).json()
        proposal = self.decision(
            ids[0],
            "revise",
            lines=[new],
            revision=dict(
                text=draft["text"], evidence=draft["evidence"], example=None, check=None
            ),
        )
        token = {"token": preview["token"]}
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": [proposal]}),
        ):
            decision = self.api("POST", route + "assess", token).json()["decisions"][0]
        self.assertEqual(decision["action"], "investigate")
        self.assertIn("proof", decision["reason"])
        self.assertTrue(preview["records"][0]["drafts"][0]["disputed"])
        for variant in (draft["text"].rstrip("."), "Round the refund amount down."):
            self.assertIn("proof", self.s.revision_conflict(ids[0], variant) or "")
        self.assertEqual(
            self.api(
                "POST",
                route + "apply",
                {**token, "memories": ids, "confirm_resolution": True},
            ).status,
            400,
        )
        self.assertEqual(self.s.inspect(draft["id"])["status"], "candidate")

    def test_source_revision_conflicts_require_investigation(self) -> None:
        ids, request, new = self.changed_group(1)
        original = ids[0]
        draft = dict(
            text="Round cash refunds up.",
            evidence="See rules.md.",
            example=None,
            check=None,
        )
        proposal = self.decision(original, "revise", lines=[new], revision=draft)
        route = "source-reviews/"
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": [proposal]}),
        ):

            def assess() -> tuple[dict, dict]:
                token = {
                    "token": self.api("POST", route + "preview", request).json()[
                        "token"
                    ]
                }
                result = self.api("POST", route + "assess", token).json()["decisions"][
                    0
                ]
                return token, result

            token, first = assess()
            self.assertEqual(first["action"], "revise")
            other = self.record("Round cash refunds down.", "r")
            _, second = assess()
            self.assertEqual(second["action"], "investigate")
            self.assertIn(f"#{other}", second["reason"])
            approved = self.api(
                "POST",
                route + "apply",
                {**token, "memories": ids, "confirm_resolution": True},
            )
            self.assertEqual(approved.status, 400)
            self.assertEqual(self.s.inspect(original)["status"], "active")

    def test_linked_draft_change_invalidates_approval(self) -> None:
        candidates = []
        ids, request, new = self.changed_group(1, candidates)
        original = ids[0]
        draft = self.s.inspect(candidates[0])
        route = "source-reviews/"
        token = {"token": self.api("POST", route + "preview", request).json()["token"]}
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps(
                {"decisions": [self.decision(original, "keep", lines=[new])]}
            ),
        ):
            self.assertEqual(self.api("POST", route + "assess", token).status, 200)
        self.s.save_source_lines(draft["id"], [new])
        response = self.api(
            "POST",
            route + "apply",
            {**token, "memories": ids, "confirm_resolution": True},
        )
        self.assertEqual(response.status, 400)
        self.assertTrue(self.s.inspect_details(original)["source_removed"])
        self.assertEqual(self.s.inspect(draft["id"])["status"], "candidate")

    def test_agent_can_supply_evidence_after_an_investigation(self) -> None:
        ids, request, new = self.changed_group(1)
        memory = ids[0]
        before = self.s.inspect_details(memory)["source_review"]["fingerprint"]
        snapshot = self.s.source_snapshot(memory)
        investigation = self.decision(
            memory, "investigate", clarification="Round down."
        )
        self.s.save_investigations(
            self.s.head(), [snapshot], {}, {memory: investigation}
        )
        review = self.s.inspect_details(memory)["source_review"]
        self.assertFalse(review["pending"])
        self.assertEqual(review["investigation"], investigation)
        fields = self.decision(memory, "keep", lines=[new])
        with self.assertRaises(ValueError):
            propose_source_review(self.s, memory, before, fields)
        self.assertEqual(
            propose_source_review(self.s, memory, review["fingerprint"], fields),
            "proposed",
        )
        self.assertEqual(
            propose_source_review(self.s, memory, review["fingerprint"], fields),
            "pending",
        )
        self.assertEqual(
            self.s.source_proposal(self.s.head(), snapshot)["clarification"],
            "Round down.",
        )
        self.assertTrue(self.s.inspect_details(memory)["source_review"]["pending"])

    def test_resume_saved_investigation_after_restart_and_confirm_once(self) -> None:
        drafts = []
        ids, request, new = self.changed_group(1, drafts)
        memory = ids[0]
        route = "source-reviews/"

        def preview(**extra: object) -> dict:
            response = self.api("POST", route + "preview", {**request, **extra})
            self.assertEqual(response.status, 200, response.body)
            return response.json()

        def assess(review: dict) -> dict:
            response = self.api("POST", route + "assess", {"token": review["token"]})
            self.assertEqual(response.status, 200, response.body)
            return response.json()["decisions"][0]

        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent"
        ) as judge:
            judge.return_value = json.dumps(
                {
                    "decisions": [
                        self.decision(
                            memory, "investigate", reason="Rounding is unclear."
                        )
                    ]
                }
            )
            initial = preview()
            first = assess(initial)
            immediate = preview(resume=initial["token"])
            self.assertIn(first["reason"], immediate["prompt"])
            self.server.pending_sources.clear()
            with closing(Store(self.root)) as reopened:
                self.assertTrue(reopened.records()[0]["investigation_open"])
            saved = preview()
            self.assertEqual(saved["prompt"], "")
            self.assertEqual(assess(saved), first)
            judge.assert_called_once()
            resume = saved["token"]
            for invalid in (" ", 3, "a" * 2001):
                self.assertEqual(
                    self.api(
                        "POST",
                        route + "preview",
                        {**request, "resume": resume, "clarification": invalid},
                    ).status,
                    400,
                )
            clarification = "Round down all refunds."
            follow = preview(resume=resume, clarification=clarification)
            self.assertIn(first["reason"], follow["prompt"])
            self.assertIn(first["verification"], follow["prompt"])
            self.assertIn(clarification, follow["prompt"])
            self.assertEqual(assess(preview()), first)
            stale = preview(resume=resume)
            updated = assess(follow)
            self.assertEqual(updated["clarification"], clarification)
            self.assertEqual(
                self.api("POST", route + "assess", {"token": stale["token"]}).status,
                400,
            )
            self.assertEqual(judge.call_count, 2)
            again = preview()
            self.assertEqual(assess(again), updated)
            continued = preview(resume=again["token"])
            self.assertIn(clarification, continued["prompt"])
            judge.return_value = json.dumps(
                {"decisions": [self.decision(memory, "keep", lines=[new])]}
            )
            result = assess(continued)
            self.assertEqual(result["action"], "keep")
            ready = preview()
            self.assertEqual(assess(ready), result)
            fresh = preview(fresh=True)
            self.assertEqual(fresh["replaces"], ids)
            self.assertEqual(assess(preview()), result)
            judge.return_value = json.dumps(
                {
                    "decisions": [
                        self.decision(
                            memory, "keep", lines=[new], reason="New evidence."
                        )
                    ]
                }
            )
            replacement = assess(fresh)
            self.assertEqual(replacement["reason"], "New evidence.")
            ready = preview()
            self.assertEqual(assess(ready), replacement)
            self.assertTrue(self.s.inspect_details(memory)["source_removed"])
            self.assertEqual(self.s.candidate_count(), 1)
            body = {
                "token": fresh["token"],
                "memories": ids,
                "confirm_resolution": True,
            }
            self.assertEqual(self.api("POST", route + "apply", body).status, 200)
            self.assertFalse(self.s.inspect_details(memory)["source_removed"])
            self.assertEqual(self.s.candidate_count(), 0)

    def test_source_investigation_keeps_questions_out_of_memory(self) -> None:
        ids, request, new = self.changed_group(6)
        draft = dict(
            text="Round refunds up.", evidence="See rules.md.", example=None, check=None
        )
        decisions = [
            self.decision(ids[0], "regression"),
            self.decision(ids[1], "revise", revision=draft),
            self.decision(
                ids[2],
                "revise",
                revision={
                    **draft,
                    "questions": "Verify separately whether retries apply.",
                    "missing_evidence": "",
                },
                lines=[new],
            ),
            self.decision(
                ids[3],
                "revise",
                revision={**draft, "text": self.s.inspect(ids[3])["text"]},
                lines=[new],
            ),
            self.decision(
                ids[4], "keep", lines=[{**new, "line": "Refunds round down."}]
            ),
            self.decision(
                ids[5],
                "revise",
                revision={
                    **draft,
                    "text": "Round refunds up. Verify separately whether retries apply.",
                },
                lines=[new],
            ),
        ]
        route = "source-reviews/"
        token = {"token": self.api("POST", route + "preview", request).json()["token"]}
        locked = []

        def judge(*args: object) -> str:
            locked.append(self.server.store_lock.locked())
            return json.dumps({"decisions": decisions})

        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent", judge
        ):
            result = self.api("POST", route + "assess", token).json()["decisions"]
        self.assertEqual(locked, [False])
        self.assertEqual(
            [d["action"] for d in result],
            ["investigate"] * 3 + ["keep", "investigate", "investigate"],
        )
        self.assertIn("Possible regression", result[0]["reason"])
        self.assertIn("No current replacement", result[1]["reason"])
        self.assertIn("Verify separately", result[2]["reason"])
        self.assertTrue(all(d["revision"] is None for d in result))
        self.assertEqual(
            self.api(
                "POST",
                route + "apply",
                {**token, "memories": ids, "confirm_resolution": True},
            ).status,
            400,
        )
        self.assertTrue(all(self.s.inspect(i)["status"] == "active" for i in ids))
        self.assertEqual(self.s.candidate_count(), 0)

    def test_group_replacements_preserve_current_excluded_lines_locally(self) -> None:
        local = {"path": ".local.md", "line": "Use whole cents."}
        (self.root / local["path"]).write_text(local["line"] + "\n")
        subprocess.run(["git", "-C", str(self.root), "add", local["path"]], check=True)
        commit(self.root)
        ids, request, new = self.changed_group(3)
        keep, revise, overflow = ids
        for memory in ids:
            self.s.save_source_lines(
                memory, [{"path": "rules.md", "line": "Refunds round down."}, local]
            )
        decisions = [
            self.decision(
                revise,
                "revise",
                lines=[new],
                revision={
                    "text": "Refunds always round down.",
                    "evidence": "See rules.md.",
                    "example": None,
                    "check": None,
                },
            ),
            self.decision(keep, "keep", lines=[new]),
            self.decision(
                overflow,
                "keep",
                lines=[
                    {"path": "rules.md", "line": f"Refund rule {i}."} for i in range(5)
                ],
            ),
        ]
        route = "source-reviews/"
        preview = self.api("POST", route + "preview", request).json()
        token = {"token": preview["token"]}
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": decisions}),
        ) as judge:
            response = self.api("POST", route + "assess", token)
            for value in local.values():
                self.assertNotIn(value, judge.call_args.args[1])
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(
                self.api("POST", route + "assess", token).json(), response.json()
            )
            judge.assert_called_once()
        *proposals, blocked = response.json()["decisions"]
        self.assertEqual(blocked["action"], "investigate")
        self.assertEqual(blocked["lines"], [])
        self.assertIn("limit", blocked["reason"])
        for item in proposals:
            self.assertEqual(item["lines"], [new, local])
        selected = {**token, "memories": [keep, revise], "confirm_resolution": True}
        result = self.api("POST", route + "apply", selected).json()
        self.assertTrue(self.s.inspect_details(overflow)["source_removed"])
        for target in (keep, result[str(revise)]):
            self.assertEqual(
                [item["path"] for item in self.s.source_lines(target)],
                ["rules.md", local["path"]],
            )

    def test_one_judge_request_and_explicit_atomic_source_decisions(self) -> None:
        ids, request, new = self.changed_group(5)
        suspend, keep, revise, archive, investigate = ids
        original = self.s.inspect(keep)
        self.s.save_recall_note(
            keep, "Never send this note.", "", original["record_version"]
        )
        self.s.save_check(keep, self.marking())
        decisions = [
            self.decision(keep, "keep", lines=[new]),
            self.decision(
                revise,
                "revise",
                lines=[new],
                revision={
                    "text": "Refunds always round down.",
                    "evidence": "See rules.md.",
                    "example": None,
                    "check": ["pytest"],
                },
            ),
            self.decision(archive, "archive"),
            self.decision(suspend, "contradict"),
            self.decision(investigate, "investigate"),
        ]
        route = "source-reviews/"
        history = self.s.record_review_history(keep)
        before = self.s.recall("new", "Refunds round down for item 0", "retry")
        self.assertIn(suspend, [r["id"] for r in before["records"]])
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent",
            return_value=json.dumps({"decisions": decisions}),
        ) as judge:
            preview = self.api("POST", route + "preview", request).json()
            self.assertNotIn("Never send this note.", preview["prompt"])
            self.assertEqual(preview["prompt"].count('"-Refunds round down."'), 1)
            judge.assert_not_called()
            token = {"token": preview["token"]}
            self.assertEqual(
                self.api("POST", route + "apply", {**token, "memories": ids}).status,
                400,
            )
            for _ in range(2):
                response = self.api("POST", route + "assess", token)
                expected = [
                    {k: v for k, v in d.items() if k != "meaning_change"}
                    for d in decisions
                ]
                expected[1]["reason"] = "New requirement.\nSee rules.md."
                self.assertEqual(response.json(), {"decisions": expected})
            judge.assert_called_once()
            self.assertEqual(judge.call_args.args[1], preview["prompt"])
        self.assertFalse(self.marker.exists())
        self.assertTrue(
            all(
                r["validity"] == "verified" and r["source_freshness"] == "changed"
                for r in self.s.records()
            )
        )
        self.assertEqual(
            self.api("POST", route + "apply", {**token, "memories": ids}).status, 400
        )
        self.assertEqual(
            self.s.record_review_history(keep),
            history,
        )
        selected = {**token, "memories": ids[:-1], "confirm_resolution": True}
        result = self.api("POST", route + "apply", selected).json()
        self.assertEqual(self.api("POST", route + "apply", selected).json(), result)
        self.assertEqual(
            self.api("POST", route + "apply", {**token, "memories": [keep]}).status, 400
        )
        self.assertEqual(self.s.inspect(keep)["proof"], original["proof"])
        self.assertEqual(self.s.inspect_details(keep)["source_freshness"], "current")
        with closing(Store(self.root)) as reopened:
            entry = reopened.record_review_history(keep)[-1]
            self.assertIn("Refunds round down.", entry["evidence"])
            self.assertIn(new["line"], entry["evidence"])
            self.assertIn("Test a fractional refund.", entry["evidence"])
        self.assertEqual(self.s.inspect(archive)["status"], "forgotten")
        self.assertEqual(self.s.inspect(investigate)["status"], "active")
        self.assertEqual(self.s.inspect(suspend)["status"], "contradicted")
        self.assertEqual(self.s.inspect(revise)["status"], "superseded")
        draft = result[str(revise)]
        self.assertEqual(self.s.inspect(draft)["revision_of"], revise)
        self.assertEqual(self.s.inspect_details(draft)["source_freshness"], "current")
        self.assertEqual(self.s.candidate_count(), 0)
        self.assertEqual(self.s.inspect(draft)["status"], "active")
        self.assertNotIn(
            suspend,
            [r["id"] for r in self.s.recall("new", "refunds", "retry")["records"]],
        )
        self.assertNotIn(
            suspend,
            [r["id"] for r in self.s.recall("new", "refunds", "fresh")["records"]],
        )
        self.s.save_source_lines(suspend, [new])
        self.s.edit(suspend, "forget")
        self.assertEqual(self.s.edit(suspend, "restore")["status"], "contradicted")
        self.assertEqual(
            self.s.one(
                "SELECT action FROM memory_activity WHERE memory=? ORDER BY seq DESC LIMIT 1",
                (suspend,),
            )["action"],
            "restored",
        )
        verified = self.api(
            "POST",
            f"records/{suspend}/verify",
            {"expect": "contradicted", "proof": "Verified against the updated rule."},
        )
        self.assertEqual(verified.json()["status"], "active")
        self.assertIn(
            suspend,
            [r["id"] for r in self.s.recall("new", "refunds", "retry")["records"]],
        )
        self.assertFalse(self.marker.exists())

    def test_source_batch_rejects_stale_reviews_and_untrusted_decisions(self) -> None:
        ids, request, new = self.changed_group(2)
        first, second = ids
        route = "source-reviews/"
        for body in (
            {"memories": [True]},
            {"memories": [first, first]},
            {"commit": "old"},
        ):
            self.assertEqual(
                self.api("POST", route + "preview", {**request, **body}).status, 400
            )
        other = Store(self.repo("other"))
        self.addCleanup(other.close)
        other.start("old", "refund")
        token = {"token": self.api("POST", route + "preview", request).json()["token"]}
        denied = self.request(
            "POST", f"api/projects/{other.folder.name}/{route}assess", token
        )
        self.assertEqual(denied.status, 403)
        items = [
            self.decision(first, "archive"),
            self.decision(second, "keep", lines=[new]),
        ]
        with patch(
            "mem_construct.agents.infrastructure.source_assessment.run_agent"
        ) as judge:
            for invalid in (
                [items[0]] * 2,
                [items[0]],
                [items[0], {**items[1], "lines": [{**new, "path": ".env"}]}],
            ):
                judge.return_value = json.dumps({"decisions": invalid})
                self.assertEqual(self.api("POST", route + "assess", token).status, 500)
            judge.return_value = json.dumps({"decisions": items})
            self.assertEqual(self.api("POST", route + "assess", token).status, 200)
            self.s.save_source_lines(second, [new])
            self.assertEqual(
                self.api("POST", route + "apply", {**token, "memories": ids}).status,
                400,
            )
            self.assertEqual(self.s.inspect(first)["status"], "active")
            self.s.edit(first, "verify", "A later proof.")
            self.assertEqual(
                self.api(
                    "POST", route + "apply", {**token, "memories": [first]}
                ).status,
                400,
            )
            preview = self.api(
                "POST", route + "preview", {**request, "memories": [first]}
            ).json()
            (self.root / "rules.md").write_text("New rule.\n")
            subprocess.run(["git", "-C", str(self.root), "add", "rules.md"], check=True)
            commit(self.root)
            judge.reset_mock()
            self.assertEqual(
                self.api("POST", route + "assess", {"token": preview["token"]}).status,
                400,
            )
            judge.assert_not_called()

    def test_source_review_binds_the_diff_and_replacement_to_the_preview(self) -> None:
        original = {"path": "rules.md", "line": "Use PageSpinner on Home."}
        replacement = {"path": "rules.md", "line": "Use PageSpinner on empty pages."}
        file = self.root / "rules.md"
        git = ["git", "-C", str(self.root)]
        for line in (original, replacement):
            file.write_text(line["line"] + "\n")
            subprocess.run([*git, "add", "rules.md"], check=True)
            commit(self.root)
            if line == original:
                memory = self.record("Home uses PageSpinner.", "r")
                self.s.save_source_lines(memory, [original])

        base = f"records/{memory}/"
        before = self.s.inspect(memory)
        sources = self.api("GET", base + "source-changes").json()
        self.assertEqual(sources["changes"][0]["suggestions"], [replacement])
        body = {
            "mode": "assess",
            "include_repository": True,
            "source_head": sources["head"],
            "source_lines": sources["lines"],
        }
        preview = base + "assistance/preview"
        for invalid in (
            {"source_head": "stale"},
            {"source_lines": []},
            {"include_repository": False},
        ):
            self.assertEqual(self.api("POST", preview, {**body, **invalid}).status, 400)
        result = self.api("POST", preview, body).json()
        self.assertIn("Source changes and possible replacements", result["prompt"])
        self.assertIn("-" + original["line"], result["prompt"])
        self.assertIn("+" + replacement["line"], result["prompt"])
        self.assertNotIn(
            "Source changes and possible replacements",
            self.api("POST", preview, {"mode": "assess"}).json()["prompt"],
        )
        self.assertEqual(self.s.inspect(memory), before)
        update = {
            "previous": [original],
            "lines": [replacement],
            "record_version": before["record_version"],
        }
        save = base + "source-lines"
        self.assertEqual(
            self.api("POST", save, {**update, "source_head": "stale"}).status, 400
        )
        saved = self.api("POST", save, {**update, "source_head": sources["head"]})
        self.assertFalse(saved.json()["source_removed"])
        self.assertEqual(self.s.inspect(memory), before)
        with patch("mem_construct.ui.interface.handler.run_record_assessment") as judge:
            stale = self.api(
                "POST", base + "assistance/generate", {"token": result["token"]}
            )
        self.assertEqual(stale.json()["code"], "record_changed")
        judge.assert_not_called()

    def test_source_review_of_a_candidate_is_advisory_even_for_short_claims(
        self,
    ) -> None:
        commit(self.root)
        git = [
            "git",
            "-C",
            str(self.root),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qam",
            "Update",
        ]
        file = self.root / "README.md"
        file.write_text("TZ = UTC\n")
        subprocess.run(git, check=True)
        memory = self.candidate("Use UTC.")
        old = [{"path": "README.md", "line": "TZ = UTC"}]
        self.s.save_source_lines(memory, old)
        file.write_text("TZ = GMT\n")
        subprocess.run(git, check=True)
        base = f"records/{memory}/"
        sources = self.api("GET", base + "source-changes").json()
        body = {
            "mode": "assess",
            "include_repository": True,
            "source_head": sources["head"],
            "source_lines": sources["lines"],
        }
        preview = self.api("POST", base + "assistance/preview", body)
        self.assertEqual(preview.status, 200, preview.body)
        token = {"token": preview.json()["token"]}
        result = {
            "review": {
                "accept": True,
                "evidence": "Equivalent.",
                "reason": "Same zone.",
            },
            "proposal": self.record_improvement(),
        }
        with patch(
            "mem_construct.ui.interface.handler.run_record_assessment",
            return_value=result,
        ):
            assessment = self.api("POST", base + "assistance/generate", token)
        self.assertEqual(assessment.status, 200, assessment.body)
        self.assertIsNone(self.s.read_record_review(memory)["proposed_review"])

        validate = Store.existing_source_lines

        def change_head(store: Store, lines: object) -> list:
            checked = validate(store, lines)
            file.write_text("TZ = CET\n")
            subprocess.run(git, check=True)
            return checked

        update = {
            "source_head": sources["head"],
            "record_version": self.s.inspect(memory)["record_version"],
            "previous": old,
            "lines": [{"path": "README.md", "line": "TZ = GMT"}],
        }
        with patch.object(Store, "existing_source_lines", change_head):
            stale = self.api("POST", base + "source-lines", update)
        self.assertEqual(stale.status, 400, stale.body)
        self.assertEqual(self.s.source_lines(memory), sources["lines"])

    def test_another_window_changes_the_claim_before_the_replacement_save(self) -> None:
        commit(self.root)
        file = self.root / "DESIGN.md"
        file.write_text("Use the gallery on Home.\n")
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "add", "DESIGN.md"], check=True)
        commit(self.root)
        memory = self.candidate("Home shows the gallery.")
        previous = [{"path": "DESIGN.md", "line": "Use the gallery on Home."}]
        self.s.save_source_lines(memory, previous)
        file.write_text("Use the gallery on empty pages.\n")
        subprocess.run([*git, "add", "DESIGN.md"], check=True)
        commit(self.root)
        base = f"records/{memory}/"
        sources = self.api("GET", base + "source-changes").json()
        version = self.s.inspect(memory)["record_version"]
        update = {
            "source_head": sources["head"],
            "record_version": version,
            "previous": previous,
            "lines": sources["changes"][0]["suggestions"],
        }
        edit = {
            "record_version": version,
            "text": "Home shows a list.",
            "evidence": "New design.",
        }
        self.assertEqual(self.api("POST", base + "edit", edit).status, 200)
        stale = self.api("POST", base + "source-lines", update)
        self.assertEqual(stale.status, 400, stale.body)
        self.assertEqual(stale.json()["code"], "record_changed")
        self.assertEqual(self.s.source_lines(memory), sources["lines"])

    def test_submitted_evidence_cannot_verify_a_claim_with_a_removed_line(self) -> None:
        commit(self.root)
        memory = self.candidate()
        line = {"path": "README.md", "line": "title = Refunds"}
        git = ["git", "-C", str(self.root), "-c", "user.name=t"]
        git += ["-c", "user.email=t@example.com", "commit", "-qam", "Change"]
        (self.root / "README.md").write_text("title = Refunds\n")
        subprocess.run(git, check=True)
        body = {"lines": [line], "previous": []}
        saved = self.api("POST", f"records/{memory}/source-lines", body)
        self.assertEqual(saved.status, 200, saved.body)

        # The page loaded before this commit, so it still offers the one-step approval.
        (self.root / "README.md").write_text("title = Payments\n")
        subprocess.run(git, check=True)
        approval = {
            "submitted_evidence": True,
            "expect": "candidate",
            "record_version": self.s.inspect(memory)["record_version"],
        }
        path = f"records/{memory}/verify"
        refused = self.api("POST", path, approval)
        self.assertEqual(refused.status, 400)
        self.assertEqual(refused.json()["code"], "record_changed")
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

        checked = self.api("POST", path, {**approval, "proof": "Read README.md."})
        self.assertEqual(checked.status, 200, checked.body)
        self.assertEqual(self.s.inspect(memory)["status"], "active")

    def test_submitted_evidence_verifies_only_without_an_open_objection(self) -> None:
        def approve(memory: int) -> Response:
            record = self.s.inspect(memory)
            body = {"submitted_evidence": True, "expect": "candidate"}
            body |= {"record_version": record["record_version"], "example": "1 is 1."}
            return self.api("POST", f"records/{memory}/verify", body)

        memory = self.candidate()
        self.s.propose_review(memory, False, "No test.", review_head="a" * 40)
        (shown,) = self.api("GET", "candidates").json()
        # The repository changed after the review, and the memory did not.
        self.assertTrue(shown["proposed_review"]["stale"])
        self.assertTrue(shown["approval_needs_proof"])
        self.assertEqual(approve(memory).json()["code"], "record_changed")
        self.assertEqual(self.s.inspect(memory)["status"], "candidate")

        self.s.propose_review(memory, True, "Read refunds.py.")
        approved = approve(memory)
        self.assertEqual(approved.status, 200, approved.body)
        record = self.s.inspect(memory)
        self.assertEqual(record["status"], "active")
        self.assertEqual(
            record["proof"],
            "Approved after review of the submitted evidence: " + record["evidence"],
        )

    def test_open_chat_uses_the_chat_that_the_store_recorded(self) -> None:
        memory = self.candidate()
        path = f"records/{memory}/open-chat"
        opener = "mem_construct.ui.interface.handler.open_chat"
        with patch(opener) as opened:
            opened.return_value = {"where": "app", "command": "codex resume s-1"}
            self.assertEqual(self.api("POST", path, {}).status, 404)
            opened.assert_not_called()

            task = self.s.inspect(memory)["task"]
            self.s.record_host_turn(task, "s-1", "t-1", "/x/.codex/log", agent="codex")
            # The page cannot choose another chat.
            reply = self.api("POST", path, {"session": "s-2", "agent": "claude"})
            self.assertEqual(reply.json()["where"], "app")
            opened.assert_called_once_with("codex", "s-1", "/x/.codex/log")
            self.assertNotEqual(self.api("GET", path).status, 200)

    def test_edit_changes_a_candidate_without_verifying_it(self) -> None:
        memory = self.candidate(check=self.marking())
        path = f"records/{memory}/edit"
        before = self.s.inspect(memory)
        self.s.propose_review(memory, True, "Read refunds.py.", review_head="a" * 40)
        body = {
            "text": "Refunds round to even.",
            "evidence": "Read refunds.py.",
            "example": "10.005 settles to 10.00.",
            "check": ["make", "test"],
            "record_version": before["record_version"],
        }
        for invalid in (
            {"text": "  "},
            {"text": 1},
            {"text": "x" * 2001},
            {"evidence": None},
            {"example": "x" * 321},
            {"check": "make test"},
            {"check": ["Run the resolver test."]},
            {"record_version": None},
            {"record_version": "old"},
        ):
            with self.subTest(invalid=invalid):
                refused = self.api("POST", path, {**body, **invalid})
                self.assertEqual(refused.status, 400, refused.body)
                self.assertEqual(
                    self.s.inspect(memory)["record_version"], before["record_version"]
                )

        edited = self.api("POST", path, body)
        self.assertEqual(edited.status, 200, edited.body)
        record = edited.json()
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(record["text"], "Refunds round to even.")
        self.assertEqual(record["evidence"], "Read refunds.py.")
        self.assertEqual(record["proposed_example"], "10.005 settles to 10.00.")
        self.assertEqual(record["proposed_check"], ["make", "test"])
        self.assertTrue(record["proposed_review"]["stale"])
        self.assertFalse(self.marker.exists())

        # A retry with the old version changes nothing.
        self.assertEqual(self.api("POST", path, body).status, 400)
        # A decision in another window is also a change of the record.
        body["record_version"] = record["record_version"]
        self.s.edit(memory, "verify", "Read it.")
        decided = self.api("POST", path, body)
        self.assertEqual(decided.json()["code"], "record_changed")
        # An active memory needs a revision candidate.
        active = self.record("Ship in one box.", "s")
        version = self.s.inspect(active)["record_version"]
        refused = self.api(
            "POST", f"records/{active}/edit", {**body, "record_version": version}
        )
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(self.s.inspect(active)["text"], "Ship in one box.")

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

    def test_metrics_and_their_period(self) -> None:
        memory = self.record("Refunds round down.", "r")
        self.s.recall("new", "refund rounding")
        data = self.api("GET", "metrics").json()
        self.assertEqual(data["report"]["tasks"]["total"], 2)
        self.assertNotIn("outcomes", data["report"])
        self.assertEqual(data["report"]["reminders"], {"sent": 0, "with_submission": 0})
        self.assertIn("hook_misses", data["report"]["retrieval"])
        self.assertEqual(data["report"], self.s.report())
        self.assertEqual(data["stats"], self.s.utility())
        self.assertNotIn("pass_rate", data["stats"][0])
        self.assertTrue(data["benchmark_report"])

        # The period excludes older and undated deliveries.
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

    def test_memc_ui_with_a_lifeline_starts_without_git_and_stops_with_its_stdin(
        self,
    ) -> None:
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
        self.assertIn(b"http://127.0.0.1:", address)
        self.assertTrue(
            address.rstrip().endswith(b"#/projects") or b"#/" not in address
        )
        self.assertFalse(called.exists())
        # The menu bar app keeps this pipe open. The kernel closes it when the app exits.
        self.assertIsNone(process.poll())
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
        run = run_cli(
            "ui", "--no-browser", "--benchmark-report", str(self.base / "none.html")
        )
        self.assertEqual(run.returncode, 2)
        self.assertIn("does not exist", run.stderr)
