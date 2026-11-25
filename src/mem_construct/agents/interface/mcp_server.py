"""Serve the memory tools to an agent over the stdio MCP transport."""

import sys

from mcp.server.fastmcp import FastMCP

from mem_construct.agents.interface.hooks import RULE_USE, compact_json, has_rule
from mem_construct.agents.infrastructure.install import SERVER
from mem_construct.workspace.infrastructure.settings import (
    apply_settings,
    domain_proposals_setting,
)
from mem_construct.memory.application.store import Store


def serve(project: str) -> None:
    server = FastMCP(SERVER)
    apply_settings(project)

    @server.tool(structured_output=False)
    def recall(task: str, query: str, stuck: bool = False) -> str:
        """Recall verified records for the task ID from the prompt hook. Include the latest failure when stuck."""
        result = Store(project).recall(task, query, stuck=stuck)
        if has_rule(result):
            result["guidance"] = RULE_USE
        return compact_json(result)

    @server.tool(structured_output=False)
    def submit(
        task: str,
        text: str,
        evidence: str,
        scopes: list[str] | None = None,
        kind: str = "fact",
        example: str | None = None,
        check: list[str] | None = None,
    ) -> str:
        """Submit a candidate with evidence. For a business rule, use kind=rule and propose one concrete input and expected result. If a test proves the claim, give its command as an argument list in check. The user reads it before it runs."""
        return compact_json(
            Store(project).submit(task, text, evidence, scopes, kind, example, check)
        )

    @server.tool(structured_output=False)
    def inspect(memory: int) -> str:
        """Read a record and its verification evidence from this project."""
        return compact_json(Store(project).inspect(memory))

    try:
        ask_aliases = domain_proposals_setting()
    except ValueError as exc:
        # Recall, submit, and inspect still work. The hook reports the same error.
        print(
            f"Project memory: {exc} The server has no propose_aliases tool.",
            file=sys.stderr,
        )
        ask_aliases = False
    if ask_aliases:

        @server.tool(structured_output=False)
        def propose_aliases(task: str, domain: str, aliases: list[str]) -> str:
            """Propose phrases from the prompt that name a catalog domain. The user reviews them."""
            return compact_json(Store(project).propose_aliases(task, domain, aliases))

    server.run(transport="stdio")
