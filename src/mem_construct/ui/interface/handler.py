"""Route the HTTP requests of the web UI and format the responses."""

import hmac
import json
import os
import shlex
import sqlite3
import subprocess
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from importlib import metadata, resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mem_construct.agents.infrastructure.install import (
    codex_worktree_warnings,
    installation_status,
    profile_problems,
)
from mem_construct.agents.infrastructure.install_common import AGENTS
from mem_construct.workspace.infrastructure.project import git
from mem_construct.ui.interface.sharing import sharing_request
from mem_construct.memory.infrastructure.team_git import MAX_TEAM_BYTES
from mem_construct.memory.application.catalog_sample import (
    CATALOG_EVIDENCE_TASKS,
    DOMAIN_HEALTH_WINDOWS,
    RECENT_TASKS,
    catalog_sample,
    sample_fingerprint,
)
from mem_construct.memory.application.store_modules import (
    maintenance_count,
    needs_more_domains,
)
from mem_construct.memory.domain.records import (
    EVIDENCE_MAX_CHARS as RECORD_EVIDENCE_MAX_CHARS,
    EXAMPLE_MAX_CHARS,
    NOTE_MAX_CHARS,
    TEXT_MAX_CHARS,
    KINDS,
    STATUSES,
    VERIFIABLE_STATUSES,
    CHECK_VERDICT_FAILED,
    RecordChangedError,
    CheckVerdict,
    approval_needs_proof,
    RecordImprovement,
    checked_arguments,
)
from mem_construct.memory.domain.tasks import SummaryChangedError
from mem_construct.workspace.infrastructure.settings import (
    CLI_DEFAULT,
    MODEL_SETTINGS,
    JudgeAgent,
    recall_token_budget,
    vector_min_similarity,
    automatic_approval_setting,
    judge_agent_setting,
    model_choice_judge,
)
from mem_construct.agents.application.summarize_task import (
    prepare_summary,
)
from mem_construct.agents.infrastructure.open_chat import OpenedChat, open_chat
from mem_construct.agents.infrastructure.summary import run_summary_generation
from mem_construct.agents.application.suggest_task_domains import (
    OpenStore,
    Proceed,
    domain_usage,
    judge_module_domain,
    overlap_tasks,
    suggest_overlap,
    usage_overlaps,
    preview_domain_change,
    replay_tasks,
    propose_new_domain,
    revalidate_record_domains,
    settle_memory_domains,
    suggest_task_domains,
)
from mem_construct.classification.domain.catalog import (
    DOMAIN_FIELD_LIMITS,
    OVERLAP_FIELDS,
)
from mem_construct.agents.application.apply_tidy_plan import (
    apply_tidy_items,
    drop_reviewed_item,
    reviewed_moves,
)
from mem_construct.agents.application.keep_tidy_plan import (
    follow_promotion,
    shown_tidy_plan,
    unanswered_part,
)
from mem_construct.agents.application.tidy_catalog import (
    count_waiting_pairs,
)
from mem_construct.ui.interface.background_checks import (
    CHECK_STOPPED,
    CHECK_STOPPED_BY_REQUEST,
)
from mem_construct.agents.application.prepare_tidy_plan import prepare_tidy_plan
from mem_construct.agents.infrastructure.record_improvement import (
    run_record_assessment,
    run_record_improvement,
)
from mem_construct.agents.application.sort_check_failure import sort_check_failure
from mem_construct.agents.application.review_sources import (
    SOURCE_BATCH_MAX,
    prepare_source_batch,
)
from mem_construct.agents.application.judge_record import (
    build_record_judge_prompt,
    prepare_record_review,
    prepare_assistance,
    ASSISTANCE,
    current_fields,
    select_improvements,
    save_record_review,
    source_review,
)
from mem_construct.agents.infrastructure.judge import (
    EVIDENCE_MAX_CHARS,
    RepositoryAccess,
    check_model,
    judge_command,
    run_record_judge,
    run_record_advice,
    GAP_FIELDS,
)
from mem_construct.memory.application.store_records import ProposedReview
from mem_construct.memory.application.store_evidence import (
    TaskListItem,
)

from typing import TYPE_CHECKING
from mem_construct.ui.infrastructure.choices import change_choice, choices_overview
from mem_construct.ui.infrastructure.projects import (
    Project,
    evidence_changes,
    list_projects,
    reconnect_project,
    view_preferences,
    workspace_preferences,
)
from mem_construct.ui.interface.requests import (
    HTTPProblem,
    choice_value,
    domain_change_value,
    find_record,
    int_value,
    matches,
    approval_commands_value,
    choice_change,
    retire_value,
    scopes_value,
    tasks_value,
    text_value,
)
from mem_construct.ui.interface.pending import (
    CONFIRMATION_SECONDS,
    PendingRecordAssistance,
    PendingSummary,
    PendingSourceBatch,
    PendingTaskDelete,
    PendingTasksDelete,
)

if TYPE_CHECKING:
    # server.py imports this module, so import UIServer only for type checks.
    from mem_construct.ui.interface.server import UIServer

STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "companion.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "ui.css": "text/css; charset=utf-8",
}
# Review sends expect, so a decision never overwrites a decision of another process.
OPERATIONS = ("verify", "pin", "unpin", "scope", "forget", "restore", "reopen")
MAX_RECORD_ID = 2**63 - 1
BODY_MAX_BYTES = 64_000
# A term that names a folder can place many modules, and the page sends each path back.
PLACED_MODULES_MAX_BYTES = 1_000_000
# A larger refused body is not read, and the connection closes.
DRAIN_MAX_BYTES = 1024 * 1024
SEARCH_MAX_CHARS = 200
APPROVAL_SUGGESTIONS_MAX = 5
MODULE_PATH_MAX_CHARS = 4096
# The proof of an accepted recommendation is a short prefix and the evidence of the judge.
PROOF_MAX_CHARS = EVIDENCE_MAX_CHARS + 100
# The start of the proof that the store keeps when the user approves without own text.
SUBMITTED_EVIDENCE_PROOF = "Approved after review of the submitted evidence: "
ALIAS_DECISIONS_MAX = 200
OVERLAP_DECISIONS_MAX = 200
OVERLAP_ROUTES = [
    ["catalog", "overlaps", name] for name in ("keep", "restore", "share")
]
BENCHMARK_REPORT_PATH = "benchmark-report"
# The page uses the system fonts, so it loads nothing from another site.
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "style-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# The benchmark report runs in a sandbox with an opaque origin, so it cannot call the API.
REPORT_POLICY = "sandbox allow-scripts allow-popups; frame-ancestors 'none'"


def judge_preview(
    judge: JudgeAgent, prompt: str, repository: RepositoryAccess | None = None
) -> dict[str, object]:
    """Show the judge command and prompt size before the run."""
    command = judge_command(
        judge, Path("<temporary folder>"), "<answer schema>", repository
    )
    return {
        "agent": judge.name,
        "command": command,
        "shell": shlex.join(command),
        "prompt_chars": len(prompt),
    }


def overlap_rows(body: dict) -> list[dict[str, str]]:
    """Return the overlaps that a decision names: the fields of each row are strings."""
    rows = body.get("overlaps")
    if not isinstance(rows, list) or not 0 < len(rows) <= OVERLAP_DECISIONS_MAX:
        raise ValueError("Select the overlaps.")
    overlaps = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Select the overlaps.")
        fields: dict[str, str] = {}
        for key in OVERLAP_FIELDS:
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Select the overlaps.")
            fields[key] = value
        overlaps.append(fields)
    return overlaps


def module_path(body: dict) -> str:
    path = text_value(body, "module", MODULE_PATH_MAX_CHARS)
    if path is None:
        raise ValueError("Select a module.")
    return path


def source_ids(body: dict) -> list[int]:
    ids = body.get("memories")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= SOURCE_BATCH_MAX
        or not all(type(value) is int and 0 < value <= MAX_RECORD_ID for value in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError(
            f"Select between one and {SOURCE_BATCH_MAX} distinct memories."
        )
    return ids


def package_build() -> dict[str, str | None]:
    """Return the package version, and the commit when the package runs from a checkout."""
    source = Path(__file__).resolve().parents[4]
    commit = None
    if (source / ".git").exists() and (source / "src/mem_construct").is_dir():
        try:
            commit = git(source, "rev-parse", "--short=12", "HEAD")
        except subprocess.CalledProcessError:
            commit = None
    try:
        version = metadata.version("mem-construct")
    except metadata.PackageNotFoundError:
        version = None
    return {"version": version, "commit": commit}


class Handler(BaseHTTPRequestHandler):
    server: "UIServer"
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
            self.send_json(
                exc.status,
                {
                    "error": exc.message,
                    **({"code": exc.code} if exc.code else {}),
                    **({"recover": exc.recover} if exc.recover else {}),
                },
            )
        except (SummaryChangedError, RecordChangedError) as exc:
            code = (
                "summary_changed"
                if isinstance(exc, SummaryChangedError)
                else "record_changed"
            )
            self.send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": str(exc),
                    "code": code,
                    "recover": "regenerate",
                },
            )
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
                content = (resources.files(__package__) / "static" / name).read_bytes()
                return self.send(HTTPStatus.OK, content, STATIC_FILES[name])

        if parts == ["api", "workspace"]:
            changes = None if method == "GET" else self.body()
            with self.server.store_lock:
                saved = workspace_preferences(self.server.state, changes)
            return self.send_json(HTTPStatus.OK, saved)

        if parts == ["api", "settings"]:
            change = None if method == "GET" else choice_change(self.body())
            if change is not None:
                self.check_model_choice(*change)
            with self.server.store_lock:
                if change is not None:
                    change_choice(self.server.state, *change)
                overview = choices_overview(self.server.state)
            return self.send_json(HTTPStatus.OK, {**overview, **package_build()})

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
        if get and parts == ["sessions", "open"]:
            try:
                location = self.server.companion.browser_link(
                    digest, query.get("key", "")
                )
            except ValueError:
                if "text/html" not in self.headers.get("Accept", ""):
                    raise
                return self.send(
                    HTTPStatus.BAD_REQUEST,
                    b"""<!doctype html><html lang="en"><meta charset="utf-8">
                    <meta name="viewport" content="width=device-width, initial-scale=1">
                    <title>Connection expired - MemConstruct</title>
                    <link rel="stylesheet" href="../../../../ui.css">
                    <main><section class="card"><h1>This session link has expired.</h1>
                    <p>Make sure Agent Sessions is running. Open a new link from MemConstruct.</p>
                    <a href="../../../../#/projects">Return to All projects</a></section></main></html>""",
                    "text/html; charset=utf-8",
                )
            return self.send(HTTPStatus.SEE_OTHER, b"", "text/plain", location=location)
        if get and parts == ["sessions"]:
            return self.send_json(HTTPStatus.OK, self.server.companion.project(digest))
        if (parts == ["sharing"] and get) or (
            len(parts) == 2 and parts[0] == "sharing" and method == "POST"
        ):
            operation = "status" if get else parts[1]
            payload = {} if get else self.body(MAX_TEAM_BYTES * 2)
            response = sharing_request(
                lambda: self.server.open_store(digest, vectors=operation == "apply"),
                operation,
                payload,
            )
            return self.send_json(HTTPStatus.OK, response)
        if parts == ["reconnect"] and not get:
            root = self.body().get("root")
            with self.server.store_lock:
                project = reconnect_project(self.server.state, digest, root)
            return self.send_json(HTTPStatus.OK, project)
        if parts == ["attention"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                version = f"{store.head()}-{store.current_catalog_version()}"
                summary: dict[str, object] = {"version": version}
                if query.get("version") != version:
                    summary["records"] = [
                        {
                            "status": r["status"],
                            "proposal_ready": r.get("proposal_ready", False),
                            "investigation_open": r.get("investigation_open", False),
                            "earlier_investigation": bool(
                                r.get("earlier_investigation")
                            ),
                            "check_review_open": r["check_review_open"],
                            "missing_domains": r["missing_domains"],
                            "scopes_catalog_changed": r["scopes_catalog_changed"],
                            "domain_review": {
                                "status": (r["domain_review"] or {}).get("status")
                            },
                        }
                        for r in store.records()
                        if r["status"] in ("active", "contradicted")
                    ]
            return self.send_json(HTTPStatus.OK, summary)
        if len(parts) == 2 and parts[0] == "source-reviews" and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.review_sources(digest, parts[1], self.body())
            )
        if parts == ["recall-preview"] and not get:
            prompt = text_value(self.body(), "prompt", 2000)
            if not prompt:
                raise ValueError("Supply a sample prompt.")
            with self.server.open_store(digest, vectors=False) as store:
                preview = store.preview_recall(prompt)
            return self.send_json(HTTPStatus.OK, preview)
        if parts == ["evidence"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                root, records = store.root, store.records()
            return self.send_json(HTTPStatus.OK, evidence_changes(root, records))
        if parts == ["diagnostics"]:
            if not get:
                self.body()
            return self.send_json(HTTPStatus.OK, self.diagnostics(digest, not get))
        if parts == ["preferences"]:
            changes = None if get else self.body()
            with self.server.open_store(digest, vectors=False) as store:
                preferences = view_preferences(store.folder, changes)
            if changes and "autoModuleCheck" in changes:
                self.server.module_checks.end_pause(digest)
            if changes and "autoTidyPlan" in changes:
                self.server.tidy_checks.end_pause(digest)
            return self.send_json(HTTPStatus.OK, preferences)
        if parts == ["approvals"]:
            allowed = None if get else approval_commands_value(self.body())
            return self.send_json(HTTPStatus.OK, self.approvals(digest, allowed))
        if parts == ["judge"] and get:
            return self.send_json(HTTPStatus.OK, self.judge_agent(digest))
        if parts == ["catalog"] and get:
            return self.send_json(HTTPStatus.OK, self.catalog(digest))
        if parts == ["catalog", "auto-check"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, dict(self.server.catalog_checks.start(digest))
            )
        if parts == ["catalog", "auto-check", "stop"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, dict(self.server.catalog_checks.stop(digest))
            )
        if parts == ["catalog", "modules"] and get:
            return self.send_json(HTTPStatus.OK, self.module_updates(digest))
        if parts == ["catalog", "modules", "auto-check"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, dict(self.server.module_checks.start(digest))
            )
        if parts == ["catalog", "modules", "auto-check", "stop"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, dict(self.server.module_checks.stop(digest))
            )
        if parts == ["catalog", "modules", "suggest"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.suggest_module_domain(digest, self.body())
            )
        if parts == ["catalog", "modules", "assign"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.assign_module(digest, self.body())
            )
        if parts == ["catalog", "modules", "undo"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.undo_placed_module(digest, self.body())
            )
        if parts == ["catalog", "modules", "unshare"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.remove_shared_module(digest, self.body())
            )
        if parts == ["catalog", "domains"] and method == "POST":
            return self.send_json(
                HTTPStatus.CREATED, self.create_domain(digest, self.body())
            )
        if parts == ["catalog", "domains", "propose"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.propose_new_domain(digest, self.body())
            )
        if parts == ["catalog", "tidy"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                plan = shown_tidy_plan(store)
                left = {
                    "modules": maintenance_count(store.module_gaps()),
                    "overlaps": count_waiting_pairs(store),
                    "memories": store.count_unsettled_domains(),
                    "judged": store.count_active_domain_changes(),
                }
            run = self.server.tidy_checks.describe(digest)
            check = self.server.catalog_checks.describe(digest)
            return self.send_json(
                HTTPStatus.OK,
                {"plan": plan, "run": run, "left": left, "memory_run": check},
            )
        if parts == ["catalog", "tidy", "prepare"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.prepare_tidy_plan(digest, self.body())
            )
        if parts == ["catalog", "tidy", "stop"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, dict(self.server.tidy_checks.stop(digest))
            )
        if parts == ["catalog", "tidy", "memories"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.settle_memory_domains(digest, self.body())
            )
        if parts == ["catalog", "tidy", "apply"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK,
                self.apply_tidy_plan(digest, self.body(PLACED_MODULES_MAX_BYTES)),
            )
        if parts == ["catalog", "overlaps", "suggest"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.suggest_overlap(digest, self.body())
            )
        if parts in OVERLAP_ROUTES and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.decide_overlaps(digest, parts[2], self.body())
            )
        if parts == ["catalog", "domains", "health"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.domain_health(digest, self.body())
            )
        if parts == ["catalog", "domains", "change"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK,
                self.change_domain(digest, self.body(PLACED_MODULES_MAX_BYTES)),
            )
        if parts == ["tasks", "domains"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.confirm_task_domains(digest, self.body())
            )
        if parts == ["tasks", "domains", "suggest"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.suggest_task_domains(digest, self.body())
            )
        if parts == ["tasks", "domains", "revalidate"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.revalidate_task_domains(digest, self.body())
            )
        if parts == ["tasks", "domains", "review", "dismiss"] and method == "POST":
            return self.send_json(
                HTTPStatus.OK, self.dismiss_domain_review(digest, self.body())
            )
        if parts == ["candidates"] and get:
            return self.send_json(HTTPStatus.OK, self.candidates(digest))
        if parts == ["records"] and get:
            return self.send_json(HTTPStatus.OK, self.records(digest, query))
        if parts == ["aliases"] and get:
            return self.send_json(HTTPStatus.OK, self.aliases(digest))
        if parts == ["aliases", "local"] and get:
            return self.send_json(HTTPStatus.OK, self.local_aliases(digest))
        if parts == ["aliases", "decide"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.decide_aliases(digest, self.body())
            )
        if parts == ["aliases", "promote"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.promote_aliases(digest, self.body())
            )
        if parts == ["timeline"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                timeline = store.timeline()
            return self.send_json(HTTPStatus.OK, timeline)
        if parts == ["dashboard"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                dashboard = {
                    "reviews": store.overview_reviews(),
                    "aliases": store.alias_proposals(),
                    # Accepted aliases that apply only here until a promotion shares them.
                    "unshared_aliases": len(store.local_aliases()),
                    "domain_decisions": store.count_domain_decisions(),
                    "tasks": store.overview_tasks(),
                }
            return self.send_json(HTTPStatus.OK, dashboard)
        if parts == ["overview"] and get:
            with self.server.open_store(digest, vectors=False) as store:
                overview = {
                    "changes": sum(
                        entry["status"] != "unchanged" for entry in store.team_exports()
                    ),
                }
            return self.send_json(HTTPStatus.OK, overview)
        if parts == ["metrics"] and get:
            days = choice_value(query, "days", ("7", "30", "90"))
            return self.send_json(
                HTTPStatus.OK, self.metrics(digest, int(days) if days else None)
            )
        if parts == ["tasks"] and get:
            return self.send_json(HTTPStatus.OK, self.tasks(digest, query))
        if (
            get
            and len(parts) == 2
            and parts[0] == "tasks"
            and parts[1] in ("produced", "delivered", "commits", "query")
        ):
            task = text_value(query, "task", SEARCH_MAX_CHARS)
            if task is None:
                raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task ID.")
            with self.server.open_store(digest, vectors=False) as store:
                if parts[1] == "delivered":
                    return self.send_json(HTTPStatus.OK, store.delivered_previews(task))
                if parts[1] == "query":
                    return self.send_json(HTTPStatus.OK, store.first_task_query(task))
                items = (
                    store.review_commits(task)
                    if parts[1] == "commits"
                    else store.list_produced_memories(task)
                )
            return self.send_json(HTTPStatus.OK, items)
        # The task ID is in the body. A session ID is free text, not a path segment.
        if parts == ["tasks", "summary", "preview"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.preview_summary(digest, self.body())
            )
        if parts == ["tasks", "summary", "generate"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.generate_summary(digest, self.body())
            )
        if parts == ["tasks", "summary", "apply"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.apply_summary(digest, self.body())
            )
        if parts == ["tasks", "summary", "draft"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.decide_summary_draft(digest, self.body())
            )
        if parts == ["tasks", "delete-preview"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.preview_task_deletion(digest, self.body())
            )
        if parts == ["tasks", "delete"] and not get:
            return self.send_json(HTTPStatus.OK, self.delete_task(digest, self.body()))
        if parts == ["tasks", "delete-many-preview"] and not get:
            return self.send_json(
                HTTPStatus.OK, self.preview_tasks_deletion(digest, self.body())
            )
        if parts == ["tasks", "delete-many"] and not get:
            return self.send_json(HTTPStatus.OK, self.delete_tasks(digest, self.body()))
        if parts == ["tasks", "dismiss"] and not get:
            return self.send_json(HTTPStatus.OK, self.dismiss_task(digest, self.body()))

        if len(parts) >= 2 and parts[0] == "records":
            digits = parts[1].lstrip("0")
            if (
                not digits.isascii()
                or not digits.isdigit()
                or len(digits) > len(str(MAX_RECORD_ID))
            ):
                raise HTTPProblem(HTTPStatus.NOT_FOUND, "Give a record ID.")
            memory = int(digits)
            if memory > MAX_RECORD_ID:
                raise HTTPProblem(HTTPStatus.NOT_FOUND, "Give a record ID.")
            action = parts[2:]
            if action == [] and get:
                with self.server.open_store(digest, vectors=False) as store:
                    return self.send_json(HTTPStatus.OK, find_record(store, memory))
            if action == ["note"] and not get:
                body = self.body()
                if not all(
                    isinstance(body.get(key), str) for key in ("note", "previous")
                ):
                    raise HTTPProblem(
                        HTTPStatus.BAD_REQUEST, "Supply the new and previous notes."
                    )
                note = text_value(body, "note", NOTE_MAX_CHARS) or ""
                previous = text_value(body, "previous", NOTE_MAX_CHARS) or ""
                version = text_value(body, "record_version", 128) or ""
                with self.server.open_store(digest, vectors=False) as store:
                    saved = store.save_recall_note(memory, note, previous, version)
                return self.send_json(HTTPStatus.OK, {"user_note": saved})
            if action == ["open-chat"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.open_source_chat(digest, memory)
                )
            if action == ["review"] and get:
                with self.server.open_store(digest, vectors=False) as store:
                    record = store.read_record_review(memory)
                    if record is None:
                        raise HTTPProblem(
                            HTTPStatus.NOT_FOUND, f"Record {memory} does not exist."
                        )
                    return self.send_json(HTTPStatus.OK, record)
            if action == ["edit"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.edit_candidate(digest, memory, self.body())
                )
            if action == ["source-changes"] and get:
                with self.server.open_store(digest, vectors=False) as store:
                    return self.send_json(HTTPStatus.OK, source_review(store, memory))
            if action == ["source-lines"] and not get:
                body = self.body()
                if not isinstance(body.get("previous"), list):
                    raise HTTPProblem(
                        HTTPStatus.BAD_REQUEST, "Supply the displayed source lines."
                    )
                head = text_value(body, "source_head", 64)
                source_version = text_value(body, "record_version", 128)
                if "source_head" in body and not (head and source_version):
                    raise ValueError(
                        "Supply the reviewed commit and the displayed record version."
                    )
                with self.server.open_store(digest, vectors=False) as store:
                    store.save_source_lines(
                        memory,
                        body.get("lines"),
                        body["previous"],
                        expected_head=head,
                        expected_version=source_version,
                    )
                    return self.send_json(HTTPStatus.OK, find_record(store, memory))
            if action == ["delete-preview"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.preview_deletion(digest, memory, self.body())
                )
            if action == ["delete"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.delete_record(digest, memory, self.body())
                )
            if action == ["assistance", "preview"] and not get:
                return self.send_json(
                    HTTPStatus.OK,
                    self.preview_record_assistance(digest, memory, self.body()),
                )
            if action == ["assistance", "generate"] and not get:
                return self.send_json(
                    HTTPStatus.OK,
                    self.generate_record_assistance(digest, memory, self.body()),
                )
            if action == ["assistance", "apply"] and not get:
                return self.send_json(
                    HTTPStatus.OK,
                    self.apply_record_improvement(digest, memory, self.body()),
                )
            if action == ["domains", "revalidate"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.revalidate_record_domains(digest, memory)
                )
            if action == ["check", "sort"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.sort_check_failure(digest, memory)
                )
            if action == ["check", "contradict"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.contradict_disproved_check(digest, memory)
                )
            if action == ["domains", "apply"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.apply_domain_suggestion(digest, memory)
                )
            if action == ["domains", "undo"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.undo_domain_change(digest, memory)
                )
            if action == ["domains", "automatic", "keep"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.keep_domain_change(digest, memory)
                )
            if action == ["domains", "keep"] and not get:
                return self.send_json(
                    HTTPStatus.OK, self.keep_record_scopes(digest, memory)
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

    def body(self, limit: int = BODY_MAX_BYTES) -> dict:
        """Read a JSON object. Validate each field where the handler reads it."""
        if self.headers.get_content_type() != "application/json":
            raise HTTPProblem(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send JSON.")

        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise HTTPProblem(
                HTTPStatus.LENGTH_REQUIRED, "Send a Content-Length."
            ) from None
        if not 0 <= length <= limit:
            # Read a bounded part of the body before the reply. If unread data stays in
            # the socket at close, the client can get a reset instead of this reply.
            self.rfile.read(min(max(length, 0), DRAIN_MAX_BYTES))
            self.close_connection = True
            raise HTTPProblem(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The request is too large."
            )

        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "The request is not valid JSON."
            ) from None
        if not isinstance(data, dict):
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Send a JSON object.")
        return data

    def projects(self) -> list[Project]:
        projects = list_projects(self.server.state)
        for project in projects:
            project["linked_sessions"] = project["available"] and bool(
                self.server.companion.project(project["digest"]).get("sessions")
            )
            if project["available"]:
                self.server.count_project_work(project)
        return projects

    def catalog(self, digest: str) -> dict:
        with self.server.open_store(digest, vectors=False) as store:
            domains = [
                {
                    "id": key,
                    "name": node.get("name") or key,
                    "parent": node.get("parent"),
                    "background": node.get("background", False),
                    "description": node.get("description", ""),
                    "aliases": node.get("aliases", []),
                }
                for key, node in sorted(store.nodes.items())
            ]
            return {
                "catalog": str(store.catalog_path()),
                "version": store.current_catalog_version(),
                "domains": domains,
                "kinds": list(KINDS),
                "source_batch_max": SOURCE_BATCH_MAX,
            }

    def module_updates(self, digest: str) -> dict[str, object]:
        """List the module names that the user adds to or removes from the catalog."""
        with self.server.open_store(digest, vectors=False) as store:
            gaps = store.module_gaps()
            suggestions = store.module_suggestions(gaps["uncovered_modules"])
            errors = store.module_errors(gaps["uncovered_modules"])
            placed = store.placed_modules()
        return {
            **gaps,
            "suggestions": suggestions,
            "errors": errors,
            "placed": placed,
            "count": maintenance_count(gaps),
            "needs_more_domains": needs_more_domains(gaps),
        }

    def suggest_module_domain(self, digest: str, body: dict) -> dict[str, object]:
        path = module_path(body)
        # The judge runs outside the store lock.
        suggestion = judge_module_domain(self.server.store_opener(digest), path)
        if suggestion is None:
            raise ValueError("The judge reads this file already. Try again later.")
        return {"suggestion": suggestion}

    def assign_module(self, digest: str, body: dict) -> dict[str, object]:
        """Save the choice of the user in the catalog. A null domain marks a shared module."""
        domain = text_value(body, "domain", BODY_MAX_BYTES)
        if "domain" not in body or (domain is None and body["domain"] is not None):
            raise ValueError("Select a domain, or mark the module as shared.")
        path = module_path(body)
        with self.server.changed_catalog(digest) as store:
            left = store.assign_module(path, domain)
        return {"module": path, "uncovered_modules": left}

    def undo_placed_module(self, digest: str, body: dict) -> dict[str, str]:
        path = module_path(body)
        with self.server.changed_catalog(digest) as store:
            store.undo_placed_module(path)
        return {"module": path}

    def remove_shared_module(self, digest: str, body: dict) -> dict[str, str]:
        module = module_path(body)
        with self.server.changed_catalog(digest) as store:
            store.remove_shared_module(module)
        return {"module": module}

    def prepare_tidy_plan(self, digest: str, body: dict) -> dict[str, object]:
        # The settings of the project name the judge, and they apply only in its open store.
        with self.server.open_store(digest, vectors=False):
            judge = self.domain_judge(body)
        with self.server.tidy_checks.run_now(digest) as run:
            # The page says that the button sends the start of each module.
            plan = prepare_tidy_plan(
                self.server.store_opener(digest), judge, read_modules=run.proceed
            )
            run.error = unanswered_part(plan)
        return {"plan": plan, "run": self.server.tidy_checks.describe(digest)}

    def settle_memory_domains(self, digest: str, body: dict) -> dict[str, object]:
        """Start the check of the memories that wait for their domains, and return its run."""
        with self.server.open_store(digest, vectors=False) as store:
            judge = self.domain_judge(body)
            preferences = view_preferences(store.folder, None)
        # The check of the project reads the other memories later, and the page says so.
        repeats = preferences["autoDomainCheck"] == "on"
        stopped = CHECK_STOPPED if repeats else CHECK_STOPPED_BY_REQUEST
        checks = self.server.catalog_checks

        def settle(open_store: OpenStore, proceed: Proceed) -> str | None:
            return settle_memory_domains(open_store, judge, proceed)

        return dict(checks.start_requested(digest, settle, stopped))

    def apply_tidy_plan(self, digest: str, body: dict) -> dict[str, object]:
        token = text_value(body, "token", 64)
        ids = body.get("items")
        if (
            not token
            or not isinstance(ids, list)
            or not ids
            or not all(isinstance(item, str) for item in ids)
        ):
            raise ValueError("Select changes of the plan.")
        shown = body.get("modules", {})
        if not isinstance(shown, dict):
            raise ValueError("Supply the modules of each change.")
        modules = {item: self.module_paths(paths) for item, paths in shown.items()}
        with self.server.changed_catalog(digest) as store:
            return dict(apply_tidy_items(store, token, ids, shown_modules=modules))

    def suggest_overlap(self, digest: str, body: dict) -> dict[str, object]:
        overlaps = overlap_rows(body)
        with self.server.open_store(digest, vectors=False) as store:
            # The page names the judge with the suggestion, so another judge needs a reload.
            judge = self.domain_judge(body)
            nodes = store.nodes
            lookups = store.recent_task_lookups(CATALOG_EVIDENCE_TASKS)
        # The judge runs outside the store lock.
        return {"suggestion": suggest_overlap(judge, nodes, overlaps, lookups)}

    def decide_overlaps(
        self, digest: str, decision: str, body: dict
    ) -> dict[str, object]:
        if decision == "keep":
            with self.server.open_store(digest, vectors=False) as store:
                store.keep_overlaps(overlap_rows(body))
                return {"kept_overlaps": store.kept_overlaps()}
        # A shared choice is in the catalog file, so these decisions can change the file.
        with self.server.changed_catalog(digest) as store:
            if decision == "share":
                shared = store.share_overlaps()
                return {"kept_overlaps": store.kept_overlaps(), "shared": shared}
            store.restore_overlaps(overlap_rows(body))
            return {"kept_overlaps": store.kept_overlaps()}

    def create_domain(self, digest: str, body: dict) -> dict[str, str]:
        domain = text_value(body, "id", DOMAIN_FIELD_LIMITS["id"])
        name = text_value(body, "name", DOMAIN_FIELD_LIMITS["name"])
        description = text_value(
            body, "description", DOMAIN_FIELD_LIMITS["description"]
        )
        if not domain or not name:
            raise ValueError("Enter a domain ID and name.")
        # The ID or the name can place a module.
        with self.server.changed_catalog(digest) as store:
            created = store.create_domain(
                domain, name, (description or "") if "description" in body else None
            )
        return created

    def propose_new_domain(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        record = int_value(body, "record")
        if (task is None) == (record is None):
            raise ValueError("Select one task or record.")
        with self.server.open_store(digest, vectors=False) as store:
            evidence = (
                store.inspect(record)
                if record is not None
                else store.summary_evidence(task or "")
            )
            nodes = store.nodes
            judge = judge_agent_setting()
        return {
            "draft": propose_new_domain(
                judge, evidence, nodes, from_record=record is not None
            )
        }

    @staticmethod
    def analysis_window(body: dict) -> int:
        recent = body.get("recent", RECENT_TASKS)
        if type(recent) is not int or recent not in DOMAIN_HEALTH_WINDOWS:
            raise ValueError("Select 10, 50 or 200 recent tasks.")
        return recent

    def domain_health(self, digest: str, body: dict) -> dict[str, object]:
        recent = self.analysis_window(body)
        with self.server.open_store(digest, vectors=False) as store:
            sample = catalog_sample(store, recent)
            nodes = store.nodes
            version = store.current_catalog_version()
            judge = judge_agent_setting()
            kept = store.kept_overlaps()
            evidence = store.recent_task_lookups(CATALOG_EVIDENCE_TASKS)
        lookups = sample["lookups"]
        replay = replay_tasks(nodes, lookups)
        usage = domain_usage(nodes, lookups, sample["active"], replay)
        # The lookup counts follow the window of the user. An overlap has an effect
        # or none in the whole evidence window, which can hold the same tasks.
        if len(evidence) > len(lookups):
            replay = replay_tasks(nodes, evidence)
        overlaps = overlap_tasks(usage_overlaps(usage), replay)
        return {
            "kept_overlaps": kept,
            "overlap_tasks": overlaps,
            "overlap_window": CATALOG_EVIDENCE_TASKS,
            "agent": judge.name,
            "version": version,
            "sample": sample_fingerprint(sample),
            "tasks": len(lookups),
            "usage": usage,
        }

    @staticmethod
    def domain_judge(body: dict) -> JudgeAgent:
        judge = judge_agent_setting()
        if "agent" in body and body["agent"] != judge.name:
            raise ValueError("The judge changed. Reload the page and try again.")
        return judge

    @staticmethod
    def reviewed_tidy_item(body: dict) -> tuple[str, str] | None:
        """Return the token of a tidy-up plan and its change that the user saves in the
        dialog of a domain, or None for a change that is not of a plan."""
        named = body.get("tidy")
        if named is None:
            return None
        if not isinstance(named, dict):
            raise ValueError("Select a change of the plan.")
        token, item = text_value(named, "token", 64), text_value(named, "item", 16)
        if not token or not item:
            raise ValueError("Select a change of the plan.")
        return token, item

    @staticmethod
    def module_paths(modules: object) -> list[str]:
        """Return the modules that the page named as an effect of a change."""
        if not isinstance(modules, list) or not all(
            isinstance(path, str) for path in modules
        ):
            raise ValueError("The modules must be a list of files.")
        return modules

    def change_domain(self, digest: str, body: dict) -> dict[str, object]:
        """Preview or save an edit, a merge or a removal of one domain."""
        change = domain_change_value(body)
        recent = self.analysis_window(body)
        version = text_value(body, "version", 128)
        operation = choice_value(body, "operation", ("preview", "apply"))
        if not version or not operation:
            raise ValueError("Supply the operation and the catalog version.")
        reviewed = self.reviewed_tidy_item(body) if operation == "apply" else None
        shown = self.module_paths(body.get("modules", []))
        with self.server.open_store(digest, vectors=False) as store:
            if operation == "apply":
                # The catalog and the plan change under one store lock.
                moved = reviewed_moves(store, *reviewed, change) if reviewed else {}
                store.change_domain(
                    change, version, may_place=shown, moved_modules=moved
                )
                # The counts are old from here, also when the plan cannot follow.
                self.server.project_work_counts.pop(digest, None)
                if reviewed:
                    drop_reviewed_item(store, reviewed[1], version)
                return {"version": store.current_catalog_version()}
            plan = store.plan_domain_change(change, version)
            nodes, lookups = store.nodes, store.recent_task_lookups(recent)
        return {
            "memories": plan["memories"],
            "uncovered_modules": plan["uncovered_modules"],
            "placed_modules": plan["placed_modules"],
            "impact": preview_domain_change(nodes, plan["nodes"], change, lookups),
        }

    def confirm_task_domains(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise ValueError("Give a task.")
        domains = [] if body.get("scopes") == [] else scopes_value(body)
        with self.server.open_store(digest, vectors=False) as store:
            if "checked" in body:
                checked = body["checked"]
                if isinstance(checked, bool) or not isinstance(checked, (int, float)):
                    raise ValueError("Give the domain review time.")
                current = body.get("current")
                if not isinstance(current, list) or not all(
                    isinstance(item, str) for item in current
                ):
                    raise ValueError("Give the current domain IDs.")
                return {
                    "confirmed_domains": store.accept_task_domain_review(
                        task, checked, current, domains
                    )
                }
            return {"confirmed_domains": store.confirm_task_domains(task, domains)}

    def suggest_task_domains(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise ValueError("Give a task.")
        with self.server.open_store(digest, vectors=False) as store:
            evidence = store.summary_evidence(task)
            nodes = store.nodes
            judge = judge_agent_setting()
        return {"suggestions": suggest_task_domains(judge, evidence, nodes)}

    def revalidate_task_domains(self, digest: str, body: dict) -> dict[str, object]:
        """Ask the judge agent for the domains of a task, and keep the result for review.

        The judge runs outside the store lock. A judge failure is kept as the result,
        so a later revalidation can skip the task.
        """
        task = text_value(body, "task", 200)
        if task is None:
            raise ValueError("Give a task.")
        with self.server.open_store(digest, vectors=False) as store:
            evidence = store.summary_evidence(task)
            nodes = store.nodes
            version = store.current_catalog_version()
            judge = judge_agent_setting()
        suggestions, error = None, None
        try:
            suggestions = suggest_task_domains(judge, evidence, nodes)
        except RuntimeError as exc:
            error = str(exc)
        with self.server.open_store(digest, vectors=False) as store:
            return {
                "review": store.record_domain_review(task, version, suggestions, error)
            }

    def revalidate_record_domains(self, digest: str, memory: int) -> dict[str, object]:
        review = revalidate_record_domains(
            lambda vectors: self.server.open_store(digest, vectors=vectors), memory
        )
        if review is None:
            raise HTTPProblem(HTTPStatus.NOT_FOUND, f"Record {memory} does not exist.")
        return {"review": review}

    def apply_domain_suggestion(self, digest: str, memory: int) -> dict[str, object]:
        with self.server.open_store(digest, vectors=False) as store:
            if not store.apply_domain_suggestion(memory):
                raise HTTPProblem(
                    HTTPStatus.CONFLICT,
                    "The suggestion of this memory changed. Reload the page.",
                )
            return find_record(store, memory)

    def undo_domain_change(self, digest: str, memory: int) -> dict[str, object]:
        with self.server.open_store(digest, vectors=False) as store:
            store.undo_domain_change(memory)
            return find_record(store, memory)

    def keep_domain_change(self, digest: str, memory: int) -> dict[str, object]:
        with self.server.open_store(digest, vectors=False) as store:
            store.keep_domain_change(memory)
            return find_record(store, memory)

    def sort_check_failure(self, digest: str, memory: int) -> dict[str, object]:
        """Ask the judge why the saved check failed, and keep its verdict on that run."""
        with self.server.open_store(digest, vectors=False) as store:
            record = find_record(store, memory)
            failure = store.latest_check_failure(memory)
            repository = RepositoryAccess(store.root, store.head())
            judge = judge_agent_setting()
        previous = record["check_verdict"]
        if record["status"] != "active" or failure is None:
            raise ValueError("The latest check of this active memory did not fail.")
        try:
            verdict = sort_check_failure(judge, repository, record, failure)
        except RuntimeError as exc:
            verdict = CheckVerdict(
                verdict=CHECK_VERDICT_FAILED,
                reason=str(exc),
                command=None,
                checked=time.time(),
            )
        with self.server.open_store(digest, vectors=False) as store:
            store.save_check_verdict(
                memory,
                failure["seq"],
                verdict,
                previous["checked"] if previous else None,
            )
            return find_record(store, memory)

    def contradict_disproved_check(self, digest: str, memory: int) -> dict[str, object]:
        body = self.body()
        version, checked = body.get("record_version"), body.get("verdict_checked")
        if not isinstance(version, str) or not version:
            raise ValueError("Supply the reviewed record version.")
        if isinstance(checked, bool) or not isinstance(checked, (int, float)):
            raise ValueError("Supply the time of the reviewed judge verdict.")
        with self.server.open_store(digest, vectors=True) as store:
            store.contradict_disproved_check(memory, version, float(checked))
            return find_record(store, memory)

    def keep_record_scopes(self, digest: str, memory: int) -> dict[str, object]:
        with self.server.open_store(digest, vectors=False) as store:
            store.keep_record_scopes(memory)
            return find_record(store, memory)

    def dismiss_domain_review(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise ValueError("Give a task.")
        with self.server.open_store(digest, vectors=False) as store:
            store.dismiss_domain_review(task)
        return {"task": task}

    def candidates(self, digest: str) -> list[dict]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.candidates()

    def records(self, digest: str, query: dict[str, str]) -> list[dict]:
        status = choice_value(query, "status", STATUSES)
        visibility = choice_value(query, "visibility", ("current", "history", "all"))
        visibility = visibility or ("all" if status else "current")
        visible_statuses = (
            VERIFIABLE_STATUSES
            if visibility == "current"
            else ("forgotten", "superseded")
            if visibility == "history"
            else STATUSES
        )
        kind = choice_value(query, "kind", KINDS)
        domain = text_value(query, "domain", 100)
        text = text_value(query, "q", SEARCH_MAX_CHARS)
        with self.server.open_store(digest, vectors=False) as store:
            return [
                r
                for r in store.records()
                if r["status"] in visible_statuses
                and matches(r, status, kind, domain, text)
            ]

    def aliases(self, digest: str) -> list[dict]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.alias_proposals()

    def local_aliases(self, digest: str) -> list[dict]:
        with self.server.open_store(digest, vectors=False) as store:
            return store.local_aliases()

    def promote_aliases(self, digest: str, body: dict) -> dict[str, object]:
        promote_all = body.get("all")
        ids = body.get("ids")
        if promote_all is True and "ids" not in body:
            selected: list[int] | None = None
        elif (
            "all" not in body
            and isinstance(ids, list)
            and 1 <= len(ids) <= ALIAS_DECISIONS_MAX
            and all(type(i) is int and i > 0 for i in ids)
        ):
            selected = [int(i) for i in dict.fromkeys(ids)]
        else:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"Supply ids (1 to {ALIAS_DECISIONS_MAX} alias proposal IDs) or all: true.",
            )
        with self.server.changed_catalog(digest) as store:
            version = store.current_catalog_version()
            try:
                promoted = dict(store.promote_aliases(selected))
            except ValueError as exc:
                raise HTTPProblem(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            follow_promotion(store, version)
        return promoted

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

    def diagnostics(self, digest: str, run: bool) -> dict[str, object]:
        with self.server.open_store(digest, vectors=False) as store:
            settings = {
                k: os.environ[k]
                for k in ("MEMORY_SOCKET", "MEMORY_CATALOG")
                if k in os.environ
            }
            problems = profile_problems(settings, store.root) if run else []
            if run:
                problems += codex_worktree_warnings(store.root)
            integrity = store.check_integrity() if run else []
            agents = {}
            for agent in AGENTS:
                installed, error = installation_status(store.root, agent)
                agents[agent] = (
                    "Check failed"
                    if error
                    else "Configured"
                    if installed
                    else "Setup required"
                )
            budget, threshold = recall_token_budget(), vector_min_similarity()
        return {
            "agents": agents,
            "problems": problems,
            "integrity": integrity,
            "budget": budget,
            "threshold": threshold,
        }

    def metrics(self, digest: str, days: int | None) -> dict:
        with self.server.open_store(digest, vectors=False) as store:
            return {
                "report": store.report(),
                "stats": store.utility(days),
                "capture": store.capture_counts(),
                "activity": store.timeline(),
                "benchmark_report": self.server.benchmark_report is not None,
            }

    def tasks(self, digest: str, query: dict[str, str]) -> list[TaskListItem]:
        visibility = (
            choice_value(query, "visibility", ("current", "history", "all")) or "all"
        )
        with self.server.open_store(digest, vectors=False) as store:
            store.apply_waiting_drafts()
            tasks = store.task_list()
            if visibility == "all":
                return tasks
            return [
                task for task in tasks if task["dismissed"] == (visibility == "history")
            ]

    def preview_task_deletion(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task ID.")
        with self.server.open_store(digest, vectors=False) as store:
            preview = store.task_deletion_preview(task)
        token = None
        if preview["allowed"]:
            token = self.server._keep_confirmation(
                self.server.pending_task_deletions,
                PendingTaskDelete(
                    digest=digest,
                    task=task,
                    effects_version=preview["effects_version"],
                    expires=time.monotonic() + CONFIRMATION_SECONDS,
                ),
            )
        return {**preview, "confirmation": token, "confirmation_text": f"DELETE {task}"}

    def delete_task(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        version = text_value(body, "effects_version", 128)
        literal = text_value(body, "confirmation_text", 210)
        token = body.get("confirmation")
        with self.server.pending_lock:
            pending = (
                self.server.pending_task_deletions.pop(token, None)
                if isinstance(token, str)
                else None
            )
        if pending is None or pending["expires"] < time.monotonic():
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Preview the task deletion again. A confirmation permits one deletion attempt.",
            )
        if (pending["digest"], pending["task"], pending["effects_version"]) != (
            digest,
            task,
            version,
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "This confirmation belongs to another task, project, or deletion preview.",
            )
        if literal != f"DELETE {task}":
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"Type DELETE {task} exactly, then preview the deletion again.",
            )
        with self.server.open_store(digest, vectors=False) as store:
            return store.delete_task(
                pending["task"], expected_effects_version=pending["effects_version"]
            )

    def preview_tasks_deletion(self, digest: str, body: dict) -> dict[str, object]:
        tasks = tasks_value(body)
        with self.server.open_store(digest, vectors=False) as store:
            preview = store.tasks_deletion_preview(tasks)
        token = None
        if preview["allowed"]:
            token = self.server._keep_confirmation(
                self.server.pending_tasks_deletions,
                PendingTasksDelete(
                    digest=digest,
                    tasks=preview["tasks"],
                    effects_version=preview["effects_version"],
                    expires=time.monotonic() + CONFIRMATION_SECONDS,
                ),
            )
        text = f"DELETE {len(preview['tasks'])} TASKS"
        return {**preview, "confirmation": token, "confirmation_text": text}

    def delete_tasks(self, digest: str, body: dict) -> dict[str, object]:
        tasks = tasks_value(body)
        version = text_value(body, "effects_version", 128)
        literal = text_value(body, "confirmation_text", 40)
        token = body.get("confirmation")
        with self.server.pending_lock:
            pending = (
                self.server.pending_tasks_deletions.pop(token, None)
                if isinstance(token, str)
                else None
            )
        if pending is None or pending["expires"] < time.monotonic():
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "Preview the task deletion again. A confirmation permits one deletion attempt.",
            )
        if (pending["digest"], pending["tasks"], pending["effects_version"]) != (
            digest,
            sorted(set(tasks)),
            version,
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "This confirmation belongs to other tasks, another project, or another preview.",
            )
        expected = f"DELETE {len(pending['tasks'])} TASKS"
        if literal != expected:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"Type {expected} exactly, then preview the deletion again.",
            )
        with self.server.open_store(digest, vectors=False) as store:
            return store.delete_tasks(
                pending["tasks"], expected_effects_version=pending["effects_version"]
            )

    def dismiss_task(self, digest: str, body: dict) -> TaskListItem:
        """Move a task to Dismissed, or restore it."""
        task = text_value(body, "task", 200)
        dismissed = body.get("dismissed")
        if task is None or not isinstance(dismissed, bool):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "Give a task and dismissed as true or false."
            )

        with self.server.open_store(digest, vectors=False) as store:
            store.dismiss_task(task, dismissed)
            return store.task_item(task)

    def decide_summary_draft(self, digest: str, body: dict) -> TaskListItem:
        """Undo the summary that a draft saved, or discard a failed draft."""
        task = text_value(body, "task", 200)
        action, run = body.get("action"), body.get("started")
        if (
            task is None
            or action not in ("undo", "discard")
            or isinstance(run, bool)
            or not isinstance(run, (int, float))
        ):
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                "Give a task, the action undo or discard, and the draft start time.",
            )

        with self.server.open_store(digest, vectors=False) as store:
            if action == "undo":
                store.undo_automatic_summary(task, run)
            else:
                store.discard_summary_draft(task, run)
            return store.task_item(task)

    def approvals(
        self, digest: str, allowed: list[list[str]] | None
    ) -> dict[str, object]:
        """Return the commands that the user listed. Save them first when supplied."""
        with self.server.open_store(digest, vectors=False) as store:
            if allowed is not None:
                store.save_approval_commands(allowed)
            return {
                "enabled": automatic_approval_setting(),
                "commands": [shlex.join(c) for c in store.approval_commands()],
                "suggestions": [
                    shlex.join(c) for c in store.suggest_approval_commands()
                ][:APPROVAL_SUGGESTIONS_MAX],
            }

    def check_model_choice(
        self, key: str, value: str | None, projects: list[str] | None
    ) -> None:
        """Ask the agent of a model setting to run a new model name before the save."""
        if key not in MODEL_SETTINGS or value in (None, CLI_DEFAULT):
            return
        # A project can name its own agent command. The page saves a name for one project.
        if projects:
            with self.server.open_store(projects[0], vectors=False):
                judge = model_choice_judge(key, value)
        else:
            with self.server.store_lock:
                judge = model_choice_judge(key, value)
        # The run takes seconds, so it does not hold the store lock.
        try:
            check_model(judge)
        except RuntimeError as exc:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"The model {value} was not saved, because its check failed. {exc}",
            ) from exc

    def judge_agent(self, digest: str) -> dict[str, str]:
        """Name the judge agent that the settings of this project select."""
        with self.server.open_store(digest, vectors=False):
            return {"agent": judge_agent_setting().name}

    def preview_summary(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        context = text_value(body, "additional_context", 8000) or ""
        if task is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task.")
        if body.get("reassess", False) is not False:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                "The Tasks page no longer supports reassessment.",
            )
        with self.server.open_store(digest, vectors=False) as store:
            prepared = prepare_summary(store, task, context)
            current_summary = store.task_summary(task)
            judge = judge_agent_setting()
        token = self.server.keep_summary_preview(
            PendingSummary(
                digest=digest,
                task=task,
                prepared=prepared,
                current_summary=current_summary,
                judge=judge,
                expires=time.monotonic() + CONFIRMATION_SECONDS,
                busy=False,
                proposal=None,
                result=None,
            )
        )
        return {
            "task": task,
            "token": token,
            **judge_preview(judge, prepared.prompt),
        }

    def generate_summary(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task.")
        with self.server.claim_summary(body.get("token"), digest, task) as pending:
            if pending["proposal"] is None:
                pending["proposal"] = run_summary_generation(
                    pending["judge"], pending["prepared"].prompt
                )
            pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
            return {
                "proposal": pending["proposal"],
                "current_summary": pending["current_summary"],
                "base_revision": pending["prepared"].base_revision,
                "covered_turn": pending["prepared"].covered_turn,
                "domain_suggestions": [],
            }

    def apply_summary(self, digest: str, body: dict) -> dict[str, object]:
        task = text_value(body, "task", 200)
        if task is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a task.")
        with self.server.claim_summary(body.get("token"), digest, task) as pending:
            if pending["result"] is not None:
                return pending["result"]
            proposal = pending["proposal"]
            if proposal is None:
                raise HTTPProblem(
                    HTTPStatus.CONFLICT,
                    "Generate and review the summary before applying it.",
                )
            with self.server.open_store(digest, vectors=False) as store:
                store.update_task_summary(
                    task,
                    proposal,
                    covered_turn=pending["prepared"].covered_turn,
                    expected_revision=pending["prepared"].base_revision,
                )
                current = store.task_item(task)
            result: dict[str, object] = {"task": current}
            pending["result"] = result
            pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
            return result

    def open_source_chat(self, digest: str, memory: int) -> OpenedChat:
        """Open the chat that submitted a memory. The store names the chat, not the page."""
        with self.server.open_store(digest, vectors=False) as store:
            chat = find_record(store, memory)["chat"]
            if chat is None:
                raise HTTPProblem(
                    HTTPStatus.NOT_FOUND, "This memory has no recorded chat."
                )
            transcript = store.chat_transcript(chat["session"])
        # macOS can wait for the user, so the store is closed first.
        return open_chat(chat["agent"], chat["session"], transcript)

    def edit_candidate(self, digest: str, memory: int, body: dict) -> dict:
        """Save the fields that the user typed. The memory stays a candidate."""
        version = text_value(body, "record_version", 128)
        text = text_value(body, "text", TEXT_MAX_CHARS)
        evidence = text_value(body, "evidence", RECORD_EVIDENCE_MAX_CHARS)
        if version is None or text is None or evidence is None:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                "Supply the claim, the evidence, and the displayed record version.",
            )
        check = body.get("check")
        improvement = RecordImprovement(
            text=text,
            evidence=evidence,
            example=text_value(body, "example", EXAMPLE_MAX_CHARS),
            check=None if check is None else checked_arguments(check),
        )
        with self.server.open_store(digest, vectors=False) as store:
            store.apply_record_improvement(
                memory, improvement, expected_version=version
            )
            return find_record(store, memory)

    def preview_deletion(
        self, digest: str, memory: int, body: dict
    ) -> dict[str, object]:
        version = text_value(body, "record_version", 128)
        if version is None:
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST, "Supply the displayed record version."
            )
        with self.server.open_store(digest, vectors=False) as store:
            preview = store.deletion_preview(memory)
            if preview["record_version"] != version:
                raise RecordChangedError(
                    "The record changed. Read its current content before deleting it."
                )
        return {
            **preview,
            "confirmation": self.server.confirm_deletion_later(
                digest, memory, version, preview["effects_version"]
            )
            if preview["allowed"]
            else None,
            "confirmation_text": f"DELETE {memory}",
        }

    def delete_record(self, digest: str, memory: int, body: dict) -> dict[str, object]:
        version = text_value(body, "record_version", 128)
        literal = text_value(body, "confirmation_text", 100)
        pending = self.server.take_deletion_confirmation(body.get("confirmation"))
        if (pending["digest"], pending["memory"], pending["record_version"]) != (
            digest,
            memory,
            version,
        ):
            raise HTTPProblem(
                HTTPStatus.FORBIDDEN,
                "This confirmation belongs to another record version or project.",
            )
        if literal != f"DELETE {memory}":
            raise HTTPProblem(
                HTTPStatus.BAD_REQUEST,
                f"Type DELETE {memory} exactly, then preview the deletion again.",
            )
        with self.server.open_store(digest, vectors=True) as store:
            return store.delete_record(
                memory,
                expected_version=pending["record_version"],
                expected_effects_version=pending["effects_version"],
            )

    def review_sources(self, digest: str, step: str, body: dict) -> dict:
        if step == "preview":
            commit = text_value(body, "commit", 64)
            if not commit:
                raise ValueError("Select the commit that removed the source lines.")
            memories = source_ids(body)
            resume = None
            clarification = text_value(body, "clarification", 2000)
            if "clarification" in body and (not clarification or "resume" not in body):
                raise ValueError("Enter the intended behavior for this investigation.")
            if "resume" in body:
                if len(memories) != 1 or body.get("fresh"):
                    raise ValueError("Continue one investigation at a time.")
                with self.server.claim_source_batch(body["resume"], digest) as prior:
                    resume = next(
                        (
                            item
                            for item in prior["decisions"] or []
                            if item["memory"] == memories[0]
                            and item["action"] == "investigate"
                        ),
                        None,
                    )
                    if not resume:
                        raise ValueError("Reopen the saved investigation.")
            with self.server.open_store(digest, vectors=False) as store:
                batch = prepare_source_batch(
                    store,
                    commit,
                    memories,
                    fresh=body.get("fresh") is True,
                    resume=resume,
                    clarification=clarification,
                )
                judge = judge_agent_setting()
            token = self.server.keep_source_batch(
                PendingSourceBatch(
                    digest=digest,
                    expires=time.monotonic() + CONFIRMATION_SECONDS,
                    busy=False,
                    batch=batch,
                    judge=judge,
                    decisions=None,
                    result=None,
                )
            )
            return {
                **judge_preview(judge, batch.prompt, batch.repository),
                "token": token,
                "prompt": batch.prompt,
                "head": batch.head,
                "records": batch.records,
                "saved": list(batch.saved),
                "replaces": list(batch.previous) if body.get("fresh") is True else [],
            }

        with self.server.claim_source_batch(body.get("token"), digest) as pending:
            batch = pending["batch"]
            if step == "assess":
                if pending["decisions"] is None:
                    with self.server.open_store(digest, vectors=False) as store:
                        batch.validate(store)
                        if batch.prompt and judge_agent_setting() != pending["judge"]:
                            raise RecordChangedError(
                                "The judge changed. Prepare another review."
                            )
                    decisions = batch.assess(pending["judge"])
                    with self.server.open_store(digest, vectors=False) as store:
                        batch.validate(store)
                        results = batch.recommendations(store, decisions)
                        batch.save_findings(store, results)
                        pending["decisions"] = results
                    pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
                return {"decisions": pending["decisions"]}
            if step != "apply" or pending["decisions"] is None:
                raise ValueError("Review the recommendations before applying them.")
            selected = set(source_ids(body))
            if pending["result"] is not None:
                if set(pending["result"]) != {str(memory) for memory in selected}:
                    raise RecordChangedError(
                        "This review already applied a different selection."
                    )
                return pending["result"]
            by_id = {item["memory"]: item for item in pending["decisions"]}
            if not selected <= by_id.keys():
                raise ValueError("Select only memories from this review.")
            snapshots = [s for s in batch.snapshots if s.memory in selected]
            if any(
                s.drafts or by_id[s.memory]["action"] == "revise" for s in snapshots
            ):
                if body.get("confirm_resolution") is not True:
                    raise ValueError(
                        "Confirm the revision and the listed draft closures."
                    )
            with self.server.open_store(digest, vectors=True) as store:
                applied = store.apply_source_decisions(
                    batch.head,
                    snapshots,
                    [by_id[s.memory] for s in snapshots],
                    batch.latest,
                )
            pending["result"] = applied
            return applied

    def preview_record_assistance(
        self, digest: str, memory: int, body: dict
    ) -> dict[str, object]:
        mode = choice_value(body, "mode", tuple(ASSISTANCE))
        context = text_value(body, "additional_context", 8000) or ""
        if mode is None:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Choose an assistance action.")
        include_repository = body.get("include_repository", False)
        if not isinstance(include_repository, bool) or (
            include_repository and mode != "assess"
        ):
            raise ValueError(
                "Choose whether to include repository evidence in the assessment."
            )
        include_note = body.get("include_note", False)
        if not isinstance(include_note, bool):
            raise ValueError("Choose whether to include the note.")
        with self.server.open_store(digest, vectors=False) as store:
            sources = None
            if "source_head" in body:
                if not include_repository:
                    raise ValueError(
                        "Include repository evidence to review source changes."
                    )
                sources = source_review(store, memory)
                if (
                    body["source_head"] != sources["head"]
                    or body.get("source_lines") != sources["lines"]
                ):
                    raise RecordChangedError("The sources changed. Reload the memory.")
            prepared = prepare_assistance(
                store,
                memory,
                mode,
                context,
                include_note,
                text_value(body, "expected_note", NOTE_MAX_CHARS),
                include_repository,
                sources,
            )
            current = find_record(store, memory)
            if (
                current["record_version"] != prepared.record_version
                or body.get("record_version", prepared.record_version)
                != prepared.record_version
            ):
                raise RecordChangedError("The memory changed. Reload the details.")
            judge = judge_agent_setting()
        token = self.server.keep_record_preview(
            PendingRecordAssistance(
                assessment=None,
                feedback={},
                digest=digest,
                memory=memory,
                mode=mode,
                prepared=prepared,
                current_record=current,
                judge=judge,
                expires=time.monotonic() + CONFIRMATION_SECONDS,
                busy=False,
                proposal=None,
                result=None,
            )
        )
        return {
            "memory": memory,
            "token": token,
            "mode": mode,
            "review_head": prepared.review_head,
            "prompt": prepared.prompt,
            **judge_preview(judge, prepared.prompt),
        }

    def generate_record_assistance(
        self, digest: str, memory: int, body: dict
    ) -> dict[str, object]:
        with self.server.claim_record_assistance(
            body.get("token"), digest, memory
        ) as pending:
            if pending["result"] is not None:
                return pending["result"]
            if pending["mode"] == "assess":
                prepared = pending["prepared"]
                with self.server.open_store(digest, vectors=False) as store:
                    if (
                        store.head() != prepared.review_head
                        or prepared.sources_changed(store, memory)
                        or store.inspect(memory)["record_version"]
                        != prepared.record_version
                    ):
                        raise RecordChangedError(
                            "The project changed. Prepare a new request."
                        )
                if pending["assessment"] is not None:
                    return pending["assessment"]
                assessment = run_record_assessment(pending["judge"], prepared.prompt)
                review = assessment["review"]
                with self.server.open_store(digest, vectors=False) as store:
                    if (
                        store.head() != prepared.review_head
                        or prepared.sources_changed(store, memory)
                        or store.inspect(memory)["record_version"]
                        != prepared.record_version
                    ):
                        raise RecordChangedError(
                            "The project changed during review. Prepare a new request."
                        )
                    # The saved record version does not cover the source lines.
                    if (
                        prepared.source_lines is None
                        and pending["current_record"]["status"] == "candidate"
                    ):
                        save_record_review(
                            store,
                            memory,
                            review,
                            expected_version=prepared.record_version,
                            record_snapshot=prepared.record_snapshot,
                            review_head=prepared.review_head,
                        )
                    current = find_record(store, memory)
                pending["proposal"] = assessment["proposal"]
                combined: dict[str, object] = {
                    **assessment,
                    "review": review
                    if prepared.source_lines is not None
                    else {**review, **(current.get("proposed_review") or {})},
                    "record": current,
                    "original": current_fields(pending["current_record"]),
                    "review_head": prepared.review_head,
                }
                pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
                pending["assessment"] = combined
                return combined
            if pending["mode"] in ("compare", "verify"):
                advice = run_record_advice(pending["judge"], pending["prepared"].prompt)
                answer: dict[str, object] = {"advice": advice}
                pending["result"] = answer
                return answer
            if pending["mode"] == "review":
                review = run_record_judge(pending["judge"], pending["prepared"].prompt)
                if pending["current_record"]["status"] == "active":
                    answer = {"review": review}
                    pending["result"] = answer
                    return answer
                with self.server.open_store(digest, vectors=False) as store:
                    saved = save_record_review(
                        store,
                        memory,
                        review,
                        expected_version=pending["prepared"].record_version,
                        record_snapshot=pending["prepared"].record_snapshot,
                    )
                    current = find_record(store, memory)
                response: dict[str, object] = {
                    "review": saved
                    if saved.get("retained_current")
                    else {**review, **saved},
                    "record": current,
                }
                pending["result"] = response
                pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
                return response
            if pending["proposal"] is None:
                reply = run_record_improvement(
                    pending["judge"], pending["prepared"].prompt
                )
                pending["feedback"] = {
                    key: str(value) for key, value in reply.items() if key in GAP_FIELDS
                }
                pending["proposal"] = {
                    "text": reply["text"],
                    "evidence": reply["evidence"],
                    "example": reply["example"],
                    "check": reply["check"],
                }
            pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
            return {
                "proposal": pending["proposal"],
                "feedback": pending["feedback"],
                "original": current_fields(pending["current_record"]),
                "current_record": pending["current_record"],
                "record_version": pending["prepared"].record_version,
            }

    def apply_record_improvement(
        self, digest: str, memory: int, body: dict
    ) -> dict[str, object]:
        with self.server.claim_record_assistance(
            body.get("token"), digest, memory
        ) as pending:
            if pending["mode"] not in ("improve", "assess"):
                raise HTTPProblem(
                    HTTPStatus.CONFLICT,
                    "A review recommendation cannot replace record content.",
                )
            if pending["result"] is not None:
                return pending["result"]
            if pending["proposal"] is None:
                raise HTTPProblem(
                    HTTPStatus.CONFLICT,
                    "Generate and compare improvements before applying them.",
                )
            proposal = select_improvements(
                pending["current_record"],
                pending["proposal"],
                body.get("fields", list(pending["proposal"])),
                body.get("edits", {}) if pending["mode"] == "assess" else {},
            )
            with self.server.open_store(digest, vectors=False) as store:
                if pending["prepared"].sources_changed(store, memory) or (
                    pending["prepared"].review_head
                    and pending["prepared"].review_head != store.head()
                ):
                    raise RecordChangedError(
                        "The repository changed. Request a fresh assessment."
                    )
                if pending["current_record"]["status"] == "active":
                    current = store.create_record_revision(
                        memory,
                        proposal,
                        expected_version=pending["prepared"].record_version,
                    )
                else:
                    current = store.apply_record_improvement(
                        memory,
                        proposal,
                        expected_version=pending["prepared"].record_version,
                    )
            response: dict[str, object] = {"record": current}
            pending["result"] = response
            pending["expires"] = time.monotonic() + CONFIRMATION_SECONDS
            return response

    def preview_record_judge(self, digest: str, memory: int) -> dict:
        """Show the judge command and the evidence size, and issue a one-time confirmation."""
        with self.server.open_store(digest, vectors=False) as store:
            prompt = build_record_judge_prompt(store, memory)
            judge = judge_agent_setting()
        return {
            "memory": memory,
            **judge_preview(judge, prompt),
            "confirmation": self.server.confirm_judge_later(digest, memory=memory),
        }

    def judge_record(self, digest: str, memory: int, body: dict) -> ProposedReview:
        """Run a confirmed judge outside the store lock, and save its proposed review."""
        self.server.take_judge_confirmation(
            body.get("confirmation"), digest, memory=memory
        )

        with self.server.open_store(digest, vectors=False) as store:
            prepared = prepare_record_review(store, memory)
            judge = judge_agent_setting()
        review = run_record_judge(judge, prepared.prompt)
        with self.server.open_store(digest, vectors=False) as store:
            return save_record_review(
                store,
                memory,
                review,
                expected_version=prepared.record_version,
                record_snapshot=prepared.record_snapshot,
            )

    def change(self, digest: str, memory: int, operation: str, body: dict) -> dict:
        expect = choice_value(body, "expect", VERIFIABLE_STATUSES)
        proof = (
            text_value(body, "proof", PROOF_MAX_CHARS)
            if operation == "verify"
            else None
        )
        example = text_value(body, "example", 4000) if operation == "verify" else None
        replaces = int_value(body, "replaces") if operation == "verify" else None
        retire = retire_value(body) if operation == "verify" else {}
        scopes = scopes_value(body) if operation == "scope" else None
        expected_version = text_value(body, "record_version", 128)

        # The user approves the evidence that the page shows, and enters no text.
        missing = operation == "verify" and proof is None
        submitted = missing and body.get("submitted_evidence") is True
        if missing and not submitted:
            raise HTTPProblem(HTTPStatus.BAD_REQUEST, "Give a proof: what you checked.")

        # Verify and restore index the record, so they need the vector index.
        vectors = operation in ("verify", "restore", "forget", "reopen")
        with self.server.open_store(digest, vectors=vectors) as store:
            current = find_record(store, memory)
            if (
                operation == "verify"
                and proof
                and proof.startswith("Accepted the judge recommendation: ")
            ):
                recommendation = current.get("proposed_review")
                if (
                    recommendation
                    and recommendation.get("review_head")
                    and (
                        recommendation["stale"]
                        or not recommendation["accept"]
                        or proof
                        != "Accepted the judge recommendation: "
                        + recommendation["evidence"]
                    )
                ):
                    raise RecordChangedError(
                        "The recommendation changed. Request a fresh assessment."
                    )
            if submitted:
                if "related" not in current or approval_needs_proof(current, retire):
                    raise RecordChangedError(
                        "This memory has a warning. Enter what you checked."
                    )
                proof = SUBMITTED_EVIDENCE_PROOF + current["evidence"]
            store.edit(
                memory,
                operation,
                proof or "",
                replaces,
                scopes,
                example,
                expect,
                expected_version=expected_version,
                review_revision_sources=True,
                retire=retire,
            )
            return find_record(store, memory)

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
