"""Run a saved check command and keep the end of its output."""

import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path

from mem_construct.memory.domain.sharing import redact_output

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


def run_saved_check(
    command: list[str],
    root: Path,
    echo: Callable[[bytes], None],
    *,
    timeout: float | None = None,
    environment: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run a saved check and pass its output to echo. Return its exit code and the end of its output.

    With a timeout, a check that runs longer stops with all its child processes.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    kept = bytearray()
    trimmed = False
    # Unbuffered Python output keeps stdout and stderr in the order of the writes.
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **(environment or {})}
    # A selector has no descriptor limit, unlike select.select. It opens before the process
    # starts, so a failure here leaves no process.
    with (
        selectors.DefaultSelector() as selector,
        subprocess.Popen(
            command,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=timeout is not None,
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
                if exited_at is None and deadline and time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(command, timeout or 0)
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
            # A check can close its output and still run.
            process.wait(max(deadline - time.monotonic(), 0) if deadline else None)
        except BaseException as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                # The check has its own process group, so its child processes stop too.
                # The group can end just before the signal.
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.kill()
            raise
    return process.returncode, output_tail(
        kept.decode(errors="replace"), partial_start=trimmed
    )


def output_tail(text: str, *, partial_start: bool = False) -> str:
    """Keep the last whole lines as a terminal shows them, without color codes and secrets.

    A cut line could keep a secret value without its name, so the tail starts at a whole line.
    A cut key could lose its first line, so the secrets leave before the cut.
    """
    text = TERMINAL_CODES.sub("", text)
    if partial_start:
        text = text.partition("\n")[2]
    lines = redact_output(text).rstrip("\n").split("\n")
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
