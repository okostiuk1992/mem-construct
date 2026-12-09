"""Run the installed Codex binary and capture its JSONL trace.

It also reads the token cost of a task from its Codex or Claude Code transcripts.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mem_construct.agents.interface.claude_transcript import claude_turn_cost
from mem_construct.agents.interface.hooks import MEMORY_POLICY, RULE_USE, memory_data
from mem_construct.agents.infrastructure.install_common import FORWARDED, SERVER
from mem_construct.memory.application.store import Store

MODEL = "gpt-6.2-sol"
BUNDLED = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


def uncached_tokens(usage: Mapping[str, Any]) -> int | None:
    total, cached = usage.get("input_tokens"), usage.get("cached_input_tokens")
    if total is None or cached is None:
        return None
    if type(total) is not int or type(cached) is not int or not 0 <= cached <= total:
        raise ValueError("Codex reported inconsistent input token counts.")
    return total - cached


def trace_uncached_tokens(path: str | Path) -> int:
    counts: list[int | None] = []
    pending = False
    with open(path) as trace:
        for line in trace:
            event = json.loads(line)
            kind = event.get("type")
            if kind == "turn.started":
                if pending:
                    raise ValueError("A previous turn in this trace did not complete.")
                pending = True
            elif kind in ("turn.failed", "turn.aborted"):
                raise ValueError("The trace contains an unfinished turn.")
            elif kind == "turn.completed":
                counts.append(uncached_tokens(event.get("usage", {})))
                pending = False

    if pending or not counts or None in counts:
        raise ValueError("The trace lacks completed turns with input and cache counts.")
    return sum(count for count in counts if count is not None)


def host_uncached_tokens(store: Store, task_id: str) -> int | None:
    """Return the uncached input of the task turns from Codex or Claude Code transcripts.

    Return None when a turn has no transcript or did not complete.
    """
    sources: dict[tuple[str, str | None], set[str]] = {}
    for session, turn, path in store.host_turns(task_id):
        sources.setdefault((session, path), set()).add(turn)
    if not sources:
        return None

    total = 0
    home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex")).resolve()
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR", Path.home() / ".claude")).resolve()
    for (session, path), wanted in sources.items():
        if not path:
            return None
        try:
            file = Path(path).resolve()
            if file.is_relative_to(claude / "projects"):
                read_cost = claude_turn_cost
            elif any(
                file.is_relative_to(home / folder)
                for folder in ("sessions", "archived_sessions")
            ):
                read_cost = _completed_turn_cost
            else:
                return None
            with file.open() as transcript:
                count = read_cost(transcript, session, wanted)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(f"The task cost is unknown. {path}: {exc}", file=sys.stderr)
            return None
        if count is None:
            return None
        total += count
    return total


def _completed_turn_cost(
    transcript: Iterable[str], session: str, wanted: set[str]
) -> int | None:
    latest = 0
    latest_input = 0
    start = None
    active = None
    metered = False
    completed = {}
    identified = False
    baseline_known = True

    for line in transcript:
        row = json.loads(line)
        item = row.get("payload", {})
        if row.get("type") == "session_meta":
            if session not in (item.get("id"), item.get("session_id")):
                return None
            identified = True
            if item.get("parent_thread_id") and not latest_input:
                baseline_known = False
        if row.get("type") != "event_msg":
            continue
        event = item.get("type")
        if event == "task_started":
            active, start, metered = (
                item.get("turn_id"),
                latest if baseline_known else None,
                False,
            )
        elif event == "token_count":
            info = item.get("info") or {}
            usage = info.get("total_token_usage") or {}
            current = uncached_tokens(usage)
            if current is not None:
                if current < latest or usage["input_tokens"] < latest_input:
                    return None
                metered |= usage["input_tokens"] > latest_input
                latest, latest_input = current, usage["input_tokens"]
                baseline_known = True
        elif (
            event in ("task_complete", "turn_aborted") and item.get("turn_id") == active
        ):
            if (
                event == "task_complete"
                and active in wanted
                and metered
                and start is not None
            ):
                completed[active] = latest - start
            active = None

    if identified and completed.keys() == wanted:
        return sum(completed.values())
    return None


def binary() -> str:
    for path in (os.getenv("MEMORY_CODEX"), BUNDLED, shutil.which("codex")):
        if path and os.access(path, os.X_OK):
            return path
    raise FileNotFoundError("Set MEMORY_CODEX to the installed Codex executable.")


@contextmanager
def isolated_home(skills: Sequence[Path] = ()) -> Iterator[Path]:
    """Yield a private CODEX_HOME that holds only a link to the user's sign-in file.

    Codex then loads no global AGENTS.md, skills, memories, or rules of the user. Each
    folder in skills is copied to the home, so a benchmark arm can offer one skill. The
    folder holds a link, not a copy, so the credentials stay in one file. If Codex refreshes
    the sign-in and replaces the link with a file, the new file goes back to the user's
    home before the folder is removed. The user keeps the latest token.
    """
    real = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()
    auth = real / "auth.json"
    if not auth.is_file():
        raise FileNotFoundError(f"Sign in to Codex first. {auth} does not exist.")

    folder = Path(tempfile.mkdtemp(prefix="codex-home-"))
    link = folder / "auth.json"
    try:
        link.symlink_to(auth)
        for skill in skills:
            shutil.copytree(skill, folder / "skills" / Path(skill).name)
        yield folder
    finally:
        if link.exists() and not link.is_symlink():
            try:
                os.replace(link, auth)
            except OSError:
                shutil.copy2(link, auth)
        shutil.rmtree(folder, ignore_errors=True)


def run(
    cwd: str | Path,
    prompt: str,
    *,
    trace: Path,
    sandbox: str = "workspace-write",
    config: Sequence[str] = (),
    timeout: float = 180,
    home: Path | None = None,
) -> dict[str, Any]:
    """Run one Codex turn. With home, Codex uses that CODEX_HOME instead of the user's."""
    cmd = [
        binary(),
        "--ask-for-approval",
        "never",
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--sandbox",
        sandbox,
        "--model",
        MODEL,
        "--json",
        "--cd",
        str(cwd),
        *config,
        "-",
    ]

    start = time.monotonic()
    env = {**os.environ, "CODEX_HOME": str(home)} if home else None
    proc = subprocess.run(
        cmd, input=prompt, text=True, capture_output=True, timeout=timeout, env=env
    )
    trace.write_text(proc.stdout)
    messages, usage = [], {}
    for line in proc.stdout.splitlines():
        e = json.loads(line)
        if e.get("item", {}).get("type") == "agent_message":
            messages.append(e["item"]["text"])
        if e["type"] == "turn.completed":
            usage = e.get("usage", {})
    if proc.returncode or not messages or not usage:
        raise RuntimeError(f"Codex turn failed. See {trace}. " + proc.stderr[-600:])

    return {
        "answer": messages[-1],
        "usage": usage,
        "seconds": round(time.monotonic() - start, 2),
    }


def task(cwd: str | Path, prompt: str, task_id: str, *, trace: Path) -> dict[str, Any]:
    store = Store(cwd)
    labels = store.start(task_id, prompt)
    recalled = store.recall(task_id, prompt, "initial")

    args = ["-m", "mem_construct.cli", "--project", str(cwd), "mcp"]
    opts = [
        "-c",
        f"mcp_servers.{SERVER}.command=" + json.dumps(sys.executable),
        "-c",
        f"mcp_servers.{SERVER}.args=" + json.dumps(args),
        "-c",
        f'mcp_servers.{SERVER}.default_tools_approval_mode="approve"',
    ]

    # Follow-up searches run in the MCP process, so it needs the same policy settings.
    for key in FORWARDED:
        if key in os.environ:
            opts += [
                "-c",
                f"mcp_servers.{SERVER}.env.{key}=" + json.dumps(os.environ[key]),
            ]
    instructions = MEMORY_POLICY + " " + RULE_USE
    prompt += "\n\nProject memory:\n" + memory_data(recalled)
    opts += [
        "-c",
        "developer_instructions=" + json.dumps(instructions),
    ]

    result = run(cwd, prompt, trace=trace, config=opts)
    return {
        **result,
        "task": task_id,
        "labels": labels,
        "recalled": [r["id"] for r in recalled["records"]],
    }
