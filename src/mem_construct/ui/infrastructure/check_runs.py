"""Run a confirmed record check for the web UI."""

import subprocess
from pathlib import Path
from typing import Any


# A check that runs longer than this stops, and the record stays as it was.
CHECK_TIMEOUT_SECONDS = 900
# The UI shows the end of the check output, where a test runner puts its summary.
CHECK_OUTPUT_MAX_CHARS = 20_000
# A confirmation is good for one run, within this time.


def tail(output: bytes | str | None) -> str:
    if output is None:
        return ""
    text = output.decode(errors="replace") if isinstance(output, bytes) else output
    if len(text) <= CHECK_OUTPUT_MAX_CHARS:
        return text
    return "[earlier output omitted]\n" + text[-CHECK_OUTPUT_MAX_CHARS:]


def run_command(
    command: list[str], root: Path, *, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """Run a confirmed check without a shell. Return its exit code and its output."""
    try:
        done = subprocess.run(
            command,
            cwd=root,
            env=env,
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
