"""Run the mem-construct command line: the local CLI and the entry of the hooks and the MCP server.

Each command has one handler. A handler parses its arguments, calls the store or an
adapter, and returns the result to print.
"""

import argparse
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Any, NamedTuple
from pathlib import Path

from mem_construct.agents.application.summarize_task import draft_summary
from mem_construct.agents.application.suggest_task_domains import (
    review_domain_health,
    domain_usage,
    preview_priorities,
    replay_tasks,
)
from mem_construct.classification.domain.catalog import (
    automatic_scopes,
    catalog_overlaps,
    classify,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_coverage,
    catalog_text,
    catalog_write_lock,
    draft_catalog,
    format_catalog,
    shared_modules,
)
from mem_construct.embedding.infrastructure.embedder import EMBEDDER, EMBEDDER_REV
from mem_construct.embedding.infrastructure.worker import worker
from mem_construct.agents.interface.hooks import answer_hook
from mem_construct.agents.infrastructure.install_common import AGENTS
from mem_construct.agents.infrastructure.skills import (
    NAMES,
    manage_skills,
    skill_directory,
    skill_warnings,
)
from mem_construct.agents.infrastructure.install import (
    COMMAND_NAMES,
    agent_paths,
    catalog_warnings,
    ci_fast_path_warnings,
    cli_command,
    command_state,
    install_repository,
    check_installation,
    codex_worktree_warnings,
    not_ignored,
    profile_problems,
    worktrees,
)
from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import (
    has_tracked_changes,
    git,
    host_specific_executable,
    record_project,
    state_root,
    store_exists,
    store_folder,
)
from mem_construct.memory.domain.records import (
    VERIFIABLE_STATUSES,
    is_check_out_of_date,
)
from mem_construct.memory.application.checks import (
    approve_checked_candidates,
    run_check,
)
from mem_construct.memory.infrastructure.check_process import run_saved_check
from mem_construct.memory.interface.exchange import format_record, parse_exchange
from mem_construct.memory.domain.sharing import encode_changes
from mem_construct.memory.infrastructure.team_git import (
    publish_catalog_pr,
    remote_file_snapshot,
    snapshot,
)
from mem_construct.memory.interface.team import send_export, team_file
from mem_construct.memory.application.catalog_sample import (
    DOMAIN_HEALTH_WINDOWS,
    RECENT_TASKS,
    catalog_sample,
    used_domains,
    catalog_scope_problems,
    sample_fingerprint,
)
from mem_construct.memory.interface.review import (
    reminder,
    review,
    visible,
)
from mem_construct.workspace.infrastructure.settings import (
    FIXED_SETTINGS,
    JUDGE_PROVIDERS,
    PROFILE_SETTINGS,
    PROFILES,
    SETTINGS_FILE,
    apply_settings,
    catalog_formatter_setting,
    catalog_setting,
    judge_agent_setting,
    read_defaults,
    read_settings,
    retired_setting_warnings,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_records import ProposedReplacement

# A hook reports these failures and skips recall. It never fails the prompt.
HOOK_ERRORS = (
    ValueError,
    OSError,
    KeyError,
    sqlite3.Error,
    subprocess.SubprocessError,
    RuntimeError,
)
# The Git reminder hooks report these failures. They never fail the Git operation.
REMINDER_ERRORS = (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError)
# The summaries in memc --help of the commands that do not set their own.
COMMAND_HELP = {
    "mcp": "Run the MCP server. Agents start it.",
    "trace": "Show the event history of the store.",
    "doctor": "Check the store, the settings and the agent setup.",
    "list": "List the memories of this project.",
    "stats": "Count the tasks that received each memory.",
    "report": "Summarize tasks, lookups, reviews and alias proposals.",
    "install": "Install the hooks and the MCP server of an agent.",
    "uninstall": "Remove the hooks and the MCP server of an agent.",
    "aliases": "Review and promote the aliases of catalog domains.",
    "catalog-check": "Check the domain catalog and label sample prompts.",
    "catalog-draft": "Draft a domain catalog from the tracked source files.",
    "recheck": "Run saved checks again.",
    "ui": "Open the local web UI.",
    "worker": "Serve embeddings for vector search.",
    "download-model": "Download the pinned embedding model.",
    "repository-reader": "Serve committed files to the judge. MemConstruct starts it.",
    "hook": "Answer an agent hook. Agents start it.",
    "start": "Start a task and get its first memories.",
    "recall": "Search the verified memories for a task.",
    "submit": "Propose a memory for review.",
    "source-lines": "Show or replace the source lines of a memory.",
    "remind": "Print the work that waits. The Git hooks run it.",
    "review": "Review the candidates one by one.",
    "verify": "Confirm a memory with your own proof.",
    "inspect": "Show a memory with its evidence, checks and proof.",
    "forget": "Remove a memory from recall. Its history stays.",
    "restore": "Restore a forgotten or superseded memory.",
    "pin": "Give a memory priority in Agent Sessions suggestions.",
    "unpin": "Remove that priority.",
    "scope": "Change the domains of a memory.",
    "check": "Confirm a memory with a passing test command.",
    "task-summary": "Show or replace a task summary.",
    "summary-draft": "Ask the judge for a task summary.",
    "auto-approve": "Run the allowed checks of a task. The stop hook runs it.",
    "milestone": "Record an intermediate assessment of a task.",
}
EDIT_OPERATIONS = ("verify", "forget", "restore", "pin", "unpin", "scope")


class ShowVersion(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        # Keep package metadata out of the prompt hook's startup path.
        from importlib.metadata import PackageNotFoundError, version

        try:
            installed = version("mem-construct")
        except PackageNotFoundError:
            parser.exit(1, "Cannot find the installed mem-construct version.\n")
        print(f"{parser.prog} {installed}")
        parser.exit()


def add_source_line_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--line",
        nargs=2,
        action="append",
        metavar=("PATH", "TEXT"),
        help="A whole line that the claim depends on, and its file from the repository "
        "root. Repeat the option for up to 5 lines.",
    )


def build_parser() -> argparse.ArgumentParser:
    # The usage line names the command that ran. The hooks run the module.
    called = Path(sys.argv[0]).name
    parser = argparse.ArgumentParser(
        prog=called if called in COMMAND_NAMES else "mem-construct"
    )
    parser.add_argument(
        "--version", action=ShowVersion, nargs=0, help="Show the installed version."
    )
    parser.add_argument("--project", default=".")
    sub = parser.add_subparsers(dest="op", required=True, metavar="COMMAND")

    def add_command(name: str, **options: Any) -> argparse.ArgumentParser:
        if name in COMMAND_HELP:
            options["help"] = COMMAND_HELP[name]
        return sub.add_parser(name, **options)

    skills = add_command("skills", help="Manage bundled skills in this worktree.")
    actions = skills.add_subparsers(dest="action", required=True)
    for action in ("list", "install", "update", "remove"):
        command = actions.add_parser(action)
        command.add_argument("--agent", choices=AGENTS, default="codex")
        command.set_defaults(name=None)
        if action == "install":
            selection = command.add_mutually_exclusive_group(required=True)
            selection.add_argument("--all", action="store_true")
            selection.add_argument("name", nargs="?", choices=NAMES)
        elif action == "remove":
            command.add_argument("name", choices=NAMES)

    init = add_command("init", help="Prepare local memory for a Git repository.")
    mode = init.add_mutually_exclusive_group()
    mode.add_argument(
        "--interactive",
        action="store_true",
        default=None,
        help="Run the setup wizard. This is the default in a terminal without --agent.",
    )
    mode.add_argument(
        "--non-interactive",
        dest="interactive",
        action="store_false",
        help="Skip the wizard and print JSON.",
    )
    init.add_argument(
        "--agent",
        choices=AGENTS,
        help="Also configure this agent in the current worktree. Skip Git reminder hooks.",
    )

    add_command(
        "demo",
        help="Try verified memory in a temporary Git repository.",
        description="Check a sample fact and recall it in a second task. The demo removes its temporary project and store on exit.",
    )

    for op in ("mcp", "trace", "doctor", "list", "stats"):
        add_command(op)

    add_command(
        "report",
        description="Summarize tasks, lookups, reviews, and alias proposals of this store.",
    )

    for op in ("install", "uninstall"):
        p = add_command(
            op,
            description="Install or remove the hooks and the MCP server of Codex, "
            "Claude Code, or Antigravity.",
        )
        p.add_argument(
            "--all-worktrees",
            action="store_true",
            help="Use every worktree of the repository. They share one store.",
        )
        p.add_argument(
            "--link-command",
            action="store_true",
            help="Add or remove the links ~/.local/bin/mem-construct and "
            "~/.local/bin/memc to this command.",
        )
        p.add_argument(
            "--git-hooks",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Add or remove the post-merge, post-checkout, and pre-push reminder "
            "hooks. On by default. Use --no-git-hooks to skip them.",
        )
        p.add_argument(
            "--agent",
            choices=("all", *AGENTS),
            # Removal touches only the entries that install owns, so it covers all agents.
            default="codex" if op == "install" else "all",
            help="Use the files of this agent, or of all agents. Install uses "
            "codex, and uninstall uses all, by default.",
        )
        if op == "install":
            p.add_argument(
                "--profile",
                choices=PROFILES,
                help="Write these settings for every worktree of the repository.",
            )
            p.add_argument(
                "--no-git-exclude",
                action="store_true",
                help="Do not add the agent files to the exclude file of the repository.",
            )
            which = p.add_mutually_exclusive_group()
            which.add_argument(
                "--catalog",
                help="Save this domain catalog path in the settings. Needs --profile.",
            )
            which.add_argument(
                "--no-catalog",
                action="store_true",
                help="Remove the saved catalog path from the settings. Needs --profile.",
            )

            formatter = p.add_mutually_exclusive_group()
            formatter.add_argument(
                "--catalog-formatter",
                help="Save a catalog formatter command. Needs --profile.",
            )
            formatter.add_argument(
                "--no-catalog-formatter",
                action="store_const",
                const="",
                dest="catalog_formatter",
                help="Remove the saved catalog formatter. Needs --profile.",
            )

    p = add_command(
        "aliases",
        description="Review the aliases that agents proposed for catalog domains. "
        "withdraw takes back an accepted alias that is not in the catalog file.",
    )
    p.add_argument(
        "action",
        choices=("list", "accept", "reject", "local", "withdraw", "promote"),
    )
    p.add_argument("proposals", type=int, nargs="*")
    p.add_argument(
        "--all",
        action="store_true",
        help="Promote all local accepted aliases not yet in the catalog file.",
    )
    p.add_argument(
        "--pr",
        action="store_true",
        help="Publish promoted aliases to a draft pull request without changing the working tree.",
    )
    p.add_argument(
        "--branch",
        help="Branch name starting with memc/aliases- for aliases promote --pr.",
    )

    p = add_command(
        "catalog-check",
        description="Check the catalog in effect: overlapping aliases, modules without "
        "a domain, broad and crowded domains, and the domains of given prompts and of "
        "recent task prompts.",
    )
    p.add_argument("--prompt", action="append", default=[], help="A prompt to label.")
    p.add_argument(
        "--recent",
        type=int,
        default=RECENT_TASKS,
        help="The number of recent tasks to label.",
    )
    p.add_argument(
        "--fix-scopes",
        action="store_true",
        help="Strip background scopes from records that also have a foreground domain.",
    )

    p = add_command(
        "domain-health",
        allow_abbrev=False,
        help="Review domain activity and preview priority changes.",
        description="Show local domain activity as JSON. Only --analyze calls the configured judge.",
    )
    p.add_argument(
        "--recent", type=int, choices=DOMAIN_HEALTH_WINDOWS, default=RECENT_TASKS
    )
    p.add_argument(
        "--analyze",
        choices=JUDGE_PROVIDERS,
        help="Send catalog details and aggregate counts to this configured judge.",
    )
    for priority in ("background", "foreground"):
        p.add_argument(
            f"--{priority}",
            action="append",
            default=[],
            metavar="ID",
            help=f"Preview {priority} priority for a domain. Repeat for more domains.",
        )
    p.add_argument(
        "--apply",
        metavar="TOKEN",
        help="Save the approved priorities. Repeat the preview arguments with its token.",
    )

    p = add_command(
        "catalog-draft",
        description="Draft a domain catalog from the tracked source files.",
    )
    p.add_argument(
        "--write",
        action="store_true",
        help="Write the draft to the configured catalog path.",
    )

    p = add_command(
        "recheck",
        description="Run the stored verification command of active records again.",
    )
    p.add_argument("memory", type=int, nargs="*")
    p.add_argument(
        "--stale",
        action="store_true",
        help="Run only saved checks flagged as stale.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="List checks and deduplicated commands without running them.",
    )

    p = add_command(
        "ui",
        description="Start a local web UI to manage the stores of the repositories "
        "on this machine.",
    )
    p.add_argument(
        "--port", type=int, default=0, help="Use this port. Port 0 selects a free port."
    )
    p.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the address, and do not open a browser.",
    )
    p.add_argument(
        "--benchmark-report",
        type=Path,
        help="Link this memory-harness report, for example runs/report/index.html.",
    )
    p.add_argument(
        "--stop-with-stdin",
        action="store_true",
        help="Stop when standard input closes. Use it with a pipe from a parent "
        "process, which keeps the pipe open while it runs. The server then stops "
        "with the parent, also after a crash. The page opens on the project list.",
    )

    add_command(
        "worker", description="Serve embeddings of the pinned embedder for the store."
    )

    add_command(
        "download-model",
        description="Put the pinned embedder in the local Hugging Face cache.",
    )

    p = add_command(
        "repository-reader",
        description="Serve the files of one commit to the judge. MemConstruct starts it.",
    )
    p.add_argument("root", type=Path)
    p.add_argument("commit")

    for op in ("hook", "start"):
        p = add_command(op)
        if op == "hook":
            p.add_argument("--host", choices=AGENTS, default="codex")
        if op == "start":
            p.add_argument("task")
            p.add_argument("prompt")
            p.add_argument("--scope", action="append")

    p = add_command("recall")
    p.add_argument("task")
    p.add_argument("query")
    p.add_argument("--stuck", action="store_true")

    p = add_command(
        "export-jsonl", help="Print selected active memories as JSON Lines."
    )
    p.add_argument("memory", type=int, nargs="*")
    p.add_argument(
        "--since-last",
        action="store_true",
        help="Export pending revisions and retractions.",
    )
    p.add_argument(
        "--v2",
        action="store_true",
        help="Include revision history for selected memories.",
    )
    p.add_argument("--redact", action="store_true")
    p.add_argument("--out", type=Path)

    p = add_command(
        "import-jsonl", help="Import shared memories as candidates for local review."
    )
    p.add_argument("file", type=Path)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without importing memories.",
    )

    sync = add_command(
        "sync", help="Exchange team memories through origin's default branch."
    ).add_subparsers(dest="direction", required=True)
    pull = sync.add_parser("pull")
    pull.add_argument("--dry-run", action="store_true")
    push = sync.add_parser("push")
    push.add_argument("memory", type=int, nargs="*")
    push.add_argument("--branch")
    push.add_argument(
        "--direct",
        action="store_true",
        help="Push directly to origin's default branch without a draft pull request.",
    )
    push.add_argument("--redact", action="store_true")

    p = add_command("skip-memory", help="Record why a task needs no new memory.")
    p.add_argument("task")
    p.add_argument("reason")

    p = add_command("submit")
    for name in ("task", "text", "evidence"):
        p.add_argument(name)
    p.add_argument("--scope", action="append")
    p.add_argument("--kind", default="fact")
    p.add_argument("--example")
    p.add_argument(
        "--applies-when", help="Give the condition that makes the claim apply."
    )
    p.add_argument("--exceptions", help="List supported exceptions to the claim.")
    p.add_argument("--rationale", help="Explain the reason that the evidence supports.")
    p.add_argument(
        "--check-command",
        help="A test command that proves the claim. The user reviews it before it runs, unless automatic approval allows the command.",
    )
    p.add_argument(
        "--replaces",
        nargs=2,
        action="append",
        metavar=("ID", "REASON"),
        help="A memory that this claim replaces, and why it is out of date. The approval "
        "of the new memory retires it.",
    )
    add_source_line_option(p)

    p = add_command(
        "source-lines",
        description="Replace the source lines that a memory depends on. Without --line, "
        "print them with their state. The claim and its verification stay unchanged.",
    )
    p.add_argument("memory", type=int)
    add_source_line_option(p)

    add_command(
        "remind",
        description="Print one line about the candidates, aliases, catalog work, source "
        "reviews, and team changes that wait for you. The Git reminder hooks run it.",
    )

    add_command(
        "review",
        description="Review candidate records one by one. Run their proposed checks, "
        "accept them with a proof, or reject them.",
    )

    for op in ("verify", "inspect", "forget", "restore", "pin", "unpin", "scope"):
        p = add_command(op)
        p.add_argument("memory", type=int)
        if op == "verify":
            p.add_argument("proof")
            p.add_argument("--replaces", type=int)
            p.add_argument(
                "--example",
                help="Confirm this input and expected result with the supplied evidence.",
            )
        if op == "scope":
            p.add_argument("scopes", nargs="+")

    p = add_command(
        "check",
        description="Run a claim-specific acceptance check selected by the operator.",
    )
    p.add_argument("memory", type=int)
    p.add_argument(
        "--example",
        help="Supply the example covered by this check.",
    )
    p.add_argument("command", nargs=argparse.REMAINDER)

    p = add_command(
        "task-summary",
        description="Read or replace the overall task summary. Omitted lists become empty.",
    )
    p.add_argument("task")
    p.add_argument("--title")
    p.add_argument("--goal")
    p.add_argument("--current-state")
    for field in ("decision", "change", "validation", "remaining"):
        p.add_argument("--" + field, action="append", default=[])
    p.add_argument("--covered-turn")

    p = add_command(
        "summary-draft",
        description="Generate a task summary draft with the judge agent. It receives the task "
        "evidence and transcripts. The result becomes the task summary. Undo it on the Tasks page.",
    )
    p.add_argument("task")
    p.add_argument("--run", type=float, help=argparse.SUPPRESS)

    p = add_command(
        "auto-approve",
        description="Run the allowed checks of a task on committed files, and approve the "
        "candidates that need no decision. The stop hook runs this command. Standard test "
        "commands are allowed by default. Change the list under To review in memc ui.",
    )
    p.add_argument("task")

    p = add_command(
        "milestone",
        description="Record an intermediate assessment. It does not create a memory.",
    )
    p.add_argument("task")
    p.add_argument("title")
    p.add_argument("status", choices=("passed", "partial", "blocked"))
    p.add_argument("evidence")

    return parser


@dataclass
class StoreCommand:
    """The input of a command that opens the store of the repository."""

    args: argparse.Namespace
    parser: argparse.ArgumentParser
    store: Store
    # The repository settings that this process put into the environment.
    applied: dict[str, str]
    # Why the settings file did not load. Only doctor runs with a bad file.
    settings_error: str | None


def run_worker(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    worker()


def run_download_model(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # The embeddings extra provides huggingface_hub through transformers.
    from huggingface_hub import snapshot_download

    # The worker runs offline and loads the embedder from the Hugging Face cache.
    snapshot_download(
        EMBEDDER,
        revision=EMBEDDER_REV,
        allow_patterns=["*.json", "*.safetensors", "*.txt"],
    )


def run_hook(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    try:
        request = json.load(sys.stdin)
        reply = answer_hook(request, host=a.host)
    except HOOK_ERRORS as exc:
        print(f"Project memory skipped recall: {exc}", file=sys.stderr)
        return
    # Antigravity reads an empty object as no reply.
    if reply is not None:
        print(json.dumps(reply))


def run_mcp(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # The hooks run this module for each prompt. Only the mcp command loads the MCP SDK.
    from mem_construct.agents.interface.mcp_server import serve

    serve(a.project)


def run_repository_reader(
    a: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    # The hooks run this module for each prompt. Only this command loads the MCP SDK.
    from mem_construct.agents.interface.repository_reader import serve_repository

    serve_repository(a.root, a.commit)


def run_remind(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # A hook must be fast and must never fail the Git operation.
    try:
        if not store_exists(a.project):
            # No store for this repository and state folder. Create nothing.
            return
        apply_settings(a.project)
        line = reminder(Store(a.project, vectors=False))
    except REMINDER_ERRORS as exc:
        print(f"mem-construct: no reminder: {exc}", file=sys.stderr)
        return
    if line:
        print(line)


def run_ui(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # The hooks run this module for each prompt. The HTTP server modules add about
    # 25 ms to that start, so only the ui command imports them.
    from mem_construct.ui.interface.server import serve

    # The UI opens each store with the settings of its own repository.
    if not 0 <= a.port <= 65535:
        parser.error("Give a port from 0 to 65535.")
    report = a.benchmark_report
    if report is not None and not report.expanduser().is_file():
        parser.error(f"The benchmark report {report} does not exist.")
    if a.stop_with_stdin and os.isatty(0):
        parser.error("Use --stop-with-stdin with a pipe from a parent process.")
    # A parent process, such as the menu bar app, starts the UI for all projects. It skips
    # the Git call, which could hang before the server watches stdin.
    folder = None
    if not a.stop_with_stdin:
        try:
            folder = store_folder(a.project)
        except (OSError, subprocess.CalledProcessError):
            pass
    # Outside a repository with a store, the UI opens on the project list.
    digest = folder.name if folder and folder.is_dir() else None

    status = serve(
        state_root(),
        port=a.port,
        open_browser=not a.no_browser,
        benchmark_report=report.expanduser().resolve() if report else None,
        digest=digest,
        stop_with_stdin=a.stop_with_stdin,
    )
    if status:
        sys.exit(status)


def run_catalog_draft(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    root = Path(git(a.project, "rev-parse", "--show-toplevel"))
    try:
        apply_settings(a.project)
        path = root / catalog_setting()
        old = catalog_text(path) if a.write else None
        text = json.dumps(draft_catalog(root), indent=2, ensure_ascii=False) + "\n"
        text = format_catalog(root, path, text, catalog_formatter_setting())
        if a.write:
            with catalog_write_lock(store_folder(a.project)):
                if catalog_text(path) != old:
                    raise ValueError(
                        f"The catalog {path} changed during formatting. Retry the draft."
                    )
                atomic(path.resolve(), text)
        else:
            print(text, end="")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"mem-construct catalog-draft: {exc}\n")


def run_skills(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    try:
        root = Path(git(a.project, "rev-parse", "--show-toplevel"))
        print(json.dumps(manage_skills(root, a.agent, a.action, a.name)))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"memc skills: {exc}\n")


def run_init(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Prepare a local store and optionally connect one agent."""
    interactive = a.interactive
    if interactive is None:
        interactive = not a.agent and sys.stdin.isatty() and sys.stdout.isatty()
    agent = a.agent
    try:
        apply_settings(a.project)
        if interactive:
            # Load the terminal prompts only for guided setup.
            from mem_construct.agents.interface.onboarding import (
                AGENT_NAMES,
                choose_agent,
                explain_automatic_approval,
                explain_push_drafts,
                first_memory,
            )

            root = Path(git(a.project, "rev-parse", "--show-toplevel"))
            if agent:
                print(f"1. Connect {AGENT_NAMES[agent]} in {visible(str(root))}.")
                explain_automatic_approval()
                explain_push_drafts()
            else:
                agent = choose_agent(root)
        with closing(Store(a.project)) as store:
            result: dict[str, object] = {
                "root": str(store.root),
                "store": str(store.folder),
                "next": "Run memc ui to open the local dashboard.",
            }
            if agent:
                result.update(
                    install_repository(store.root, agents=(agent,), git_hooks=False)
                )
                result["next"] = (
                    "Restart your agent and review its project trust settings."
                )
            else:
                record_project(store.root, store.folder)
            if interactive:
                print("\nLocal project memory is ready.")
                if agent:
                    print(f"Connected {AGENT_NAMES[agent]}. {result['next']}")
                    warnings = result.get("warnings")
                    if isinstance(warnings, list):
                        for warning in warnings:
                            print(visible(str(warning)))
                    if "not_ignored" in result:
                        print("Keep these local files out of commits.")
                        print(json.dumps(result["not_ignored"]))
                first_memory(store)
                if agent:
                    folder = skill_directory(agent)
                    print(
                        f"\n4. Install six bundled skills in {folder} for this worktree."
                    )
                    print("Git can track these files. You can also install them later.")
                    try:
                        answer = input("Install all six skills? [y/N] > ")
                    except EOFError:
                        answer = ""
                    if answer.strip().lower() in ("y", "yes"):
                        try:
                            installed = manage_skills(root, agent, "install", None)
                        except (OSError, ValueError) as exc:
                            print(
                                f"Setup is complete. Skill installation stopped. {exc}"
                            )
                        else:
                            print(json.dumps(installed))
                print("Run memc ui to open the local dashboard.")
                return
    except (EOFError, KeyboardInterrupt):
        parser.exit(130, "\nSetup stopped. Completed steps remain saved.\n")
    except subprocess.CalledProcessError as exc:
        parser.exit(1, f"memc init: Check the Git repository at {a.project}. {exc}\n")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"memc init: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


def run_demo(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # Keep demo dependencies out of the prompt hook startup path.
    from mem_construct.memory.interface.demo import demo

    try:
        demo()
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(1, f"memc demo: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "\nDemo stopped.\n")


def run_install(a: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # The installer needs no store, so it can repair settings that stop a store from opening.
    profile = getattr(a, "profile", None)
    catalog_path = getattr(a, "catalog", None)
    drop_catalog = getattr(a, "no_catalog", False)
    catalog_formatter = getattr(a, "catalog_formatter", None)
    if (catalog_path or drop_catalog) and not profile:
        parser.error("--catalog and --no-catalog need --profile.")
    if catalog_formatter is not None and not profile:
        parser.error("--catalog-formatter and --no-catalog-formatter need --profile.")

    try:
        result = install_repository(
            a.project,
            remove=a.op == "uninstall",
            every_worktree=a.all_worktrees,
            profile=profile,
            catalog_path=catalog_path,
            catalog_formatter=catalog_formatter,
            drop_catalog=drop_catalog,
            agents=AGENTS if a.agent == "all" else (a.agent,),
            git_exclude=not getattr(a, "no_git_exclude", False),
            link_command=a.link_command,
            git_hooks=a.git_hooks,
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"mem-construct {a.op}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False))


# These commands open no store, or open it in their own way.
DIRECT_COMMANDS: dict[
    str, Callable[[argparse.Namespace, argparse.ArgumentParser], None]
] = {
    "skills": run_skills,
    "init": run_init,
    "demo": run_demo,
    "worker": run_worker,
    "download-model": run_download_model,
    "hook": run_hook,
    "mcp": run_mcp,
    "repository-reader": run_repository_reader,
    "remind": run_remind,
    "ui": run_ui,
    "catalog-draft": run_catalog_draft,
    "install": run_install,
    "uninstall": run_install,
}


def run_start(c: StoreCommand) -> object:
    a = c.args
    return c.store.start(a.task, a.prompt, scopes=a.scope)


def run_export_jsonl(c: StoreCommand) -> None:
    a = c.args
    try:
        if not a.memory and not a.since_last:
            raise ValueError("Select memories or use --since-last.")
        if a.since_last and a.memory:
            raise ValueError("Use --since-last without memory IDs.")
        if a.since_last or a.v2 or a.redact or a.out:
            items = c.store.prepare_export(a.memory or None, a.redact)
            data = encode_changes([item["change"] for item in items])
            if a.out:
                with a.out.open("x", encoding="utf-8") as target:
                    target.write(data)
            else:
                print(data, end="", flush=True)
            c.store.finish_export(items)
        else:
            for record in c.store.export_records(a.memory):
                print(format_record(record))
    except (OSError, ValueError, OverflowError) as exc:
        c.parser.error(str(exc))


def run_import_jsonl(c: StoreCommand) -> object:
    try:
        with c.args.file.open("rb") as source:
            exchange = parse_exchange(source)
        changes = exchange.changes
        if exchange.legacy:
            records = [item["record"] for item in changes if item["record"]]
            if c.args.dry_run:
                return c.store.preview_records(records)
            return c.store.import_records(records)
        plan = c.store.preview_team(changes)
        if c.args.dry_run:
            return plan
        return c.store.apply_team(changes, plan["token"], {})
    except (OSError, ValueError) as exc:
        c.parser.error(str(exc))


def run_sync(c: StoreCommand) -> object:
    a = c.args
    try:
        if a.direction == "push":
            items = c.store.prepare_export(a.memory or None, a.redact)
            return send_export(
                lambda: nullcontext(c.store),
                items,
                "direct" if a.direct else "pr",
                a.branch,
            )
        source = snapshot(c.store.root)
        changes = team_file(source["data"])
        plan = c.store.preview_team(changes)
        if a.dry_run:
            return {"commit": source["commit"], **plan}
        return c.store.apply_team(changes, plan["token"], {})
    except (OSError, ValueError) as exc:
        c.parser.error(str(exc))


def source_line_values(pairs: list[list[str]] | None) -> list[dict[str, str]]:
    return [{"path": path, "line": line} for path, line in pairs or []]


def run_skip_memory(c: StoreCommand) -> object:
    try:
        c.store.skip_memory(c.args.task, c.args.reason)
    except ValueError as exc:
        c.parser.error(str(exc))
    return {"task": c.args.task, "skipped": True}


def run_submit(c: StoreCommand) -> object:
    a = c.args
    try:
        check = shlex.split(a.check_command) if a.check_command else None
        return c.store.submit(
            a.task,
            a.text,
            a.evidence,
            a.scope,
            a.kind,
            a.example,
            check,
            applies_when=a.applies_when,
            exceptions=a.exceptions,
            rationale=a.rationale,
            source_lines=source_line_values(a.line),
            replaces=[
                {"memory": int(old), "reason": reason}
                for old, reason in a.replaces or []
            ],
        )
    except ValueError as exc:
        c.parser.error(str(exc))


def run_source_lines(c: StoreCommand) -> object:
    if c.args.line:
        return c.store.save_source_lines(c.args.memory, source_line_values(c.args.line))
    c.store.inspect(c.args.memory)
    return c.store.source_lines(c.args.memory)


def run_recall(c: StoreCommand) -> object:
    return c.store.recall(c.args.task, c.args.query, stuck=c.args.stuck)


def run_list(c: StoreCommand) -> object:
    return c.store.record_summaries()


def run_check_command(c: StoreCommand) -> object:
    a, store = c.args, c.store
    record = store.inspect(a.memory)
    cmd = a.command
    if cmd[:1] == ["--example"] and len(cmd) >= 3 and cmd[2] == "--":
        if a.example is not None:
            c.parser.error("Supply one verified example.")
        a.example, cmd = cmd[1], cmd[2:]
    cmd = cmd[1:] if cmd[:1] == ["--"] else cmd
    if not cmd or record["status"] not in VERIFIABLE_STATUSES:
        c.parser.error(
            "Select an eligible record and specify its verification command."
        )

    host_exec = host_specific_executable(cmd)
    if host_exec is not None:
        print(
            f"mem-construct check: {host_exec} points to a host version manager; "
            "prefer a PATH executable name.",
            file=sys.stderr,
        )
    replacements = store.read_replacements(a.memory)
    try:
        code, result = run_check(store, a.memory, cmd, a.example)
    except ValueError as exc:
        c.parser.exit(1, f"mem-construct check: {exc}\n")
    if code:
        raise SystemExit(code)
    report_open_replacements(replacements)
    return result


def echo_check_output(chunk: bytes) -> None:
    """Show check output at once. Stdout stays free for the JSON result."""
    sys.stderr.buffer.write(chunk)
    sys.stderr.buffer.flush()


UNSAVED_RECHECK = (
    "Results are not saved while tracked files have uncommitted changes or after "
    "the commit changes. Commit the changes and run the check again."
)


class RecheckOutcome(NamedTuple):
    exit_code: int
    output: str
    # Whether the command ran on the files of the commit.
    on_commit: bool


def run_recheck(c: StoreCommand) -> None:
    if c.args.stale and c.args.memory:
        c.parser.error("Use --stale without memory IDs.")
    # Read the commit before the selection. A later branch change then saves no result.
    head = c.store.head()
    checks = (
        c.store.stale_checks()
        if c.args.stale
        else checks_with_same_command(c.store, c.args.memory)
    )
    if c.args.dry_run:
        print(json.dumps(recheck_preview(checks, head), ensure_ascii=False))
        return

    versions = {
        check["memory"]: c.store.inspect(check["memory"])["record_version"]
        for check in checks
    }
    outcomes = recheck_outcomes(c.store, checks, head)
    result = []
    for check in checks:
        outcome = outcomes[tuple(check["command"])]
        # A result belongs to the commit that it names, so changed files give no saved result.
        saved = outcome.on_commit and c.store.record_recheck(
            check["memory"],
            check["command"],
            versions[check["memory"]],
            exit_code=outcome.exit_code,
            output=outcome.output,
            revision=head,
        )
        result.append(
            {
                "id": check["memory"],
                "command": shlex.join(check["command"]),
                "verified_revision": check["revision"],
                "current_revision": head,
                "passed": outcome.exit_code == 0,
                "outdated": is_check_out_of_date(check["command"], outcome.exit_code),
                "exit_code": outcome.exit_code,
                "saved": saved,
            }
        )

    print(json.dumps(result, ensure_ascii=False))
    # A failed recheck reports drift. The operator decides whether to forget or replace the record.
    if not all(r["passed"] for r in result):
        raise SystemExit(1)


def checks_with_same_command(store: Store, memories: list[int]) -> list[dict[str, Any]]:
    """Return the selected checks, then the others that one run of their commands covers."""
    checks = store.stored_checks(memories)
    if not memories:
        return checks
    commands = [check["command"] for check in checks]
    return checks + [
        check
        for check in store.stored_checks()
        if check["memory"] not in memories and check["command"] in commands
    ]


def recheck_preview(checks: list[dict[str, Any]], head: str) -> dict[str, object]:
    commands: dict[str, list[int]] = {}
    preview = []
    for check in checks:
        command = shlex.join(check["command"])
        commands.setdefault(command, []).append(check["memory"])
        preview.append(
            {
                "id": check["memory"],
                "command": command,
                "verified_revision": check["revision"],
            }
        )
    return {
        "dry_run": True,
        "current_revision": head,
        "checks": preview,
        "commands": [
            {"command": command, "memory_ids": ids} for command, ids in commands.items()
        ],
    }


def recheck_outcomes(
    store: Store, checks: list[dict[str, Any]], head: str
) -> dict[tuple[str, ...], RecheckOutcome]:
    """Run each distinct command once. A command can change the files that the next one reads."""

    def matches_commit() -> bool:
        return store.head() == head and not has_tracked_changes(store.root)

    outcomes: dict[tuple[str, ...], RecheckOutcome] = {}
    if not checks:
        return outcomes
    clean = matches_commit()
    if not clean:
        print(UNSAVED_RECHECK, file=sys.stderr)
    for command in dict.fromkeys(tuple(check["command"]) for check in checks):
        code, output = run_saved_check(list(command), store.root, echo_check_output)
        clean_before, clean = clean, matches_commit()
        if clean_before and not clean:
            print(UNSAVED_RECHECK, file=sys.stderr)
        outcomes[command] = RecheckOutcome(code, output, clean_before and clean)
    return outcomes


def run_review(c: StoreCommand) -> None:
    counts = review(c.store, input, print)
    print(
        f"Accepted {counts['accepted']}, rejected {counts['rejected']}, "
        f"skipped {counts['skipped']}. {c.store.candidate_count()} candidates wait."
    )


def run_catalog_check(c: StoreCommand) -> object:
    a, store = c.args, c.store
    fixed = store.narrow_background_scopes() if a.fix_scopes else None
    recent = store.recent_prompts(a.recent)
    unmatched = [
        text for text in recent if automatic_scopes(text, store.nodes) == ["unknown"]
    ]
    path = store.catalog_path()

    report: dict[str, object] = {
        "catalog": str(path),
        "domains": len(store.nodes),
        "overlaps": catalog_overlaps(store.nodes),
        **catalog_coverage(store.root, store.nodes, shared_modules(path)),
        **catalog_scope_problems(store, a.recent),
        "prompts": [
            {"prompt": text, "scopes": automatic_scopes(text, store.nodes)}
            for text in a.prompt
        ],
        "recent": {
            "tasks": len(recent),
            "unmatched": len(unmatched),
            "unmatched_prompts": [text[:200] for text in unmatched[:10]],
        },
    }
    if fixed is not None:
        report["fixed_scopes"] = fixed
    return report


def run_domain_health(c: StoreCommand) -> object:
    a, store = c.args, c.store
    changes = {key: True for key in a.background}
    changes.update({key: False for key in a.foreground})
    if len(changes) != len(a.background) + len(a.foreground):
        c.parser.error("Specify each domain only once.")
    if a.analyze and (changes or a.apply is not None):
        c.parser.error("Run --analyze separately from a priority preview or save.")
    if a.apply is not None and not changes:
        c.parser.error("Repeat the priority changes from the preview with --apply.")
    if changes.keys() - store.nodes.keys():
        c.parser.error("Select existing catalog domains.")

    try:
        return domain_health_result(store, a, changes)
    except (
        ValueError,
        RuntimeError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        c.parser.exit(1, f"mem-construct domain-health: {exc}\n")


def domain_health_result(
    store: Store, a: argparse.Namespace, changes: dict[str, bool]
) -> object:
    judge_error = None
    try:
        judge = judge_agent_setting()
    except ValueError as exc:
        if a.analyze:
            raise
        judge, judge_error = None, str(exc)
    if a.analyze and judge and a.analyze != judge.provider:
        raise ValueError(
            f"The configured judge is {judge.name}. Check the project settings."
        )

    data_version = store.store_data_version()
    sample = catalog_sample(store, a.recent)
    lookups = sample["lookups"]
    version = store.current_catalog_version()
    context = {
        "agent": judge.name if judge else None,
        "judge_error": judge_error,
        "recent": a.recent,
        "tasks": len(lookups),
        "version": version,
        "sample": sample_fingerprint(sample),
    }
    if changes:
        target = store.catalog_path().resolve()
        impact = preview_priorities(store.nodes, changes, lookups)
        preview = {
            **context,
            "catalog": str(target),
            "changes": {
                key: "background" if flag else "foreground"
                for key, flag in changes.items()
            },
            "impact": impact,
        }
        # Bind approval to the worktree, store, formatter, and exact preview.
        inputs = [
            str(store.root),
            str(store.folder),
            str(store.catalog_path()),
            catalog_formatter_setting(),
            preview,
        ]
        token = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        if a.apply is None:
            return {**preview, "preview_token": token}
        if a.apply != token:
            raise ValueError("The preview does not match. Preview the changes again.")
        store.set_domain_priorities(
            changes, version, data_version=data_version, expected_target=target
        )
        narrowed = store.narrow_background_scopes()
        return {
            "applied": preview["changes"],
            "narrowed_records": narrowed,
            "version": store.current_catalog_version(),
        }

    domains = {
        key: {"name": node["name"], "background": bool(node.get("background"))}
        for key, node in store.nodes.items()
    }
    if a.analyze and judge:
        report = review_domain_health(
            judge,
            store.nodes,
            sample["texts"],
            lookups,
            sample["active"],
            files=store.domain_files(),
            used=used_domains(sample),
        )
        return {**context, "domains": domains, **report}
    usage = domain_usage(
        store.nodes, lookups, sample["active"], replay_tasks(store.nodes, lookups)
    )
    return {**context, "domains": domains, "usage": usage}


def run_aliases(c: StoreCommand) -> object:
    a = c.args
    if a.action != "promote" and (a.pr or a.branch):
        c.parser.error(f"aliases {a.action} does not accept --pr or --branch.")
    if a.branch and not a.pr:
        c.parser.error("Use --branch only with --pr.")
    if a.action in ("list", "local"):
        if a.proposals or a.all:
            c.parser.error(f"aliases {a.action} takes no proposal IDs or --all.")
        return (
            c.store.alias_proposals() if a.action == "list" else c.store.local_aliases()
        )
    if a.action == "promote":
        if a.all and a.proposals:
            c.parser.error("Use --all without proposal IDs.")
        if not a.all and not a.proposals:
            c.parser.error("aliases promote needs proposal IDs or --all.")
        proposals = None if a.all else a.proposals
        try:
            if not a.pr:
                return c.store.promote_aliases(proposals)
            path = c.store.catalog_path()
            root = c.store.root.resolve()
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(
                    "Use a repository catalog file inside the project for --pr."
                )
            rel_path = path.resolve().relative_to(root).as_posix()
            default_branch, base, previous = remote_file_snapshot(
                c.store.root, rel_path
            )
            updated, summary = c.store.prepare_catalog_promotion(previous, proposals)
            if not summary["promoted"]:
                return {
                    **summary,
                    "message": f"origin/{default_branch} already contains these aliases.",
                }
            with catalog_write_lock(c.store.folder):
                # The user can withdraw an alias while the formatter runs.
                c.store.select_accepted_aliases(
                    row["id"] for row in summary["promoted"]
                )
                message = publish_catalog_pr(
                    c.store.root,
                    rel_path,
                    base,
                    updated,
                    default_branch,
                    a.branch,
                )
            return {**summary, "message": message}
        except ValueError as exc:
            c.parser.exit(1, f"mem-construct aliases: {exc}\n")
    if a.all:
        c.parser.error(f"aliases {a.action} does not accept --all.")
    if not a.proposals:
        c.parser.error(f"aliases {a.action} needs proposal IDs.")
    try:
        if a.action == "withdraw":
            return c.store.withdraw_aliases(a.proposals)
        return [c.store.decide_alias(i, a.action == "accept") for i in a.proposals]
    except ValueError as exc:
        c.parser.exit(1, f"mem-construct aliases: {exc}\n")


def run_stats(c: StoreCommand) -> object:
    return c.store.utility()


def run_report(c: StoreCommand) -> object:
    return c.store.report()


def run_auto_approve(c: StoreCommand) -> object:
    applied = c.applied

    def refresh_settings() -> None:
        # The user can turn automatic approval off while a check runs.
        nonlocal applied
        for key in applied:
            os.environ.pop(key, None)
        applied = apply_settings(c.args.project)

    return {
        "approved": approve_checked_candidates(c.store, c.args.task, refresh_settings)
    }


NO_NEW_SUMMARY = "No new summary: the task changed, or the result is the same."


def run_summary_draft(c: StoreCommand) -> object:
    task = c.args.task
    try:
        # The push hook claims the run. A manual command claims its own.
        run = (
            c.args.run if c.args.run is not None else c.store.claim_summary_draft(task)
        )
        if run is None:
            return {"task": task, "status": "running elsewhere"}
        draft_summary(c.store, task, judge_agent_setting(), run)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"mem-construct summary-draft: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if draft := c.store.summary_draft(task):
        return draft
    item = c.store.task_item(task)
    automatic = item["automatic_summary"]
    if automatic is None or automatic["run"] != run:
        return {"task": task, "status": NO_NEW_SUMMARY}
    return {"task": task, "status": "saved", "summary": item["summary"]}


def run_task_summary(c: StoreCommand) -> object:
    a = c.args
    if a.title is None and a.goal is None:
        if (
            a.current_state
            or a.decision
            or a.change
            or a.validation
            or a.remaining
            or a.covered_turn
        ):
            c.parser.error(
                "A summary update needs --title, --goal, and --current-state."
            )
        return c.store.task_summary(a.task)
    if a.title is None or a.goal is None or a.current_state is None:
        c.parser.error("A summary update needs --title, --goal, and --current-state.")
    return c.store.update_task_summary(
        a.task,
        {
            "title": a.title,
            "goal": a.goal,
            "current_state": a.current_state,
            "decisions": a.decision,
            "changes": a.change,
            "validation": a.validation,
            "remaining": a.remaining,
        },
        a.covered_turn,
    )


def run_milestone(c: StoreCommand) -> object:
    a = c.args
    return c.store.record_milestone(a.task, a.title, a.evidence, a.status)


def run_inspect(c: StoreCommand) -> object:
    return c.store.inspect_details(c.args.memory)


def run_trace(c: StoreCommand) -> object:
    return c.store.trace_tables()


def worktree_state(root: Path, problems: list[str]) -> dict[str, object]:
    """Report each agent, and the files of installed agents that Git would commit."""
    state: dict[str, object] = {"path": str(root)}
    present = []
    updates = {}
    for agent in AGENTS:
        check = check_installation(root, agent)
        state[agent] = check.installed
        if check.error is not None:
            problems.append(f"Could not check {agent} in {root}. {check.error}")
        if check.hook_update:
            updates[agent] = f"memc init --agent {agent}"
        if check.installed or check.hook_update:
            present.append(agent)
    state["hook_updates"] = updates
    state["not_ignored"] = not_ignored(agent_paths(root, tuple(present)))
    return state


def run_doctor(c: StoreCommand) -> object:
    store, applied = c.store, c.applied
    found = None if c.settings_error else read_settings(store.folder)
    effective = {k: os.environ[k] for k in PROFILE_SETTINGS if k in os.environ}
    defaults = {} if c.settings_error else read_defaults(store.folder.parent)
    path = store.folder / SETTINGS_FILE
    problems = profile_problems(effective, store.root)
    states = [worktree_state(root, problems) for root in worktrees(c.args.project)]
    current = next((state for state in states if state["path"] == str(store.root)), {})

    return {
        "root": str(store.root),
        "domains": list(store.nodes),
        "classifier": classify("Fix a regression", store.nodes),
        # The settings that the frozen configuration fixes. No setting can change them.
        "frozen_settings": FIXED_SETTINGS,
        "settings": {
            "file": str(path) if path.exists() else None,
            "profile": found["profile"] if found else None,
            "error": c.settings_error,
            # The value in effect for each setting, and where it comes from.
            "values": {
                key: {
                    "value": value,
                    "source": "environment"
                    if key not in applied
                    else "settings file"
                    if found and key in found["settings"]
                    else "defaults for all projects",
                }
                for key, value in effective.items()
            },
            # An environment variable that hides a different settings file value.
            "overridden": {
                key: {
                    "environment": os.environ[key],
                    "settings file"
                    if found and key in found["settings"]
                    else "defaults for all projects": value,
                }
                for key, value in (
                    defaults | (found["settings"] if found else {})
                ).items()
                if key not in applied and os.environ.get(key) != value
            },
        },
        # The same checks as install: the catalog, sqlite-vec, and the worker.
        "command": cli_command(),
        **command_state(tuple(agent for agent in AGENTS if current.get(agent))),
        "problems": problems,
        "warnings": [
            *catalog_warnings(effective, store.root),
            *ci_fast_path_warnings(store.root),
            *retired_setting_warnings(effective),
            *skill_warnings(store.root),
            *codex_worktree_warnings(store.root),
        ],
        "pending_aliases": len(store.alias_proposals()),
        "local_aliases": len(store.local_aliases()),
        "worktrees": states,
    }


def report_open_replacements(replacements: list[ProposedReplacement]) -> None:
    """Name the replaced memories that this command does not retire."""
    for old in replacements:
        print(
            f"mem-construct: #{old['id']} stays {old['status']}, although this memory "
            f"proposes to replace it. To archive it, run memc forget {old['id']}.",
            file=sys.stderr,
        )


def run_edit(c: StoreCommand) -> object:
    a = c.args
    replacements = c.store.read_replacements(a.memory) if a.op == "verify" else []
    result = c.store.edit(
        a.memory,
        a.op,
        getattr(a, "proof", ""),
        getattr(a, "replaces", None),
        getattr(a, "scopes", None),
        getattr(a, "example", None),
    )
    report_open_replacements([old for old in replacements if old["id"] != a.replaces])
    return result


# Each handler returns the result to print as JSON, or None when it printed its output.
STORE_COMMANDS: dict[str, Callable[[StoreCommand], object | None]] = {
    "start": run_start,
    "export-jsonl": run_export_jsonl,
    "sync": run_sync,
    "import-jsonl": run_import_jsonl,
    "skip-memory": run_skip_memory,
    "submit": run_submit,
    "source-lines": run_source_lines,
    "recall": run_recall,
    "list": run_list,
    "check": run_check_command,
    "recheck": run_recheck,
    "review": run_review,
    "catalog-check": run_catalog_check,
    "domain-health": run_domain_health,
    "aliases": run_aliases,
    "stats": run_stats,
    "report": run_report,
    "task-summary": run_task_summary,
    "summary-draft": run_summary_draft,
    "auto-approve": run_auto_approve,
    "milestone": run_milestone,
    "inspect": run_inspect,
    "trace": run_trace,
    "doctor": run_doctor,
    **{op: run_edit for op in EDIT_OPERATIONS},
}


def open_store_command(
    a: argparse.Namespace, parser: argparse.ArgumentParser
) -> StoreCommand | None:
    """Apply the repository settings and open the store. Return None when doctor reported the failure."""
    settings_error = None
    try:
        applied = apply_settings(a.project)
    except (OSError, ValueError) as exc:
        if a.op != "doctor":
            print(f"mem-construct {a.op}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        # doctor reports the problem and opens the store without the file.
        applied, settings_error = {}, str(exc)

    try:
        if a.op == "domain-health" and not store_exists(a.project):
            parser.exit(
                1, "mem-construct domain-health: This project has no memory store.\n"
            )
        store = Store(a.project, vectors=a.op not in ("domain-health", "skip-memory"))
    except (ValueError, RuntimeError) as exc:
        # A bad catalog, a bad setting, or a Python without SQLite extensions stops the store.
        # Name the cause instead of a traceback.
        if a.op == "doctor":
            print(
                json.dumps({"store_error": str(exc), "settings_error": settings_error})
            )
            return None
        print(f"mem-construct {a.op}: cannot open the store: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    return StoreCommand(a, parser, store, applied, settings_error)


def main() -> None:
    parser = build_parser()
    a = parser.parse_args()
    try:
        if a.op in DIRECT_COMMANDS:
            DIRECT_COMMANDS[a.op](a, parser)
            return
        command = open_store_command(a, parser)
        if command is None:
            return
        result = STORE_COMMANDS[a.op](command)
    except (ValueError, RuntimeError) as exc:
        # The store refuses an unknown ID or a value that breaks a rule. A bad settings file
        # or a Python without SQLite extensions stops a command that opens its own store.
        parser.exit(1, f"mem-construct {a.op}: {exc}\n")
    if result is not None:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
