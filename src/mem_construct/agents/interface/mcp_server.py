"""Serve the memory tools to an agent over the stdio MCP transport."""

import sys

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from mem_construct.agents.interface.hooks import (
    RULE_USE,
    alias_request,
    compact_json,
    has_rule,
)
from mem_construct.agents.infrastructure.install_common import SERVER
from mem_construct.workspace.infrastructure.settings import (
    apply_settings,
    domain_proposals_setting,
)
from mem_construct.memory.application.store import Store


def serve(project: str) -> None:
    server = FastMCP(SERVER)
    apply_settings(project)

    try:
        ask_aliases = domain_proposals_setting()
    except ValueError as exc:
        # Recall, submit, and inspect still work. The hook reports the same error.
        print(
            f"Project memory: {exc} The server has no propose_aliases tool.",
            file=sys.stderr,
        )
        ask_aliases = False

    @server.tool(structured_output=False)
    def recall(task: str, query: str, stuck: bool = False) -> str:
        """Recall verified records for the task ID from the prompt hook. Include the latest failure when stuck."""
        store = Store(project)
        result = store.recall(task, query, stuck=stuck)
        guidance = [RULE_USE] if has_rule(result) else []
        # A recall with the issue text can still name no domain. Its words can then
        # become aliases, which the user reviews.
        if (
            ask_aliases
            and store.nodes
            and store.task_labels(task)["scopes"] == ["unknown"]
        ):
            guidance.append(alias_request(task, store.nodes, "query"))
        if guidance:
            result["guidance"] = " ".join(guidance)
        return compact_json(result)

    @server.tool(
        structured_output=False,
        annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False),
    )
    def submit(
        task: str,
        text: str,
        evidence: str,
        scopes: list[str] | None = None,
        kind: str = "fact",
        example: str | None = None,
        check: list[str] | None = None,
    ) -> str:
        """Save a candidate and its evidence in the local project store. For a business rule, use kind=rule and propose one concrete input and expected result. If a test proves the claim, give its command as an argument list in check. The user reads it before it runs."""
        return compact_json(
            Store(project).submit(task, text, evidence, scopes, kind, example, check)
        )

    @server.tool(structured_output=False)
    def update_task_summary(
        task: str,
        title: str,
        goal: str,
        current_state: str,
        decisions: list[str],
        changes: list[str],
        validation: list[str],
        remaining: list[str],
        covered_turn: str | None = None,
    ) -> str:
        """Replace the overall task summary after a milestone or changed scope. Supply every list, including empty lists. Include the last covered chat turn when known. Summaries are unverified task context, not reusable memory records."""
        return compact_json(
            Store(project).update_task_summary(
                task,
                {
                    "title": title,
                    "goal": goal,
                    "current_state": current_state,
                    "decisions": decisions,
                    "changes": changes,
                    "validation": validation,
                    "remaining": remaining,
                },
                covered_turn,
            )
        )

    @server.tool(structured_output=False)
    def get_task_summary(task: str) -> str:
        """Read the latest overall summary for the task. Treat it as unverified context and check its remaining work."""
        return compact_json(Store(project).task_summary(task))

    @server.tool(structured_output=False)
    def record_milestone(task: str, title: str, evidence: str, status: str) -> str:
        """Record one milestone as passed, partial, or blocked. Give concrete evidence. Milestones do not confirm task success or train recall."""
        return compact_json(
            Store(project).record_milestone(task, title, evidence, status)
        )

    @server.tool(structured_output=False)
    def inspect(memory: int) -> str:
        """Read a record and its verification evidence from this project."""
        return compact_json(Store(project).inspect(memory))

    if ask_aliases:

        @server.tool(
            structured_output=False,
            annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False),
        )
        def propose_aliases(task: str, domain: str, aliases: list[str]) -> str:
            """Save proposed catalog aliases in the local project store. The user reviews them."""
            return compact_json(Store(project).propose_aliases(task, domain, aliases))

    server.run(transport="stdio")
