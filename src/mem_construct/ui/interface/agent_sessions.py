"""Exchange repository metadata with Agent Sessions on the same user account."""

import hashlib
import json
import logging
import os
import secrets
import socket
import sqlite3
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NotRequired, TypedDict
from urllib.parse import quote, urlencode

from mem_construct.classification.domain.catalog import path_scopes
from mem_construct.classification.infrastructure.catalog_files import read_catalog
from mem_construct.memory.infrastructure.database import (
    TaskMemory,
    related_memories,
    session_tasks,
    task_memory,
)
from mem_construct.ui.infrastructure.projects import describe_project
from mem_construct.workspace.infrastructure.project import STORE_DIGEST, STORE_FILE
from mem_construct.workspace.infrastructure.settings import (
    DEFAULT_CATALOG,
    catalog_override,
    read_settings,
)

PROTOCOL = 2
TICKET_SECONDS = 60
LIMIT = 2_000_000
LOG = logging.getLogger(__name__)


class Session(TypedDict):
    tokens: int
    files: list[str]
    parent: str
    status: str
    key: str


def group_sessions(rows: object) -> dict[str, dict[str, Session]]:
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ValueError("Invalid session list.")
    groups: dict[str, dict[str, Session]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid session.")
        digest, key = row.get("project"), row.get("key")
        if not isinstance(digest, str) or not STORE_DIGEST.fullmatch(digest):
            raise ValueError("Invalid repository.")
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 512
            or key.partition(":")[0] not in ("codex", "claude", "agy")
            or not key.partition(":")[2]
        ):
            raise ValueError("Invalid session ID.")
        status = row.get("status", "idle")
        if status not in ("waiting", "active", "stalled", "review", "idle", "archived"):
            raise ValueError("Invalid session status.")
        parent = row.get("parent", "")
        if (
            not isinstance(parent, str)
            or len(parent) > 512
            or (
                parent
                and (
                    parent.partition(":")[0] not in ("codex", "claude", "agy")
                    or not parent.partition(":")[2]
                )
            )
        ):
            raise ValueError("Invalid parent ID.")
        tokens = row.get("tokens", 0)
        if type(tokens) is not int or not 0 <= tokens <= 2**53 - 1:
            raise ValueError("Invalid token count.")
        files = row.get("files", [])
        if not isinstance(files, list) or len(files) > 30:
            raise ValueError("Invalid overlap list.")
        for path in files:
            if (
                not isinstance(path, str)
                or not path
                or len(path) > 512
                or Path(path).is_absolute()
                or ".." in Path(path).parts
            ):
                raise ValueError("Invalid relative file name.")
        groups.setdefault(digest, {})[key] = Session(
            key=key, status=status, parent=parent, files=files, tokens=tokens
        )
    return groups


class Indicators(TypedDict):
    delivered: int
    created: int
    verified: int
    candidates: int
    passed: NotRequired[int]
    failed: NotRequired[int]
    unjudged: NotRequired[int]


def indicators(tasks: list[TaskMemory], legacy: bool) -> Indicators:
    stats = Indicators(
        delivered=len({mid for task in tasks for mid in task["delivered"]}),
        created=sum(len(task["created"]) for task in tasks),
        verified=sum(len(task["verified"]) for task in tasks),
        candidates=sum(len(task["candidates"]) for task in tasks),
    )
    if legacy:
        stats.update({"passed": 0, "failed": 0, "unjudged": len(tasks)})
    return stats


class Usage(TypedDict):
    agent: str
    sessions: int
    tokens: int
    stats: Indicators
    pass_rate: NotRequired[None]


def usage(
    rows: dict[str, Session],
    tasks: dict[str, list[str]],
    memory: dict[str, TaskMemory],
    legacy: bool,
) -> list[Usage]:
    """Group a child with its parent only when both belong to this repository."""
    groups: dict[str, set[str]] = {}
    linked: dict[str, set[str]] = {}
    for key, ids in tasks.items():
        parent = rows[key]["parent"]
        if parent not in rows:
            parent = key
        agent = parent.partition(":")[0]
        groups.setdefault(agent, set()).add(parent)
        linked.setdefault(agent, set()).update(ids)
    result = []
    for agent, keys in sorted(groups.items()):
        stats = indicators([memory[t] for t in linked[agent]], legacy)
        item = Usage(
            agent=agent,
            sessions=len(keys),
            tokens=sum(rows[k]["tokens"] for k in keys),
            stats=stats,
        )
        if legacy:
            item["pass_rate"] = None
        result.append(item)
    return result


def suggestions(
    folder: Path, root: str | None, rows: dict[str, Session], catalog: str | None
) -> dict[str, list[dict[str, Any]]]:
    paths = {p for row in rows.values() for p in row["files"]}
    if not paths or not root:
        return {}
    try:
        if catalog is None:
            settings = read_settings(folder)
            catalog = (settings["settings"] if settings else {}).get(
                "MEMORY_CATALOG", DEFAULT_CATALOG
            )
        nodes = read_catalog(Path(root) / catalog)
        scopes = {path: path_scopes([path], nodes) for path in paths}
        matches = related_memories(
            folder, {domain for domains in scopes.values() for domain in domains}
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        LOG.warning("Cannot suggest memories for %s: %s", folder.name, exc)
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for key, row in rows.items():
        seen: set[int] = set()
        for match in matches:
            path = next((p for p in row["files"] if match["domain"] in scopes[p]), None)
            if path and match["id"] not in seen:
                result.setdefault(key, []).append({**match, "path": path})
                seen.add(match["id"])
                if len(seen) == 3:
                    break
    return result


class Companion:
    def __init__(self, state: Path, url: str = "") -> None:
        self.state = state
        # A store request can temporarily change the process environment.
        self.catalog = catalog_override()
        self.url = url
        self.routes: dict[str, str] = {}
        self.tickets: dict[str, float] = {}
        self.ticket_lock = threading.Lock()
        self.snapshot: tuple[float, dict[str, Any]] = (0, {})

    def project(self, digest: str) -> dict[str, Any]:
        expires, projects = self.snapshot
        return projects.get(digest, {}) if time.monotonic() < expires else {}

    def browser_link(self, digest: str, key: str) -> str:
        """Only the authenticated UI can issue a ticket for the local browser."""
        rows = self.project(digest).get("sessions", {})
        if not rows or (key and key not in rows):
            raise ValueError("Refresh the session list and try again.")
        path = "/"
        if key:
            parent = rows[key]["parent"]
            tool, _, sid = (parent or key).partition(":")
            params = {"tool": tool, "id": sid}
            if parent:
                params["agent"] = key.partition(":")[2]
            path = ("/agent?" if parent else "/s?") + urlencode(params)
        ticket = secrets.token_hex(32)
        now = time.monotonic()
        with self.ticket_lock:
            self.tickets = {
                t: until for t, until in self.tickets.items() if until > now
            }
            self.tickets[ticket] = now + TICKET_SECONDS
        return "http://127.0.0.1:7340" + path + "#memc=" + ticket

    def exchange(self, request: object) -> dict[str, Any]:
        if not isinstance(request, dict) or request.get("version") != PROTOCOL:
            raise ValueError("Unsupported protocol.")
        if "redeem" in request:
            ticket = request["redeem"]
            with self.ticket_lock:
                accepted = (
                    isinstance(ticket, str)
                    and self.tickets.pop(ticket, 0) > time.monotonic()
                )
            return {"version": PROTOCOL, "accepted": accepted}
        if "open" in request:
            key = request["open"]
            route = self.routes.get(key) if isinstance(key, str) else None
            if not route or not self.project(route.split("/")[0]) or not self.url:
                return {"version": PROTOCOL, "opened": False}
            return {
                "version": PROTOCOL,
                "opened": webbrowser.open(self.url + "#/" + route),
            }
        # Version 2 clients read verdict keys directly. Both formats use the same tickets.
        version = request.get("project_version", 2)
        if type(version) is not int or version not in (2, 3):
            raise ValueError("Unsupported project version.")
        legacy = version == 2
        routes: dict[str, str] = {}

        def target(route: str) -> str:
            key = hashlib.sha256(route.encode()).hexdigest()
            routes[key] = route
            return key

        projects: dict[str, Any] = {}
        for digest, rows in group_sessions(request.get("sessions")).items():
            folder = self.state / digest
            if not (folder / STORE_FILE).is_file():
                continue
            project = describe_project(folder)
            if not project["available"]:
                continue
            try:
                tasks = session_tasks(folder, set(rows))
                memory = task_memory(
                    folder, {t for group in tasks.values() for t in group}
                )
            except sqlite3.Error as exc:
                LOG.warning("Cannot match sessions for %s: %s", digest, exc)
                continue
            links = {
                task: target(digest + "/tasks?task=" + quote(task, safe=""))
                for values in tasks.values()
                for task in values
            }
            related = suggestions(folder, project["root"], rows, self.catalog)
            for items in related.values():
                for item in items:
                    item["link"] = target(digest + "/records?record=" + str(item["id"]))
            projects[digest] = {
                "related": related,
                "usage": usage(rows, tasks, memory, legacy),
                "tasks": tasks,
                "sessions": rows,
                "links": links,
                "attention": [
                    {
                        "label": label,
                        "count": count,
                        "link": target(digest + "/" + route),
                    }
                    for label, count, route in (
                        (
                            "Memories to verify",
                            project["records"]["candidate"],
                            "review",
                        ),
                        (
                            "Failed memory checks",
                            project["failed_checks"],
                            "records?health=failed",
                        ),
                    )
                    if count
                ],
                "indicators": {
                    key: indicators([memory[t] for t in group], legacy)
                    for key, group in tasks.items()
                },
                "review": {
                    task: [
                        {
                            "id": mid,
                            "link": target(digest + "/review?record=" + str(mid)),
                        }
                        for mid in value["candidates"]
                    ]
                    for task, value in memory.items()
                },
                "sharing": target(digest + "/sharing"),
                "overview": target(digest + "/overview"),
            }
            if legacy:
                projects[digest]["verdicts"] = dict.fromkeys(memory, "unjudged")
        self.routes = routes
        self.snapshot = (time.monotonic() + 35, projects)
        return {"version": PROTOCOL, "projects": projects}

    def listen(self, server: socket.socket, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                client, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                with client, client.makefile("rb") as stream:
                    client.settimeout(3)
                    line = stream.readline(LIMIT + 1)
                    if len(line) > LIMIT or not line.endswith(b"\n"):
                        continue
                    response = json.dumps(self.exchange(json.loads(line))).encode()
                    if len(response) <= LIMIT:
                        client.sendall(response + b"\n")
            except (ValueError, RecursionError, OSError) as exc:
                LOG.warning("Cannot exchange session metadata: %s", exc)

    @contextmanager
    def running(self, directory: Path | None = None) -> Iterator[None]:
        if os.environ.get("MEMC_SESSION_LINK") == "0" or not hasattr(socket, "AF_UNIX"):
            yield
            return
        directory = directory or Path.home() / ".memconstruct-links"
        path = directory / ("mc-" + secrets.token_hex(6) + ".sock")
        stop = threading.Event()
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if (
                directory.is_symlink()
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise PermissionError("The session directory must be private.")
            server = socket.socket(socket.AF_UNIX)
            try:
                server.bind(str(path))
                path.chmod(0o600)
                server.listen(4)
                server.settimeout(0.25)
            except OSError:
                server.close()
                raise
        except OSError as exc:
            LOG.warning("Agent Sessions is unavailable: %s", exc)
            yield
            return
        thread = threading.Thread(target=self.listen, args=(server, stop), daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            server.close()
            thread.join(timeout=1)
            path.unlink(missing_ok=True)
