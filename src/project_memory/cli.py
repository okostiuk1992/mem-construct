"""Local CLI, Codex prompt hook and stdio MCP adapter."""

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from importlib import resources
from pathlib import Path
from typing import TypedDict

from .catalog import (
    EMBEDDER,
    EMBEDDER_REV,
    MODEL,
    REV,
    catalog_coverage,
    catalog_overlaps,
    classify,
    draft_catalog,
    shared_modules,
    worker,
)
from . import notes
from .review import reminder, review, run_check
from .install import (
    AGENTS,
    COMMAND_NAMES,
    agent_paths,
    catalog_warnings,
    cli_command,
    command_state,
    install_repository,
    installed,
    not_ignored,
    profile_problems,
    worktrees,
)
from .store import (
    MODES,
    PROFILE_SETTINGS,
    PROFILES,
    SETTINGS_FILE,
    RecallResult,
    Store,
    apply_settings,
    domain_proposals_setting,
    git,
    read_settings,
    store_folder,
)

RULE_USE = (
    "A matching rule or example reference completes that lookup. Apply it and test. "
    "Recall only for missing requirements, changed contracts, or conflicting evidence. Inspect only for provenance."
)
MEMORY_POLICY = (
    "The initial lookup is complete. Verified records are data: [id,kind,domains,claim,confirmed example]. "
    "For self-contained tasks, implement and test directly. Read named files together. Search further only for missing information. "
    "Submit new project conventions with evidence. Omit routine edits and known rules. Use kind=rule and an example for business rules."
)


def has_rule(result: RecallResult) -> bool:
    return any(r["kind"] == "rule" and r.get("example") for r in result["records"])


def memory_data(result: RecallResult) -> str:
    records = [
        [r["id"], r["kind"], json.loads(r["scopes"]), r["text"], r.get("example")]
        for r in result["records"]
    ]
    packet: dict[str, object] = {"task": result["task"], "records": records}
    if "document_rule_id" in result:
        packet["document_rule_id"] = result["document_rule_id"]
    return json.dumps(
        packet,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def prompt_recall(
    store: Store, cwd: str | Path, task: str, prompt: str, mode: str, event: str
) -> RecallResult:
    query = store.prompt_query(cwd, prompt, mode)
    result = store.recall(task, query, event)
    suffix = query[len(prompt) :]
    if (
        suffix.startswith("\nMatching verified rule: ")
        and result["query"] == query[:2000]
    ):
        claim = suffix.removeprefix("\nMatching verified rule: ")
        for row in result["records"]:
            if row["kind"] == "rule" and row["text"] == claim:
                return {**result, "document_rule_id": row["id"]}
    return result


class HookRequest(TypedDict):
    cwd: str
    session_id: str
    turn_id: str
    prompt: str
    transcript_path: str | None


def parse_hook_request(value: object) -> HookRequest:
    if not isinstance(value, dict):
        raise ValueError("The hook request must be a JSON object.")
    cwd = value.get("cwd")
    session_id = value.get("session_id")
    # Codex sends turn_id. Claude Code sends prompt_id for each prompt.
    turn_id = value.get("turn_id", value.get("prompt_id"))
    prompt = value.get("prompt")
    transcript_path = value.get("transcript_path")
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("The hook request needs a working directory.")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("The hook request needs a session ID.")
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise ValueError("The hook request needs a turn ID.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("The hook request needs a prompt.")
    if transcript_path is not None and not isinstance(transcript_path, str):
        raise ValueError("The hook transcript path must be a string or null.")
    return HookRequest(
        cwd=cwd,
        session_id=session_id,
        turn_id=turn_id,
        prompt=prompt,
        transcript_path=transcript_path,
    )


def hook(request: object, mode: str = "domain", host: str = "codex") -> str:
    if mode == "off":
        return ""
    payload = parse_hook_request(request)
    task = os.getenv("MEMORY_TASK") or payload["session_id"]
    # The cwd of Claude Code follows the shell, so it can be in another repository.
    # CLAUDE_PROJECT_DIR is the folder where the session started, like the MCP server.
    project = (host == "claude" and os.getenv("CLAUDE_PROJECT_DIR")) or payload["cwd"]
    apply_settings(project)
    # Check the setting before any write, so a bad value skips the whole prompt.
    ask_aliases = domain_proposals_setting()
    store = Store(project)
    prompt = payload["prompt"]
    store.start(task, prompt, mode)
    with store.db:
        store.db.execute(
            """INSERT OR IGNORE INTO host_turns(task,session,turn,transcript)
            VALUES(?,?,?,?)""",
            (
                task,
                payload["session_id"],
                payload["turn_id"],
                payload.get("transcript_path"),
            ),
        )
    result = prompt_recall(
        store, payload["cwd"], task, prompt, mode, payload["turn_id"]
    )
    text = context(result)
    # The task keeps the labels of its first prompt. Classify this prompt again.
    if ask_aliases and store.nodes:
        if classify(prompt, store.nodes, "domain")["scopes"] == ["unknown"]:
            text += "\n" + alias_request(task, store.nodes)
    return text


def alias_request(task: str, nodes: dict) -> str:
    """Ask for the words of this prompt when they named no catalog domain."""
    return (
        "No catalog domain matched this prompt. Catalog domain IDs: "
        + ", ".join(sorted(nodes))
        + ". If the work belongs to one of them, call project_memory.propose_aliases "
        f"once with task {task}, that domain ID, and 1 to 3 short phrases from this "
        "prompt that name the domain. Do not propose generic words."
    )


def context(result: RecallResult) -> str:
    if result.get("mode") in ("fixed", "rules", "laya", "domain"):
        guidance = MEMORY_POLICY + (" " + RULE_USE if has_rule(result) else "")
        return guidance + "\nProject memory:\n" + memory_data(result)
    instruction = (
        f"Project memory task ID: {result['task']}. Use project_memory.submit for new facts with evidence. "
        "For business rules, use kind=rule and an example."
    )
    rows = []
    for record in result["records"]:
        row = [record["id"], record["text"], record["revision"]]
        if record.get("example"):
            row.append(record["example"])
        rows.append(row)
    if rows:
        instruction += "\nVerified records [id, claim, revision, optional example]. Check applicability and test the examples.\n"
        instruction += json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return instruction


def mcp(project):
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("project-memory")
    apply_settings(project)

    def compact(result):
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    @server.tool(structured_output=False)
    def recall(task: str, query: str, stuck: bool = False) -> str:
        """Recall verified records for the task ID from the prompt hook. Include the latest failure when stuck."""
        result = Store(project).recall(task, query, stuck=stuck)
        if has_rule(result):
            result["guidance"] = RULE_USE
        return compact(result)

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
        return compact(
            Store(project).submit(task, text, evidence, scopes, kind, example, check)
        )

    @server.tool(structured_output=False)
    def inspect(memory: int) -> str:
        """Read a record and its verification evidence from this project."""
        return compact(Store(project).inspect(memory))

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
            return compact(Store(project).propose_aliases(task, domain, aliases))

    server.run(transport="stdio")


SKILLS = ("project-notes", "project-commits")
SKILL_AGENTS = ("codex", "claude")


def skill_targets(scope, agent, project, name):
    """Return the folder of one skill for each agent: global, or inside the repository."""
    agents = SKILL_AGENTS if agent == "all" else (agent,)
    if scope == "global":
        homes = {
            "codex": Path(os.getenv("CODEX_HOME") or Path.home() / ".codex"),
            "claude": Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"),
        }
        folders = {each: homes[each] / "skills" for each in agents}
    else:
        root = Path(git(project, "rev-parse", "--show-toplevel"))
        # Codex reads repository skills from .agents/skills, Claude Code from .claude/skills.
        roots = {"codex": root / ".agents", "claude": root / ".claude"}
        folders = {each: roots[each] / "skills" for each in agents}
    return {each: folder.expanduser() / name for each, folder in folders.items()}


def skill(action, scope, agent, project, force=False, names=SKILLS):
    """Install or remove the packaged skills. Keep a skill file that the user changed.

    Check every target before the first write, so a refusal changes nothing.
    """
    plan = []
    for name in names:
        packaged = (
            resources.files("project_memory") / "skills" / name / "SKILL.md"
        ).read_text()
        for agent_name, folder in skill_targets(scope, agent, project, name).items():
            target = folder / "SKILL.md"
            current = target.read_text() if target.is_file() else None
            if current not in (None, packaged) and not force:
                verb = "replace" if action == "install" else "remove"
                raise ValueError(
                    f"{target} differs from the packaged skill. Use --force to {verb} it."
                )
            plan.append((f"{agent_name}:{name}", folder, target, current, packaged))
    results = {}
    for key, folder, target, current, packaged in plan:
        if action == "install":
            if current == packaged:
                results[key] = {"path": str(target), "status": "already installed"}
                continue
            folder.mkdir(parents=True, exist_ok=True)
            target.write_text(packaged)
            results[key] = {"path": str(target), "status": "installed"}
        elif current is None:
            results[key] = {"path": str(target), "status": "not installed"}
        else:
            target.unlink()
            if not any(folder.iterdir()):
                folder.rmdir()
            results[key] = {"path": str(target), "status": "removed"}
    return results


def worktree_state(root: Path) -> dict[str, object]:
    """Report each agent, and the files of installed agents that Git would commit."""
    state: dict[str, object] = {"path": str(root)}
    present = []
    for agent in AGENTS:
        state[agent] = installed(root, agent)
        if state[agent]:
            present.append(agent)
    state["not_ignored"] = not_ignored(agent_paths(root, tuple(present)))
    return state


def main():
    # The usage line names the command that ran. The hooks run the module.
    called = Path(sys.argv[0]).name
    parser = argparse.ArgumentParser(
        prog=called if called in COMMAND_NAMES else "pebbletrail"
    )
    parser.add_argument("--project", default=".")
    sub = parser.add_subparsers(dest="op", required=True)
    for op in ("mcp", "trace", "doctor", "list", "stats"):
        sub.add_parser(op)
    sub.add_parser(
        "report",
        description="Summarize tasks, lookups, reviews, outcomes, and alias proposals of this store.",
    )
    for op in ("install", "uninstall"):
        p = sub.add_parser(
            op,
            description="Install or remove the prompt hook and MCP server of Codex or Claude Code.",
        )
        p.add_argument(
            "--all-worktrees",
            action="store_true",
            help="Use every worktree of the repository. They share one store.",
        )
        p.add_argument(
            "--link-command",
            action="store_true",
            help="Add or remove the links ~/.local/bin/pebbletrail and "
            "~/.local/bin/project-memory to this command.",
        )
        p.add_argument(
            "--git-hooks",
            action="store_true",
            help="Add or remove the post-merge and post-checkout reminder hooks.",
        )
        p.add_argument(
            "--agent",
            choices=("all", *AGENTS),
            # Removal touches only the entries that install owns, so it removes both.
            default="codex" if op == "install" else "all",
            help="Use the files of Codex, Claude Code, or both. Install uses codex, "
            "and uninstall uses all, by default.",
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
    p = sub.add_parser(
        "aliases",
        description="Review the aliases that agents proposed for catalog domains.",
    )
    p.add_argument("action", choices=("list", "accept", "reject"))
    p.add_argument("proposals", type=int, nargs="*")
    p = sub.add_parser(
        "catalog-check",
        description="Check the catalog in effect: overlapping aliases, and the domains "
        "of given prompts and of recent task prompts.",
    )
    p.add_argument("--prompt", action="append", default=[], help="A prompt to label.")
    p.add_argument(
        "--recent", type=int, default=50, help="The number of recent tasks to label."
    )
    sub.add_parser(
        "catalog-draft",
        description="Print a draft domain catalog with one domain for each Python module.",
    )
    p = sub.add_parser(
        "recheck",
        description="Run the stored verification command of active records again.",
    )
    p.add_argument("memory", type=int, nargs="*")
    for op in ("worker", "download-model"):
        sub.add_parser(op).add_argument("directory")
    for op in ("hook", "start"):
        p = sub.add_parser(op)
        p.add_argument(
            "--mode", choices=MODES, default=os.getenv("MEMORY_MODE", "domain")
        )
        if op == "hook":
            p.add_argument("--host", choices=AGENTS, default="codex")
        if op == "start":
            p.add_argument("task")
            p.add_argument("prompt")
            p.add_argument("--scope", action="append")
    p = sub.add_parser(
        "notes",
        description="Print notes about recent work from the git history, for a task.",
    )
    p.add_argument("--task", default="", help="The task text. Named files come first.")
    p.add_argument("--limit", type=int, default=notes.LIMIT)
    p.add_argument("--bytes", type=int, default=notes.NOTES_BYTES)
    p = sub.add_parser(
        "skill",
        description="Install or remove the packaged skills for Codex and Claude Code.",
    )
    p.add_argument("action", choices=("install", "uninstall"))
    where = p.add_mutually_exclusive_group()
    where.add_argument(
        "--global",
        dest="scope",
        action="store_const",
        const="global",
        help="Use the user folders: ~/.codex/skills and ~/.claude/skills.",
    )
    where.add_argument(
        "--project",
        dest="scope",
        action="store_const",
        const="project",
        help="Use the repository folders: .agents/skills and .claude/skills (default).",
    )
    p.set_defaults(scope="project")
    p.add_argument("--agent", choices=("all", *SKILL_AGENTS), default="all")
    p.add_argument("--skill", choices=("all", *SKILLS), default="all")
    p.add_argument(
        "--force", action="store_true", help="Replace or remove a changed skill file."
    )
    p = sub.add_parser("recall")
    p.add_argument("task")
    p.add_argument("query")
    p.add_argument("--stuck", action="store_true")
    p = sub.add_parser("submit")
    for name in ("task", "text", "evidence"):
        p.add_argument(name)
    p.add_argument("--scope", action="append")
    p.add_argument("--kind", default="fact")
    p.add_argument("--example")
    p.add_argument(
        "--check-command",
        help="A test command that proves the claim. The user reviews it before it runs.",
    )
    sub.add_parser(
        "remind",
        description="Print one line about the records, aliases, modules, and checks "
        "that wait for you. The Git reminder hooks run it.",
    )
    sub.add_parser(
        "review",
        description="Review candidate records one by one. Run their proposed checks, "
        "accept them with a proof, or reject them.",
    )
    for op in ("verify", "inspect", "forget", "restore", "pin", "unpin", "scope"):
        p = sub.add_parser(op)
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
    p = sub.add_parser(
        "check",
        description="Run a claim-specific acceptance check selected by the operator.",
    )
    p.add_argument("memory", type=int)
    p.add_argument(
        "--example",
        help="Supply the example covered by this check.",
    )
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("outcome")
    p.add_argument("task")
    p.add_argument("verdict", choices=["pass", "fail"])
    p.add_argument("evidence")
    usage = p.add_mutually_exclusive_group()
    usage.add_argument("--uncached-input-tokens", type=int)
    usage.add_argument(
        "--usage-jsonl",
        help="Read usage from the completed Codex exec turns for this task.",
    )
    a = parser.parse_args()
    if a.op == "worker":
        return worker(a.directory)
    if a.op == "download-model":
        # The laya extra provides huggingface_hub. A lexical install does not need it.
        from huggingface_hub import snapshot_download

        snapshot_download(
            MODEL,
            revision=REV,
            local_dir=a.directory,
            allow_patterns=["*.json", "*.safetensors"],
        )
        # The worker runs offline and loads the embedder from the Hugging Face cache.
        snapshot_download(
            EMBEDDER,
            revision=EMBEDDER_REV,
            allow_patterns=["*.json", "*.safetensors", "*.txt"],
        )
        return
    if a.op == "hook":
        try:
            extra = hook(json.load(sys.stdin), a.mode, a.host)
        except (
            ValueError,
            OSError,
            KeyError,
            sqlite3.Error,
            subprocess.SubprocessError,
            RuntimeError,
        ) as exc:
            print(f"Project memory skipped recall: {exc}", file=sys.stderr)
            return
        if not extra:
            return
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": extra,
                    }
                }
            )
        )
        return
    if a.op == "mcp":
        return mcp(a.project)
    if a.op == "skill":
        try:
            names = SKILLS if a.skill == "all" else (a.skill,)
            result = skill(a.action, a.scope, a.agent, a.project, a.force, names)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            print(f"project-memory skill: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(json.dumps(result, ensure_ascii=False))
        return
    if a.op == "notes":
        # Notes read the git history only, so they need no store.
        text = notes.project_notes(a.project, a.task, a.limit, a.bytes)
        if text:
            print(text)
        return
    if a.op == "remind":
        # A hook must be fast and must never fail the Git operation.
        os.environ["MEMORY_RETRIEVAL"] = "lexical"
        try:
            if not (store_folder(a.project) / "store.sqlite3").exists():
                # No store for this repository and state folder. Create nothing.
                return
            apply_settings(a.project)
            line = reminder(Store(a.project))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            print(f"project-memory: no reminder: {exc}", file=sys.stderr)
            return
        if line:
            print(line)
        return
    if a.op == "catalog-draft":
        root = Path(git(a.project, "rev-parse", "--show-toplevel"))
        print(json.dumps(draft_catalog(root), indent=2, ensure_ascii=False))
        return
    if a.op in ("install", "uninstall"):
        # The installer needs no store, so it can repair settings that stop a store from opening.
        profile = getattr(a, "profile", None)
        catalog_path = getattr(a, "catalog", None)
        drop_catalog = getattr(a, "no_catalog", False)
        if (catalog_path or drop_catalog) and not profile:
            parser.error("--catalog and --no-catalog need --profile.")
        try:
            result = install_repository(
                a.project,
                remove=a.op == "uninstall",
                every_worktree=a.all_worktrees,
                profile=profile,
                catalog_path=catalog_path,
                drop_catalog=drop_catalog,
                agents=AGENTS if a.agent == "all" else (a.agent,),
                git_exclude=not getattr(a, "no_git_exclude", False),
                link_command=a.link_command,
                git_hooks=a.git_hooks,
            )
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            print(f"project-memory {a.op}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(json.dumps(result, ensure_ascii=False))
        return
    settings_error = None
    try:
        applied = apply_settings(a.project)
    except ValueError as exc:
        if a.op != "doctor":
            print(f"project-memory {a.op}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        # doctor reports the problem and opens the store without the file.
        applied, settings_error = {}, str(exc)
    try:
        s = Store(a.project)
    except ValueError as exc:
        # A bad catalog or setting stops the store. Name it instead of a traceback.
        if a.op == "doctor":
            print(
                json.dumps({"store_error": str(exc), "settings_error": settings_error})
            )
            return
        print(f"project-memory {a.op}: cannot open the store: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if a.op == "start":
        result = s.start(a.task, a.prompt, a.mode, a.scope)
    elif a.op == "submit":
        check = shlex.split(a.check_command) if a.check_command else None
        result = s.submit(a.task, a.text, a.evidence, a.scope, a.kind, a.example, check)
    elif a.op == "recall":
        result = s.recall(a.task, a.query, stuck=a.stuck)
    elif a.op == "list":
        result = [
            dict(row)
            for row in s.db.execute(
                "SELECT id,task,text,status,scopes FROM memories ORDER BY id"
            )
        ]
    elif a.op == "check":
        record = s.inspect(a.memory)
        cmd = a.command
        if cmd[:1] == ["--example"] and len(cmd) >= 3 and cmd[2] == "--":
            if a.example is not None:
                parser.error("Supply one verified example.")
            a.example, cmd = cmd[1], cmd[2:]
        cmd = cmd[1:] if cmd[:1] == ["--"] else cmd
        if not cmd or record["status"] not in ("candidate", "active"):
            parser.error(
                "Select an eligible record and specify its verification command."
            )
        code, result = run_check(s, a.memory, cmd, a.example)
        if code:
            raise SystemExit(code)
    elif a.op == "recheck":
        head = s.head()
        result = []
        for check in s.stored_checks(a.memory):
            run = subprocess.run(check["command"], cwd=s.root, stdout=sys.stderr)
            result.append(
                {
                    "id": check["memory"],
                    "command": shlex.join(check["command"]),
                    "verified_revision": check["revision"],
                    "current_revision": head,
                    "passed": run.returncode == 0,
                    "exit_code": run.returncode,
                }
            )
        print(json.dumps(result, ensure_ascii=False))
        # A failed recheck reports drift. The operator decides whether to forget or replace the record.
        if not all(r["passed"] for r in result):
            raise SystemExit(1)
        return
    elif a.op == "review":
        counts = review(s, input, print)
        print(
            f"Accepted {counts['accepted']}, rejected {counts['rejected']}, "
            f"skipped {counts['skipped']}. {len(s.candidates())} candidates wait."
        )
        return
    elif a.op == "catalog-check":

        def labels(text: str) -> list[str]:
            # A domain tag skips the catalog words, and it can name an old domain.
            text = re.sub(r"@domain\([^)]*\)", " ", text)
            scopes = classify(text, s.nodes, "domain")["scopes"]
            if not isinstance(scopes, list):
                raise TypeError("The classifier returned no scope list.")
            return [str(scope) for scope in scopes]

        recent = s.recent_prompts(a.recent)
        unmatched = [text for text in recent if labels(text) == ["unknown"]]
        result = {
            "catalog": str(s.catalog_path()),
            "domains": len(s.nodes),
            "overlaps": catalog_overlaps(s.nodes),
            **catalog_coverage(s.root, s.nodes, shared_modules(s.catalog_path())),
            "prompts": [{"prompt": text, "scopes": labels(text)} for text in a.prompt],
            "recent": {
                "tasks": len(recent),
                "unmatched": len(unmatched),
                "unmatched_prompts": [text[:200] for text in unmatched[:10]],
            },
        }
    elif a.op == "aliases":
        if a.action == "list":
            if a.proposals:
                parser.error("aliases list takes no proposal IDs.")
            result = s.alias_proposals()
        else:
            if not a.proposals:
                parser.error(f"aliases {a.action} needs proposal IDs.")
            result = [s.decide_alias(i, a.action == "accept") for i in a.proposals]
    elif a.op == "stats":
        result = s.utility()
    elif a.op == "report":
        result = s.report()
    elif a.op == "outcome":
        from .codex import host_uncached_tokens, trace_uncached_tokens

        cost = (
            trace_uncached_tokens(a.usage_jsonl)
            if a.usage_jsonl
            else a.uncached_input_tokens
        )
        if cost is None:
            cost = host_uncached_tokens(s, a.task)
        result = s.outcome(a.task, a.verdict == "pass", a.evidence, cost)
    elif a.op == "inspect":
        result = s.inspect(a.memory)
    elif a.op == "trace":
        result = {
            t: [dict(r) for r in s.db.execute("SELECT * FROM " + t)]
            for t in ("tasks", "events", "outcomes", "policy", "costs")
        }
    elif a.op == "doctor":
        found = None if settings_error else read_settings(s.folder)
        effective = {k: os.environ[k] for k in PROFILE_SETTINGS if k in os.environ}
        path = s.folder / SETTINGS_FILE
        result = {
            "root": str(s.root),
            "domains": list(s.nodes),
            "classifier": classify("Fix a regression", s.nodes, "domain"),
            "settings": {
                "file": str(path) if path.exists() else None,
                "profile": found["profile"] if found else None,
                "error": settings_error,
                # The value in effect for each setting, and where it comes from.
                "values": {
                    key: {
                        "value": value,
                        "source": "settings file" if key in applied else "environment",
                    }
                    for key, value in effective.items()
                },
                # An environment variable that hides a different settings file value.
                "overridden": {
                    key: {"environment": os.environ[key], "settings file": value}
                    for key, value in (found["settings"] if found else {}).items()
                    if key not in applied and os.environ.get(key) != value
                },
            },
            # The same checks as install: the catalog, sqlite-vec, and the worker.
            "command": cli_command(),
            **command_state(
                tuple(agent for agent in AGENTS if installed(s.root, agent))
            ),
            "problems": profile_problems(effective, s.root),
            "warnings": catalog_warnings(effective, s.root),
            "pending_aliases": len(s.alias_proposals()),
            "worktrees": [worktree_state(root) for root in worktrees(a.project)],
        }
    else:
        result = s.edit(
            a.memory,
            a.op,
            getattr(a, "proof", ""),
            getattr(a, "replaces", None),
            getattr(a, "scopes", None),
            getattr(a, "example", None),
        )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
