"""Run a saved check command and keep the end of its output."""

import os
import re
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

# The end of a failed check output that the store keeps, so the user can see why it failed.
OUTPUT_TAIL_LINES = 20
OUTPUT_TAIL_CHARS = 2000
# A longer line keeps its start, where a test runner names the file and the test.
OUTPUT_LINE_CHARS = 200
# Bytes kept while the command runs. The margin keeps whole lines after the cut.
OUTPUT_BUFFER_BYTES = 16 * OUTPUT_TAIL_CHARS
READ_BYTES = 65536
POLL_SECONDS = 0.1
# The time that output of a background process can still arrive after the check exits.
DRAIN_SECONDS = 1.0
# Terminal color and cursor codes. The UI would show them as text.
TERMINAL_CODES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@dataclass(frozen=True)
class UnattendedRun:
    """The environment and the limits of a check that runs without a terminal."""

    environment: Mapping[str, str]
    seconds: float
    # Another thread sets this event to end the check.
    stop: threading.Event


class CheckStoppedError(RuntimeError):
    """The server stopped the check before it gave a result."""


def require_not_stopped(unattended: UnattendedRun) -> None:
    if unattended.stop.is_set():
        raise CheckStoppedError("MemConstruct stopped during the run.")


def require_time_left(
    command: list[str], started: float, unattended: UnattendedRun
) -> None:
    require_not_stopped(unattended)
    if time.monotonic() - started > unattended.seconds:
        raise subprocess.TimeoutExpired(command, unattended.seconds)


def run_saved_check(
    command: list[str],
    root: Path,
    echo: Callable[[bytes], None],
    *,
    unattended: UnattendedRun | None = None,
) -> tuple[int, str]:
    """Run a saved check and pass its output to echo. Return its exit code and the end of its output.

    An unattended check has no terminal. It reads no input, and it raises TimeoutExpired
    after its time limit, or CheckStoppedError after a stop request. Its background
    processes end with it.
    """
    started = time.monotonic()
    if unattended:
        require_time_left(command, started, unattended)
    kept = bytearray()
    trimmed = False
    # Unbuffered Python output keeps stdout and stderr in the order of the writes.
    env = {
        **(unattended.environment if unattended else os.environ),
        "PYTHONUNBUFFERED": "1",
    }
    # A selector has no descriptor limit, unlike select.select. It opens before the process
    # starts, so a failure here leaves no process.
    with (
        selectors.DefaultSelector() as selector,
        subprocess.Popen(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL if unattended else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            # A group of its own lets a time limit also stop the processes that the check started.
            start_new_session=unattended is not None,
        ) as process,
    ):
        assert process.stdout is not None
        fd = process.stdout.fileno()
        exited_at = None
        try:
            selector.register(fd, selectors.EVENT_READ)
            # A background process of the check can keep the pipe open after the check exits.
            while exited_at is None or time.monotonic() - exited_at < DRAIN_SECONDS:
                if exited_at is None and process.poll() is not None:
                    exited_at = time.monotonic()
                if unattended and exited_at is None:
                    require_time_left(command, started, unattended)
                elif unattended:
                    require_not_stopped(unattended)
                if not selector.select(POLL_SECONDS):
                    continue
                chunk = os.read(fd, READ_BYTES)
                if not chunk:
                    break
                echo(chunk)
                kept += chunk
                if len(kept) > OUTPUT_BUFFER_BYTES:
                    del kept[:-OUTPUT_BUFFER_BYTES]
                    trimmed = True
            # A check can close its output and continue to run.
            while unattended and process.poll() is None:
                require_time_left(command, started, unattended)
                time.sleep(POLL_SECONDS)
            process.wait()
        except BaseException:
            if not unattended:
                process.kill()
            raise
        finally:
            if unattended:
                # The group can outlive the command, and no user sees the processes that stay.
                # macOS refuses a signal to an ended group.
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
    return process.returncode, output_tail(
        kept.decode(errors="replace"), partial_start=trimmed
    )


def output_tail(text: str, *, partial_start: bool = False) -> str:
    """Keep the last whole lines as a terminal shows them, without color codes.

    A cut line could keep a secret value without its name, so the tail starts at a whole line.
    """
    lines = TERMINAL_CODES.sub("", text).rstrip("\n").split("\n")
    if partial_start:
        lines = lines[1:]
    # A carriage return rewrites the line, as a progress bar does.
    lines = [line.rstrip("\r").rsplit("\r", 1)[-1] for line in lines]
    kept = [
        line
        if len(line) <= OUTPUT_LINE_CHARS
        else f"{line[:OUTPUT_LINE_CHARS]}… [{len(line) - OUTPUT_LINE_CHARS} characters cut]"
        for line in lines[-OUTPUT_TAIL_LINES:]
    ]
    while len(kept) > 1 and len("\n".join(kept)) > OUTPUT_TAIL_CHARS:
        kept.pop(0)
    return "\n".join(kept)
