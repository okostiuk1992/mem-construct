"""Open the chat of a task in its desktop app, or resume it in Terminal, on macOS."""

import json
import logging
import re
import shlex
import subprocess
from pathlib import Path
from typing import Literal, TypedDict

RESUME_COMMANDS = {"claude": ["claude", "--resume"], "codex": ["codex", "resume"]}
# A session ID becomes a part of a URL and of a command.
SESSION_ID = re.compile(r"\w[\w-]{0,199}", re.ASCII)
DESKTOP_ID = re.compile(r"local_[A-Za-z0-9-]{1,64}")
DESKTOP_RECORDS = (
    "Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json"
)
# An agent writes the folder of a chat in the first lines of its transcript.
TRANSCRIPT_HEAD_LINES = 40
# The first use of Terminal waits until the user answers the macOS permission request.
OPEN_SECONDS = 60
LOG = logging.getLogger(__name__)


class OpenedChat(TypedDict):
    where: Literal["app", "terminal"] | None
    command: str


def open_chat(agent: str, session: str, transcript: str | None) -> OpenedChat:
    """Open a chat as Agent Sessions does. Without an app, the caller gets the command."""
    if agent not in RESUME_COMMANDS or not SESSION_ID.fullmatch(session):
        raise ValueError("This chat cannot be opened.")
    command = shlex.join([*RESUME_COMMANDS[agent], session])
    folder = chat_folder(transcript)
    if folder:
        # Claude finds a chat only in the folder where the chat started.
        command = f"cd {shlex.quote(folder)} && {command}"
    where: Literal["app", "terminal"] | None = None
    url = app_url(agent, session)
    if url and _run(["open", url]):
        where = "app"
    elif _run(["osascript", "-e", terminal_script(command)]):
        where = "terminal"
    return OpenedChat(where=where, command=command)


def app_url(agent: str, session: str) -> str | None:
    """Return the link of the desktop app. Claude has one only for a chat that it ran."""
    if agent == "codex":
        return f"codex://threads/{session}"
    desktop = claude_desktop_id(session)
    return f"claude://code/continue?session={desktop}" if desktop else None


def claude_desktop_id(session: str) -> str | None:
    for path in Path.home().glob(DESKTOP_RECORDS):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            LOG.warning("Cannot read %s: %s", path.name, exc)
            continue
        if not isinstance(record, dict):
            continue
        if session in (
            record.get("cliSessionId"),
            record.get("lastAssistantCliSessionId"),
        ):
            desktop = record.get("sessionId")
            if isinstance(desktop, str) and DESKTOP_ID.fullmatch(desktop):
                return desktop
    return None


def chat_folder(transcript: str | None) -> str | None:
    """Return the folder where the chat ran, if it still exists."""
    if transcript is None:
        return None
    try:
        with Path(transcript).open(encoding="utf-8") as lines:
            for _, line in zip(range(TRANSCRIPT_HEAD_LINES), lines, strict=False):
                folder = _line_folder(line)
                if folder:
                    usable = folder.isprintable() and Path(folder).is_dir()
                    return folder if usable else None
    except (OSError, UnicodeDecodeError) as exc:
        LOG.warning("Cannot read the transcript of the chat: %s", exc)
    return None


def _line_folder(line: str) -> str | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    payload = entry.get("payload")
    for source in (entry, payload if isinstance(payload, dict) else {}):
        folder = source.get("cwd")
        if isinstance(folder, str) and folder:
            return folder
    return None


def terminal_script(command: str) -> str:
    quoted = command.replace("\\", "\\\\").replace('"', '\\"')
    return f'tell application "Terminal"\nactivate\ndo script "{quoted}"\nend tell'


def _run(command: list[str]) -> bool:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=OPEN_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Cannot run %s: %s", command[0], exc)
        return False
    return result.returncode == 0
