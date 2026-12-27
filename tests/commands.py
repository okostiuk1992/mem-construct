"""Run memc commands and MCP calls in the test process, without the start of an interpreter.

A command goes through `main`, so its arguments, stdin, output and exit status are the
ones of a real run. Use a subprocess only in a test of the process itself: a signal,
a terminal, an installed command or the stdio transport.
"""

import asyncio
import io
import os
import subprocess
import sys
import traceback
import warnings
from collections.abc import Iterable, Mapping
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from mem_construct import cli


def run_cli(
    *args: str,
    stdin: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one memc command, and return its exit status and output."""
    argv = [cli.__file__, *args]
    out, err = (io.TextIOWrapper(io.BytesIO(), "utf-8") for _ in range(2))
    code = 0
    with (
        patch.dict(os.environ, os.environ.copy() if env is None else env, clear=True),
        patch.object(sys, "argv", argv),
        patch.object(sys, "stdin", io.StringIO(stdin or "")),
        chdir(cwd or Path.cwd()),
        redirect_stdout(out),
        redirect_stderr(err),
        warnings.catch_warnings(),
    ):
        # unittest shows this warning. The interpreter of a command hides it.
        warnings.simplefilter("ignore", ResourceWarning)
        try:
            cli.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        except Exception:
            # An interpreter prints the traceback of an uncaught error and returns 1.
            traceback.print_exc()
            code = 1
    for stream in (out, err):
        stream.seek(0)
    return subprocess.CompletedProcess(argv, code, out.read(), err.read())


def mcp_calls(
    project: Path, env: Mapping[str, str], calls: Iterable[tuple[str, dict[str, Any]]]
) -> list[tuple[bool, str]]:
    """Call tools of the MCP server of a project. Return (is_error, text) for each call."""
    servers: list[FastMCP] = []

    async def exercise() -> list[tuple[bool, str]]:
        async with create_connected_server_and_client_session(servers[0]) as client:
            replies = []
            for name, args in calls:
                reply = await client.call_tool(name, args)
                replies.append((reply.isError, reply.content[0].text))
            return replies

    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(sys, "argv", [cli.__file__, "--project", str(project), "mcp"]),
        patch.object(FastMCP, "run", lambda server, transport: servers.append(server)),
    ):
        cli.main()
        return asyncio.run(exercise())
