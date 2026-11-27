"""Serve a local web UI that manages the stores of the repositories on this machine.

The server binds to 127.0.0.1. Each session has a random token in the URL path, and
each request must carry it. The server refuses a request whose Host or Origin header
names another server. A check runs only after the user confirmed its argument list.
"""

import hmac
import json
import os
import secrets
import shlex
import sqlite3
import subprocess
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlsplit

from mem_construct.memory.application.checks import accept_check
from mem_construct.workspace.infrastructure.project import (
    PROJECT_FILE,
    STORE_DIGEST,
    STORE_FILE,
    read_project,
    store_digest,
)
from mem_construct.memory.domain.records import KINDS, STATUSES
from mem_construct.workspace.infrastructure.settings import (
    apply_settings,
    judge_codex_setting,
)
from mem_construct.agents.application.judge_verdict import (
    build_judge_prompt,
    save_judge_verdict,
)
from mem_construct.agents.application.judge_record import (
    build_record_judge_prompt,
    save_record_review,
)
from mem_construct.agents.infrastructure.judge import (
    judge_command,
    run_judge,
    run_record_judge,
)
from mem_construct.memory.application.store import (
    VERDICT_DECISIONS,
    ProposedReview,
    Store,
    TaskListItem,
)
from mem_construct.memory.infrastructure.database import store_summary

STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "ui.css": "text/css; charset=utf-8",
}
# Review sends expect, so a decision never overwrites a decision of another process.
EXPECTED_STATUSES = ("candidate", "active")
OPERATIONS = ("verify", "pin", "unpin", "scope", "forget", "restore")
CHECK_PURPOSES = ("proposed", "saved")
VERDICTS = ("pass", "fail")
BODY_MAX_BYTES = 64_000
# A larger refused body is not read, and the connection closes.
DRAIN_MAX_BYTES = 1024 * 1024
SEARCH_MAX_CHARS = 200
ALIAS_DECISIONS_MAX = 200
SCOPES_MAX = 32
# A check that runs longer than this stops, and the record stays as it was.
CHECK_TIMEOUT_SECONDS = 900
# The UI shows the end of the check output, where a test runner puts its summary.
CHECK_OUTPUT_MAX_CHARS = 20_000
# A confirmation is good for one run, within this time.
CONFIRMATION_SECONDS = 600
CONFIRMATIONS_MAX = 64
BENCHMARK_REPORT_PATH = "benchmark-report"
# The page loads its fonts from Google Fonts, like docs/article.css. Without them,
# the system fonts apply.
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# The benchmark report runs in a sandbox with an opaque origin, so it cannot call the API.
REPORT_POLICY = "sandbox allow-scripts allow-popups; frame-ancestors 'none'"


class HTTPProblem(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Project(TypedDict):
    digest: str
    name: str | None
    root: str | None
    available: bool
    problem: str | None
    records: dict[str, int]
    pending_aliases: int
    pending_verdicts: int


class PendingCheck(TypedDict):
    digest: str
    memory: int
    purpose: str
    command: list[str]
    expires: float


# A judge run has one subject: a task, or a candidate record.
class PendingJudge(TypedDict):
    digest: str
    task: str | None
    memory: int | None
    expires: float


def judge_preview(codex: str, prompt: str) -> dict[str, object]:
    """Return the Codex command of a judge run as the user sees it, and the prompt size."""
    placeholder = Path("<temporary folder>")
    command = judge_command(
        codex,
        placeholder / "work",
        placeholder / "schema.json",
        placeholder / "answer.json",
    )
    return {
        "command": command,
        "shell": shlex.join(command),
        "prompt_chars": len(prompt),
    }


def describe_project(folder: Path) -> Project:
    """Describe one store folder. A store without a project record shows its digest."""
    project = Project(
        digest=folder.name,
        name=None,
        root=None,
        available=False,
        problem=None,
        records={status: 0 for status in STATUSES},
        pending_aliases=0,
        pending_verdicts=0,
    )

    try:
        record = read_project(folder)
    except (OSError, ValueError) as exc:
        record, project["problem"] = None, str(exc)
    if record is not None:
        project["name"], project["root"] = record["name"], record["root"]
        if store_digest(Path(record["git_common_dir"])) != folder.name:
            project["problem"] = (
                "The project file names the Git folder of another store."
            )
        elif not Path(record["root"]).is_dir():
            project["problem"] = "The repository folder does not exist."
        else:
            project["available"] = True
    elif project["problem"] is None:
        project["problem"] = (
            "This store has no project record. The next task in its repository, "
            "or memc install, records it."
        )

    try:
        summary = store_summary(folder)
    except sqlite3.Error as exc:
        project["available"] = False
        project["problem"] = f"Cannot read the store: {exc}"
    else:
        project["records"] = summary["by_status"]
        project["pending_aliases"] = summary["pending_aliases"]
        project["pending_verdicts"] = summary["pending_verdicts"]
    return project


def list_projects(state: Path) -> list[Project]:
    """List each store folder that holds a store or a project record."""
    if not state.is_dir():
        return []
    projects = [
        describe_project(folder)
        for folder in state.iterdir()
        if folder.is_dir()
        and STORE_DIGEST.fullmatch(folder.name)
        and ((folder / STORE_FILE).exists() or (folder / PROJECT_FILE).exists())
    ]
    return sorted(
        projects,
        key=lambda p: (p["name"] is None, (p["name"] or "").casefold(), p["digest"]),
    )


def tail(output: bytes | str | None) -> str:
    if output is None:
        return ""
    text = output.decode(errors="replace") if isinstance(output, bytes) else output
    if len(text) <= CHECK_OUTPUT_MAX_CHARS:
        return text
    return "[earlier output omitted]\n" + text[-CHECK_OUTPUT_MAX_CHARS:]


def run_command(command: list[str], root: Path) -> dict[str, Any]:
    """Run a confirmed check without a shell. Return its exit code and its output."""
    try:
        done = subprocess.run(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "exit_code": None,
            "timed_out": True,
            "output": tail(exc.output)
            + f"\n[stopped after {CHECK_TIMEOUT_SECONDS} seconds]",
        }
    except OSError as exc:
        return {"exit_code": None, "timed_out": False, "output": str(exc)}

    return {
        "exit_code": done.returncode,
        "timed_out": False,
        "output": tail(done.stdout),
    }


def text_value(body: dict, key: str, limit: int) -> str | None:
    """Return a text field. An empty or blank value is None."""
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"{key} must be text of at most {limit} characters."
        )
    return value if value.strip() else None


def int_value(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    # A JSON true is a Python int. It is not a record ID.
    if type(value) is not int or value < 1:
        raise HTTPProblem(HTTPStatus.BAD_REQUEST, f"{key} must be a record ID.")
    return value


def choice_value(body: dict, key: str, choices: tuple[str, ...]) -> str | None:
    value = body.get(key)
    if value is not None and value not in choices:
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"{key} must be one of {', '.join(choices)}."
        )
    return value


def scopes_value(body: dict) -> list[str]:
    value = body.get("scopes")
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= SCOPES_MAX
        or not all(isinstance(s, str) and s and len(s) <= 100 for s in value)
    ):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST, f"scopes must be 1 to {SCOPES_MAX} domain IDs."
        )
    return value


def command_value(body: dict) -> list[str]:
    value = body.get("command")
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise HTTPProblem(
            HTTPStatus.BAD_REQUEST,
            "command must be the argument list that you confirmed.",
        )
    return value


def find_record(store: Store, memory: int) -> dict:
    for record in store.records():
        if record["id"] == memory:
            return record
    raise HTTPProblem(HTTPStatus.NOT_FOUND, f"Record {memory} does not exist.")


def matches(
    record: dict,
    status: str | None,
    kind: str | None,
    domain: str | None,
    text: str | None,
) -> bool:
    """Apply the filters of the record table."""
    if status and record["status"] != status:
        return False
    if kind and record["kind"] != kind:
        return False
    if domain and domain not in json.loads(record["scopes"]):
        return False
    if text:
        fields = ("text", "evidence", "example", "proposed_example", "proof")
        haystack = "\n".join(record[f] or "" for f in fields).casefold()
        return text.casefold() in haystack
    return True


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        state: Path,
        *,
        port: int = 0,
        benchmark_report: Path | None = None,
        quiet: bool = True,
    ) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.state = state
        self.token = secrets.token_urlsafe(32)
        self.benchmark_report = benchmark_report
        self.quiet = quiet
        # Repository settings go into the process environment while a store is open.
        # One store is open at a time. Checks run outside this lock.
        self.store_lock = threading.Lock()
        self.pending: dict[str, PendingCheck] = {}
        self.pending_judges: dict[str, PendingJudge] = {}
        self.pending_lock = threading.Lock()
        port = self.server_address[1]
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{host}" for host in self.hosts}

    def url(self, digest: str | None = None) -> str:
        page = f"http://127.0.0.1:{self.server_address[1]}/{self.token}/"
        return page + (f"#/{digest}/review" if digest else "")

    @contextmanager
    def open_store(self, digest: str, *, vectors: bool) -> Iterator[Store]:
        """Open the store of a project with the settings of its repository."""
        if not STORE_DIGEST.fullmatch(digest) or not (self.state / digest).is_dir():
            raise HTTPProblem(HTTPStatus.NOT_FOUND, "This project does not exist.")

        project = describe_project(self.state / digest)
        if not project["available"] or project["root"] is None:
            raise HTTPProblem(
                HTTPStatus.CONFLICT, project["problem"] or "Not available."
            )

        root = Path(project["root"])
        with self.store_lock:
            applied = apply_settings(root, self.state)
            try:
                store = Store(root, self.state, vectors=vectors)
                try:
                    if store.folder.name != digest:
                        raise HTTPProblem(
                            HTTPStatus.CONFLICT,
                            f"The repository at {root} uses another store now.",
                        )
                    yield store
                finally:
                    store.close()
            finally:
                for key in applied:
                    os.environ.pop(key, None)

    def confirm_later(
        self, digest: str, memory: int, purpose: str, command: list[str]
    ) -> str:
        """Return a one-time confirmation for a check that the user sees now."""
        confirmation = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.pending_lock:
            for key in [k for k, v in self.pending.items() if v["expires"] < now]:
                del self.pending[key]
            while len(self.pending) >= CONFIRMATIONS_MAX:
                del self.pending[next(iter(self.pending))]

            self.pending[confirmation] = PendingCheck(
                digest=digest,
                memory=memory,
                purpose=purpose,
                command=command,
                expires=now + CONFIRMATION_SECONDS,
            )
        return confirmation

    def confirm_judge_later(
        self, digest: str, task: str | None = None, memory: int | None = None
    ) -> str:
        """Return a one-time confirmation for a judge run that the user sees now."""
        confirmation = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.pending_lock:
            for key in [
                k for k, v in self.pending_judges.items() if v["expires"] < now
            ]:
                del self.pending_judges[key]
            while len(self.pending_judges) >= CONFIRMATIONS_MAX:
                del self.pending_judges[next(iter(self.pending_judges))]
            self.pending_judges[confirmation] = PendingJudge(
                digest=digest,
                task=task,
                memory=memory,
                expires=now + CONFIRMATION_SECONDS,
            )
        return confirmation

    def take_judge_confirmation(
        self,
        confirmation: object,
        digest: str,
        task: str | None = None,
        memory: int | None = None,
    ) -> None:
        with self.pending_lock:
            found = (
                self.pending_judges.pop(confirmation, None)
                if isinstance(confirmation, str)
                else None
            )
        if (
            found is None
            or found["expires"] < time.monotonic()
            or (found["digest"], found["task"], found["memory"])
            != (digest, task, memory)
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Confirm the judge run again. A confirmation is good for one run of one task or record.",
            )

    def take_confirmation(self, confirmation: object) -> PendingCheck:
        with self.pending_lock:
            found = (
                self.pending.pop(confirmation, None)
                if isinstance(confirmation, str)
                else None
            )
        if found is None or found["expires"] < time.monotonic():
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Confirm the check again. A confirmation is good for one run.",
            )
        return found


class Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "mem-construct-ui"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.quiet:
            super().log_message(format, *args)

    def do_GET(self) -> None:
        self.dispatch("GET")

    def do_POST(self) -> None:
        self.dispatch("POST")

    def dispatch(self, method: str) -> None:
        try:
            self.guard()
            url = urlsplit(self.path)
            prefix = f"/{self.server.token}"
            if url.path == prefix:
                self.send(
                    HTTPStatus.MOVED_PERMANENTLY,
                    b"",
                    "text/plain",
                    location=prefix + "/",
                )
                return

            rest = url.path.removeprefix(prefix + "/")
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            self.route(method, rest, query)
        except HTTPProblem as exc:
            self.send_json(exc.status, {"error": exc.message})
        except ValueError as exc:
            # The Store refused the change. Its message names the rule.
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.OperationalError as exc:
            self.send_json(
                HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"The store is busy: {exc}"}
            )
        except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def guard(self) -> None:
        """Refuse requests from other sites and requests without the session token."""
        if self.headers.get("Host") not in self.server.hosts:
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN, "Use the address that memc ui printed."
            )

        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN, "Requests from other sites are refused."
            )
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN, "Requests from other sites are refused."
            )

        token = urlsplit(self.path).path.split("/")[1:2]
        if not token or not hmac.compare_digest(
            token[0].encode(), self.server.token.encode()
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN, "Open the address that memc ui printed."
            )

    def route(self, method: str, rest: str, query: dict[str, str]) -> None:
        parts = rest.split("/") if rest else []
        if method == "GET" and len(parts) <= 1:
            name = parts[0] if parts else "index.html"
            if name == BENCHMARK_REPORT_PATH:
                return self.send_report()
            if name in STATIC_FILES:
                content = (
                    resources.files(__package__) / "ui-static" / name
                ).read_bytes()
                return self.send(HTTPStatus.OK, content, STATIC_FILES[name])

        if parts[:2] == ["api", "projects"]:
            if len(parts) == 2 and method == "GET":
                return self.send_json(HTTPStatus.OK, self.projects())
            if len(parts) >= 4:
                return self.project_route(method, parts[2], parts[3:], query)
        raise HTTPProblem(HTTPStatus.NOT_FOUND, "This address does not exist.")

    def project_route(
        self, method: str, digest: str, parts: list[str], query: dict[str, str]
    ) -> None:
        get = method == "GET"
        if parts == ["catalog"] and get:
            return self.send_json(HTTPStatus.OK, self.catalog(digest))
        if parts == ["candidates"] and get:
            return self.send_json(HTTPStatus.OK, self.candidates(digest))
        if parts == ["records"] and get:
            return self.send_json(HTTPStatus.OK, self.records(digest, query))
        if parts == ["aliases"] and get:
            return self.send_json(HTTPStatus.OK, self.aliases(digest))
        if parts == ["aliases", "decide"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.decide_aliases(digest, self.body())
            )
        if parts == ["metrics"] and get:
            return self.send_json(HTTPStatus.OK, self.metrics(digest))
        if parts == ["tasks"] and get:
            return self.send_json(HTTPStatus.OK, self.tasks(digest))
        # The task ID is in the body. A session ID is free text, not a path segment.
        if parts == ["tasks", "outcome"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.record_outcome(digest, self.body())
            )
        if parts == ["tasks", "dismiss"] and not get:
            return self.send_json(HTTPStatus.OK, self.dismiss_task(digest, self.body()))
        if parts == ["tasks", "judge"] and get:
            return self.send_json(
                HTTPStatus.OK, self.preview_judge(digest, query.get("task"))
            )
        if parts == ["tasks", "judge"] and not get:
            return self.send_json(HTTPStatus.OK, self.judge_task(digest, self.body()))
        if parts == ["tasks", "verdict-decision"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.decide_verdict(digest, self.body())
            )

        if len(parts) >= 2 and parts[0] == "records":
            if not parts[1].isdigit() or not parts[1].isascii():
                raise HTTPProblem(HTTPStatus.NOT_FOUND, "Give a record ID.")
            memory = int(parts[1])
            action = parts[2:]
            if action == [] and get:
                with self.server.open_store(digest, vectors=False) as store:
                    return self.send_json(HTTPStatus.OK, find_record(store, memory))
            if action == ["check"] and get:
                return self.send_json(
                    HTTPStatus.OK,
                    self.preview_check(digest, memory, query.get("purpose")),
                )
            if action == ["check"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.run_check(digest, memory, self.body())
                )
            if action == ["judge"] and get:
                return self.send_json(
                    HTTPStatus.OK, self.preview_record_judge(digest, memory)
                )
            if action == ["judge"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.judge_record(digest, memory, self.body())
                )
            if len(action) == 1 and action[0] in OPERATIONS and not get:
                return self.send_json(
                    HTTPStatus.OK, self.change(digest, memory, action[0], self.body())
                )
        raise HTTPProblem(HTTPStatus.NOT_FOUND, "This address does not exist.")

    def body(self) -> dict:
        """Read a JSON object. Validate each field where the handler reads it."""
        if self.headers.get_content_type() != "application/json":
            raise HTTPProblem(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send JSON.")

        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise HTTPProblem(
                HTTPStatus.LENGTH_REQUIRED, "Send a Content-Length."
            ) from None
        if not 0 <= length <= BODY_MAX_BYTES:
            # Read a bounded part of the body before the reply. If unread data stays in
            # the socket at close, the client can get a reset instead of this reply.
            self.rfile.read(min(max(length, 0), DRAIN_MAX_BYTES))
            self.close_connection = True
            raise HTTPProblem(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The request is too large."
            )

        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "The request is not valid JSON."
            ) from None
        if not isinstance(data, dict):
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Send a JSON object.")
        return data

    def projects(self) -> list[Project]:
        return list_projects(self.server.state)

    def catalog(self, digest: str) -> dict:
        with self.server.open_store(digest, vectors=False) as store:
            domains = [
                {
                    "id": key,
                    "name": node.get("name") or key,
                    "parent": node.get("parent"),
                }
                for key, node in sorted(store.nodes.items())
            ]
            return {
                "catalog": str(store.catalog_path()),
                "domains": domains,
                "kinds": list(KINDS),
            }

    def candidates(self, digest: str) -> list[dict]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.candidates()

    def records(self, digest: str, query: dict[str, str]) -> list[dict]:
        status = choice_value(query, "status", STATUSES)
        kind = choice_value(query, "kind", KINDS)
        domain = text_value(query, "domain", 100)
        text = text_value(query, "q", SEARCH_MAX_CHARS)
        with self.server.open_store(digest, vectors=False) as store:
            return [
                r for r in store.records() if matches(r, status, kind, domain, text)
            ]

    def aliases(self, digest: str) -> list[dict]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.alias_proposals()

    def decide_aliases(self, digest: str, body: dict) -> list[dict]:
        ids, accept = body.get("ids"), body.get("accept")
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= ALIAS_DECISIONS_MAX
            or not all(type(i) is int and i > 0 for i in ids)
        ):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"ids must be 1 to {ALIAS_DECISIONS_MAX} alias proposal IDs.",
            )
        if type(accept) is not bool:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "accept must be true or false.")

        results = []
        with self.server.open_store(digest, vectors=False) as store:
            # Each decision is one transaction. A refused proposal stops no other one.
            for proposal in dict.fromkeys(ids):
                try:
                    results.append(store.decide_alias(proposal, accept))
                except ValueError as exc:
                    results.append({"id": proposal, "error": str(exc)})
        return results

    def metrics(self, digest: str) -> dict:
        with self.server.open_store(digest, vectors=False) as store:
            return {
                "report": store.report(),
                "stats": store.utility(),
                "benchmark_report": self.server.benchmark_report is not None,
            }

    def tasks(self, digest: str) -> list[TaskListItem]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.task_list()

    def record_outcome(self, digest: str, body: dict) -> TaskListItem:
        """Record or change the verdict of a task. The verdict trains the recall policy."""
        task = text_value(body, "task", 200)
        verdict = choice_value(body, "verdict", VERDICTS)
        evidence = text_value(body, "evidence", 4000)
        if task is None or verdict is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task and a verdict.")
        if evidence is None:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "Give evidence: what you checked."
            )

        with self.server.open_store(digest, vectors=False) as store:
            if not any(item["id"] == task for item in store.task_list()):
                raise HTTPProblem(HTTPStatus.NOT_FOUND, f"Task {task} does not exist.")
            store.outcome(task, verdict == "pass", evidence)
            return next(item for item in store.task_list() if item["id"] == task)

    def dismiss_task(self, digest: str, body: dict) -> TaskListItem:
        """Hide a task that needs no verdict, or show it again."""
        task = text_value(body, "task", 200)
        dismissed = body.get("dismissed")
        if task is None or not isinstance(dismissed, bool):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "Give a task and dismissed as true or false."
            )

        with self.server.open_store(digest, vectors=False) as store:
            store.dismiss_task(task, dismissed)
            return next(item for item in store.task_list() if item["id"] == task)

    def preview_judge(self, digest: str, task: str | None) -> dict:
        """Show the Codex command and the evidence size, and issue a one-time confirmation."""
        if not task:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task.")
        with self.server.open_store(digest, vectors=False) as store:
            prompt = build_judge_prompt(store, task)
            codex = judge_codex_setting()
        return {
            "task": task,
            **judge_preview(codex, prompt),
            "confirmation": self.server.confirm_judge_later(digest, task),
        }

    def preview_record_judge(self, digest: str, memory: int) -> dict:
        """Show the Codex command and the evidence size, and issue a one-time confirmation."""
        with self.server.open_store(digest, vectors=False) as store:
            prompt = build_record_judge_prompt(store, memory)
            codex = judge_codex_setting()
        return {
            "memory": memory,
            **judge_preview(codex, prompt),
            "confirmation": self.server.confirm_judge_later(digest, memory=memory),
        }

    def judge_record(self, digest: str, memory: int, body: dict) -> ProposedReview:
        """Run a confirmed judge outside the store lock, and save its proposed review."""
        self.server.take_judge_confirmation(
            body.get("confirmation"), digest, memory=memory
        )

        with self.server.open_store(digest, vectors=False) as store:
            prompt = build_record_judge_prompt(store, memory)
            codex = judge_codex_setting()
        review = run_record_judge(codex, prompt)
        with self.server.open_store(digest, vectors=False) as store:
            return save_record_review(store, memory, review)

    def judge_task(self, digest: str, body: dict) -> TaskListItem:
        """Run a confirmed judge outside the store lock, and save its proposed verdict."""
        task = text_value(body, "task", 200)
        if task is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task.")
        self.server.take_judge_confirmation(body.get("confirmation"), digest, task)

        with self.server.open_store(digest, vectors=False) as store:
            prompt = build_judge_prompt(store, task)
            codex = judge_codex_setting()
        verdict = run_judge(codex, prompt)
        with self.server.open_store(digest, vectors=False) as store:
            save_judge_verdict(store, task, verdict)
            return next(item for item in store.task_list() if item["id"] == task)

    def decide_verdict(self, digest: str, body: dict) -> TaskListItem:
        """Confirm, change, or reject the verdict that an agent proposed."""
        task = text_value(body, "task", 200)
        decision = choice_value(body, "decision", VERDICT_DECISIONS)
        evidence = text_value(body, "evidence", 4000)
        if task is None or decision is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task and a decision.")

        with self.server.open_store(digest, vectors=False) as store:
            store.decide_verdict(task, decision, evidence)
            return next(item for item in store.task_list() if item["id"] == task)

    def change(self, digest: str, memory: int, operation: str, body: dict) -> dict:
        expect = choice_value(body, "expect", EXPECTED_STATUSES)
        proof = text_value(body, "proof", 4000) if operation == "verify" else None
        example = text_value(body, "example", 4000) if operation == "verify" else None
        replaces = int_value(body, "replaces") if operation == "verify" else None
        scopes = scopes_value(body) if operation == "scope" else None

        if operation == "verify" and proof is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a proof: what you checked.")

        # Verify and restore index the record, so they need the vector index.
        vectors = operation in ("verify", "restore", "forget")
        with self.server.open_store(digest, vectors=vectors) as store:
            find_record(store, memory)
            store.edit(
                memory, operation, proof or "", replaces, scopes, example, expect
            )
            return find_record(store, memory)

    def check_of(self, record: dict, purpose: str | None) -> list[str]:
        if purpose == "proposed":
            if record["status"] != "candidate":
                raise HTTPProblem(
                    HTTPStatus.CONFLICT, "Only a candidate runs its proposed check."
                )
            command = record["proposed_check"]
        elif purpose == "saved":
            if record["status"] != "active":
                raise HTTPProblem(
                    HTTPStatus.CONFLICT, "Only an active record runs its saved check."
                )
            command = record["saved_check"]
        else:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "purpose must be proposed or saved."
            )

        if not command:
            raise HTTPProblem(
                HTTPStatus.NOT_FOUND, f"The record has no {purpose} check."
            )
        return command

    def preview_check(self, digest: str, memory: int, purpose: str | None) -> dict:
        """Show the exact argument list, and issue a one-time confirmation for it."""
        with self.server.open_store(digest, vectors=False) as store:
            command = self.check_of(find_record(store, memory), purpose)
            root = str(store.root)
        assert purpose is not None
        return {
            "memory": memory,
            "purpose": purpose,
            "command": command,
            "shell": shlex.join(command),
            "cwd": root,
            "confirmation": self.server.confirm_later(digest, memory, purpose, command),
        }

    def run_check(self, digest: str, memory: int, body: dict) -> dict:
        """Run a confirmed check. A passing proposed check verifies the candidate.

        A saved check only reports drift, like memc recheck. The command runs outside
        the store lock and outside any transaction.
        """
        purpose = choice_value(body, "purpose", CHECK_PURPOSES)
        command = command_value(body)
        example = text_value(body, "example", 4000)
        pending = self.server.take_confirmation(body.get("confirmation"))

        if (pending["digest"], pending["memory"], pending["purpose"]) != (
            digest,
            memory,
            purpose,
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN, "The confirmation is for another check."
            )

        with self.server.open_store(digest, vectors=False) as store:
            record = find_record(store, memory)
            current = self.check_of(record, purpose)
            root = store.root
            revision = store.head()
        if not command == pending["command"] == current:
            raise HTTPProblem(
                HTTPStatus.CONFLICT,
                "The check changed after you read it. Read it again.",
            )

        if (
            purpose == "proposed"
            and record["kind"] == "rule"
            and not (example or record["example"])
        ):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                "A rule needs an example before its check can verify it.",
            )

        result: dict[str, Any] = {
            "memory": memory,
            "purpose": purpose,
            "command": command,
            **run_command(command, root),
            "verified": False,
        }
        if purpose == "saved":
            result.update(
                verified_revision=record["saved_check_revision"],
                current_revision=revision,
            )
        elif result["exit_code"] == 0:
            with self.server.open_store(digest, vectors=True) as store:
                try:
                    accept_check(store, memory, command, example, "candidate")
                    result["verified"] = True
                except ValueError as exc:
                    result["error"] = (
                        f"The check passed, but the record did not change: {exc}"
                    )
                result["record"] = find_record(store, memory)
        return result

    def send_report(self) -> None:
        path = self.server.benchmark_report
        if path is None or not path.is_file():
            raise HTTPProblem(
                HTTPStatus.NOT_FOUND,
                "Start memc ui with --benchmark-report PATH to link the report.",
            )
        self.send(
            HTTPStatus.OK,
            path.read_bytes(),
            "text/html; charset=utf-8",
            policy=REPORT_POLICY,
        )

    def send_json(self, status: HTTPStatus, data: object) -> None:
        content = json.dumps(data, ensure_ascii=False).encode()
        self.send(status, content, "application/json; charset=utf-8")

    def send(
        self,
        status: HTTPStatus,
        content: bytes,
        content_type: str,
        *,
        policy: str = PAGE_POLICY,
        location: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Security-Policy", policy)
        self.send_header("Cache-Control", "no-store")

        # The URL holds the session token. No other site may read it.
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(content)


def serve(
    state: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
    benchmark_report: Path | None = None,
    digest: str | None = None,
) -> None:
    """Serve the UI until the user stops it with Ctrl+C."""
    server = UIServer(state, port=port, benchmark_report=benchmark_report)
    url = server.url(digest)
    print(f"MemConstruct UI: {url}", flush=True)
    print("The address holds the session token. Press Ctrl+C to stop.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
