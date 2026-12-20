"""Run a saved check command and keep the end of its output."""

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

# The end of a failed check output that the store keeps, so the user can see why it failed.
OUTPUT_TAIL_LINES = 20
OUTPUT_TAIL_CHARS = 2000
# A longer line keeps its start, where a test runner names the file and the test.
OUTPUT_LINE_CHARS = 200
# Bytes kept while the command runs. The margin keeps whole lines after the cut.
OUTPUT_BUFFER_BYTES = 16 * OUTPUT_TAIL_CHARS
READ_BYTES = 65536
# Terminal color and cursor codes. The UI would show them as text.
TERMINAL_CODES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def run_saved_check(
    command: list[str], root: Path, echo: Callable[[bytes], None]
) -> tuple[int, str]:
    """Run a saved check and pass its output to echo. Return its exit code and the end of its output."""
    kept = bytearray()
    # Unbuffered Python output keeps stdout and stderr in the order of the writes.
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    with subprocess.Popen(
        command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env
    ) as process:
        assert process.stdout is not None
        try:
            while chunk := os.read(process.stdout.fileno(), READ_BYTES):
                echo(chunk)
                kept += chunk
                del kept[:-OUTPUT_BUFFER_BYTES]
        except BaseException:
            process.kill()
            raise
    return process.returncode, output_tail(kept.decode(errors="replace"))


def output_tail(text: str) -> str:
    """Keep the last lines as a terminal shows them, without color codes."""
    # A carriage return rewrites the line, as a progress bar does.
    lines = [
        line.rstrip("\r").rsplit("\r", 1)[-1]
        for line in TERMINAL_CODES.sub("", text).rstrip("\n").split("\n")
    ]
    kept = [
        line
        if len(line) <= OUTPUT_LINE_CHARS
        else f"{line[:OUTPUT_LINE_CHARS]}… [{len(line) - OUTPUT_LINE_CHARS} characters cut]"
        for line in lines[-OUTPUT_TAIL_LINES:]
    ]
    return "\n".join(kept)[-OUTPUT_TAIL_CHARS:]
