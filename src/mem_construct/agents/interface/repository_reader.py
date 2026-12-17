"""Let the judge search and read one commit over the stdio MCP transport."""

from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from mem_construct.agents.infrastructure.judge import REPOSITORY_SERVER
from mem_construct.agents.infrastructure.repository_evidence import (
    read_commit_file,
    search_commit,
)
from mem_construct.workspace.infrastructure.project import git


def serve_repository(root: Path, commit: str) -> None:
    """Serve the files of the commit only. No tool changes a file or runs a command."""
    # A branch name could move during the review, so the reader keeps the commit ID.
    commit = git(root, "rev-parse", "--verify", commit + "^{commit}")
    server = FastMCP(REPOSITORY_SERVER)
    read = ToolAnnotations(readOnlyHint=True)

    @server.tool(structured_output=False, annotations=read)
    def search(text: str) -> str:
        """Find lines that contain the exact text, ignoring case. The answer gives the path and line number of each match."""
        return search_commit(root, commit, text)

    @server.tool(structured_output=False, annotations=read)
    def read_file(path: str, first_line: int = 1) -> str:
        """Read up to 200 numbered lines of a file. Use a path from search and the first line to show."""
        return read_commit_file(root, commit, path, first_line)

    server.run(transport="stdio")
