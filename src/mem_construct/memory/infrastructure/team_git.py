"""Read the team snapshot and publish only its file from an isolated Git index."""

import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import TypedDict


TEAM_FILE = ".memory/team.jsonl"
MAX_TEAM_BYTES = 4_000_000


class Snapshot(TypedDict):
    commit: str
    branch: str
    data: str
    history: list[str]


def _git(
    root: Path, *args: str, data: str | None = None, index: str | None = None
) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if index:
        env["GIT_INDEX_FILE"] = index
    try:
        result = subprocess.run(
            ["git", *args],
            input=(data or "").encode(),
            capture_output=True,
            cwd=root,
            env=env,
            timeout=45,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Git {args[0]} timed out.") from exc
    if result.returncode:
        raise ValueError(
            f"Git {args[0]} failed. Check origin, your credentials, and the repository configuration."
        )
    return result.stdout.decode("utf-8")


_REMOTE_BRANCH_RE = re.compile(r"[a-zA-Z0-9._/-]{1,120}")


def remote_default_branch(root: Path) -> tuple[str, str]:
    """Return (branch_name, commit_sha) of origin's default branch (HEAD, main, or master)."""
    output = _git(
        root,
        "ls-remote",
        "--symref",
        "origin",
        "HEAD",
        "refs/heads/main",
        "refs/heads/master",
    )
    symref: str | None = None
    refs: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            symref = line.removeprefix("ref: refs/heads/").partition("\t")[0]
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            refs[parts[1].removeprefix("refs/heads/")] = parts[0]

    branch: str | None = None
    ref: str | None = None
    if symref and symref in refs:
        branch, ref = symref, refs[symref]
    elif symref:
        if (
            not _REMOTE_BRANCH_RE.fullmatch(symref)
            or symref.startswith("-")
            or ".." in symref
        ):
            raise ValueError("Git returned an invalid default branch name.")
        branch = symref
        ref = _git(
            root, "ls-remote", "--exit-code", "origin", f"refs/heads/{symref}"
        ).split()[0]
    else:
        for candidate in ("main", "master"):
            if candidate in refs:
                branch, ref = candidate, refs[candidate]
                break

    if not branch or not ref:
        raise ValueError(
            "Git could not find origin's default branch. Check origin/HEAD, main, or master."
        )
    if (
        not _REMOTE_BRANCH_RE.fullmatch(branch)
        or branch.startswith("-")
        or ".." in branch
    ):
        raise ValueError("Git returned an invalid default branch name.")
    if not re.fullmatch("[0-9a-f]{40,64}", ref):
        raise ValueError("Git returned an invalid commit ID.")
    return branch, ref


def local_default_branch(root: Path) -> str:
    """Return origin's default branch from local Git refs without network calls."""
    try:
        symref = _git(
            root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"
        ).strip()
    except ValueError:
        symref = ""
    if symref.startswith("origin/"):
        branch = symref.removeprefix("origin/")
        if (
            _REMOTE_BRANCH_RE.fullmatch(branch)
            and not branch.startswith("-")
            and ".." not in branch
        ):
            return branch
    for candidate, ref in (
        ("main", "refs/remotes/origin/main"),
        ("master", "refs/remotes/origin/master"),
        ("main", "refs/heads/main"),
        ("master", "refs/heads/master"),
    ):
        try:
            _git(root, "show-ref", "--verify", "--quiet", ref)
            return candidate
        except ValueError:
            continue
    return "main"


def team_branch(root: Path) -> str:
    return _git(root, "branch", "--show-current").strip() or "Detached HEAD"


def snapshot(root: Path, local: bool = False) -> Snapshot:
    if local:
        commit = _git(root, "rev-parse", "HEAD").strip()
        branch = team_branch(root)
        if _git(root, "status", "--porcelain", "--ignored", "--", TEAM_FILE):
            raise ValueError(
                "Commit or move the existing changes to the team file first."
            )
    else:
        branch, ref = remote_default_branch(root)
        _git(
            root,
            "fetch",
            "--no-write-fetch-head",
            "--no-tags",
            "--no-recurse-submodules",
            "--refmap=",
            "origin",
            ref,
        )
        commit = ref
    data = ""
    entry = _git(root, "ls-tree", commit, "--", TEAM_FILE)
    if entry:
        if (
            not entry.startswith("100644 blob ")
            or int(_git(root, "cat-file", "-s", f"{commit}:{TEAM_FILE}"))
            > MAX_TEAM_BYTES
        ):
            raise ValueError("Use a regular team file of at most 4 MB.")
        data = _git(root, "cat-file", "blob", f"{commit}:{TEAM_FILE}")
    history = _git(
        root, "log", "-12", "--format=%H  %as  %an  %s", commit, "--", TEAM_FILE
    ).splitlines()
    return Snapshot(commit=commit, branch=branch, data=data, history=history)


def team_diff(root: Path, commit: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
        raise ValueError("Select a team commit.")
    return _git(
        root,
        "show",
        "--format=",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--unified=0",
        commit + "^{commit}",
        "--",
        TEAM_FILE,
    )


def stage_team(root: Path, base: str, data: str) -> None:
    path = root / TEAM_FILE
    if (
        path.parent.is_symlink()
        or path.is_symlink()
        or snapshot(root, True)["commit"] != base
    ):
        raise ValueError("Check the team path and preview the local file again.")
    path.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data.encode())
    Path(out.name).replace(path)
    _git(root, "add", "--", TEAM_FILE)


def remote_file_snapshot(root: Path, rel_path: str) -> tuple[str, str, str]:
    """Fetch origin's default branch and return (branch, commit, text) for rel_path."""
    branch, commit = remote_default_branch(root)
    _git(
        root,
        "fetch",
        "--no-write-fetch-head",
        "--no-tags",
        "--no-recurse-submodules",
        "--refmap=",
        "origin",
        commit,
    )
    entry = _git(root, "ls-tree", commit, "--", rel_path)
    if not entry:
        raise ValueError(
            f"The remote file {rel_path} does not exist on origin/{branch}."
        )
    if (
        not entry.startswith("100644 blob ")
        or int(_git(root, "cat-file", "-s", f"{commit}:{rel_path}")) > MAX_TEAM_BYTES
    ):
        raise ValueError(f"Use a regular file of at most 4 MB for {rel_path}.")
    data = _git(root, "cat-file", "blob", f"{commit}:{rel_path}")
    return branch, commit, data


def _publish_file(
    root: Path,
    base: str,
    rel_path: str,
    data: str,
    *,
    default_branch: str,
    direct: bool,
    branch: str | None,
    branch_prefix: str,
    commit_message: str,
    pr_title: str,
    pr_body: str,
    stale_error: str,
    pr_error_suffix: str,
) -> str:
    origin = _git(root, "remote", "get-url", "origin").strip()
    if [origin] != _git(
        root, "remote", "get-url", "--all", "--push", "origin"
    ).splitlines():
        raise ValueError("Use one matching fetch and push URL for origin.")
    if direct:
        if branch:
            raise ValueError("Omit the branch for a direct push.")
        branch = default_branch
    else:
        branch = branch or branch_prefix + secrets.token_hex(6)
        if not re.fullmatch(re.escape(branch_prefix) + r"[a-zA-Z0-9_-]{1,80}", branch):
            raise ValueError(f"Use a branch name that starts with {branch_prefix}.")
    with tempfile.TemporaryDirectory() as folder:
        index = str(Path(folder) / "index")
        _git(root, "read-tree", base, index=index)
        blob = _git(root, "hash-object", "-w", "--stdin", data=data).strip()
        _git(
            root,
            "update-index",
            "--add",
            "--cacheinfo",
            "100644",
            blob,
            rel_path,
            index=index,
        )
        tree = _git(root, "write-tree", index=index).strip()
        commit = _git(
            root,
            "commit-tree",
            tree,
            "-p",
            base,
            "-m",
            commit_message,
        ).strip()
    if not _git(
        root, "ls-remote", "--exit-code", "origin", f"refs/heads/{default_branch}"
    ).startswith(base + "\t"):
        raise ValueError(stale_error)
    _git(root, "push", "--no-follow-tags", "origin", f"{commit}:refs/heads/{branch}")
    if direct:
        return f"Published {commit[:12]} to origin/{default_branch}."
    repo = re.fullmatch(
        r"(?:https://|ssh://git@|git@)([a-zA-Z0-9.-]+)[:/]([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)",
        origin.removesuffix(".git"),
    )
    target = ["--repo", repo[1] + "/" + repo[2]] if repo else []
    try:
        pr = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--draft",
                *target,
                "--base",
                default_branch,
                "--head",
                branch,
                "--title",
                pr_title,
                "--body",
                pr_body,
            ],
            cwd=root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=45,
            check=True,
            text=True,
            env={
                **{k: v for k, v in os.environ.items() if k != "GH_REPO"},
                "GH_PROMPT_DISABLED": "1",
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"Git pushed {branch}. Check GitHub for a draft pull request or create one manually.{pr_error_suffix}"
        ) from exc
    return pr.stdout.strip()


def publish_team(
    root: Path, base: str, data: str, direct: bool, branch: str | None = None
) -> str:
    default_branch, _ = remote_default_branch(root)
    return _publish_file(
        root,
        base,
        TEAM_FILE,
        data,
        default_branch=default_branch,
        direct=direct,
        branch=branch,
        branch_prefix="memc/sync-",
        commit_message="Share verified project memories",
        pr_title="Share verified project memories",
        pr_body="Review the team memory changes before you merge.",
        stale_error="The remote branch changed. Preview the team file again.",
        pr_error_suffix=" The export remains pending.",
    )


def publish_catalog_pr(
    root: Path,
    rel_path: str,
    base: str,
    data: str,
    default_branch: str,
    branch: str | None = None,
) -> str:
    return _publish_file(
        root,
        base,
        rel_path,
        data,
        default_branch=default_branch,
        direct=False,
        branch=branch,
        branch_prefix="memc/aliases-",
        commit_message="Promote accepted domain aliases",
        pr_title="Promote accepted domain aliases",
        pr_body="Review the promoted domain aliases before you merge.",
        stale_error="The remote branch changed. Run aliases promote --pr again.",
        pr_error_suffix="",
    )
