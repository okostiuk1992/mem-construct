"""Run approved test additions in a disposable checkout and publish only reviewed bytes."""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mem_construct.agents.infrastructure.judge import MACOS_COMMAND_DIRS
from mem_construct.agents.infrastructure.verification import TestDraft
from mem_construct.ui.infrastructure.check_runs import run_command
from mem_construct.workspace.infrastructure.project import git


def check_new_files(root: Path, head: str, draft: TestDraft) -> None:
    """Refuse existing paths, symlinks, submodules and case aliases."""
    directories = {
        str(p) for name in draft.files for p in Path(name).parents if str(p) != "."
    }
    paths = {name.lower() for name in draft.files} | {
        name.lower() for name in directories
    }
    for entry in git(root, "ls-tree", "-r", "-t", "-z", head).split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        if name.lower() in paths and (
            name not in directories or not metadata.startswith("040000 ")
        ):
            raise ValueError(
                f"The test requires a new file under a regular directory. Check {name}."
            )


def reported_pass(command: list[str], output: str) -> bool:
    """Require a test result as well as a successful process exit."""
    if command[0] == "node":
        # Node counts the file itself as a pass when it registers no cases.
        cases = re.findall(r"(?m)^\s*ok \d+ - (.+)$", output)
        return (
            any(not name.endswith(command[-1]) for name in cases)
            and bool(re.search(r"(?m)^# pass [1-9]", output))
            and not re.search(r"(?m)^# (?:skipped|todo) [1-9]", output)
        )
    if "-c" in command:
        return bool(re.search(r"\b[1-9]\d* passed\b", output)) and not re.search(
            r"\b\d+ (?:skipped|xfailed|xpassed)\b", output
        )
    return bool(
        re.search(r"(?m)^Ran [1-9]\d* tests? in ", output)
    ) and output.rstrip().endswith("\nOK")


def run_test(root: Path, head: str, draft: TestDraft) -> dict[str, Any]:
    """Use a separate Git directory so the test cannot stage changes through a shared index."""
    with tempfile.TemporaryDirectory(prefix="memc-test-") as name:
        folder = Path(name)
        work = folder / "work"
        git(
            folder,
            "init",
            "-q",
            "--template=",
            "--object-format=" + git(root, "rev-parse", "--show-object-format"),
            "work",
        )
        git(
            work,
            "fetch",
            "-q",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            str(root),
            head,
        )
        git(work, "-c", "core.hooksPath=/dev/null", "checkout", "-q", "--detach", head)
        for path, content in draft.files.items():
            target = work / path
            if not target.resolve().is_relative_to(work.resolve()):
                raise ValueError("The test path leaves the temporary checkout.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8") as file:
                file.write(content)
        env = {
            key: os.environ[key]
            for key in ("PATH", "LANG", "LC_ALL")
            if key in os.environ
        }
        paths = [path for path in os.get_exec_path() if Path(path).is_absolute()]
        if sys.platform == "darwin":
            paths.extend(MACOS_COMMAND_DIRS)
        env.update(
            PATH=os.pathsep.join(paths),
            HOME=name,
            TMPDIR=name,
            PYTHONDONTWRITEBYTECODE="1",
        )
        if draft.command[0] == "python3":
            if (work / "src").is_symlink():
                raise ValueError(
                    "Use a regular source directory for Python verification."
                )
            env.update(
                PYTHONPATH=str(work / "src"),
                PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                PYTHONUNBUFFERED="1",
            )
        result = run_command(draft.command, work, env=env)
        if draft.command[0] == "python3" and result["exit_code"] == 5:
            # Both Python runners use exit code 5 when they collect no tests.
            result["inconclusive"] = True
        if result["exit_code"] == 0:
            if any(
                not (work / path).is_file()
                or (work / path).is_symlink()
                or (work / path).read_bytes() != content.encode()
                for path, content in draft.files.items()
            ):
                raise ValueError(
                    "The run changed a proposed file. Discard this result."
                )
            if (
                git(work, "status", "--porcelain", "--untracked-files=no")
                or git(work, "rev-parse", "HEAD") != head
            ):
                raise ValueError("The run changed tracked files. Discard this result.")
            if not reported_pass(draft.command, result["output"]):
                result["inconclusive"] = True
        return result


def commit_test(
    root: Path, head: str, draft: TestDraft, branch: str, message: str
) -> str:
    """Build the tree from the approved additions without reading the user's index."""
    with tempfile.TemporaryDirectory(prefix="memc-index-") as name:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(name) / "index"), "LC_ALL": "C"}

        def index(*args: str, content: str | None = None) -> str:
            return subprocess.check_output(
                ["git", "-C", str(root), *args],
                env=env,
                input=content,
                encoding="utf-8",
                stderr=subprocess.PIPE,
            ).strip()

        index("read-tree", head)
        for path, content in draft.files.items():
            blob = index("hash-object", "-w", "--stdin", content=content)
            index("update-index", "--add", "--cacheinfo", "100644", blob, path)
        tree = index("write-tree")
        try:
            commit = index("commit-tree", tree, "-p", head, "-m", message)
        except subprocess.CalledProcessError as exc:
            # Git can include a private email address in an identity error.
            error = exc.stderr.lower()
            if "ident" in error or "email" in error or "name is not set" in error:
                raise RuntimeError(
                    "Git could not determine the commit identity. Check user.name and user.email in this repository."
                ) from None
            if "sign" in error:
                raise RuntimeError(
                    "Git could not sign the test commit. Check the signing key."
                ) from None
            raise RuntimeError(
                f"Git could not create the test commit (exit {exc.returncode}). Check repository access and available disk space."
            ) from None
        if git(root, "rev-parse", "HEAD") != head:
            raise ValueError("The repository changed. Request a new assessment.")
        git(root, "update-ref", "refs/heads/" + branch, commit, "")
        return commit


def display_destination(url: str) -> str | None:
    """Hide credentials, queries and fragments. Refuse ambiguous remote helpers."""
    if not url.isprintable() or re.match(r"^[^/:]+::", url):
        return None
    if "://" not in url:
        return re.sub(r"^[^/@:]+@(?=[^/]+:)", "", url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http", "ssh", "git", "file"):
        return None
    host = parts.netloc.rsplit("@", 1)[-1]
    if not host and parts.scheme != "file":
        return None
    return parts._replace(netloc=host, query="", fragment="").geturl()


def push_destination(root: Path) -> str | None:
    if "origin" not in git(root, "remote").splitlines():
        return None
    urls = git(root, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if (
        len(urls) != 1
        or not display_destination(urls[0])
        or git(root, "config", "--bool", "--default", "false", "remote.origin.mirror")
        == "true"
    ):
        return None
    return urls[0]


def push_test(root: Path, branch: str, commit: str, destination: str) -> None:
    ref = "refs/heads/" + branch
    if push_destination(root) != destination or git(root, "rev-parse", ref) != commit:
        raise ValueError(
            "The branch or destination changed. Check the local commit before pushing."
        )
    try:
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "push",
                "--no-follow-tags",
                "--recurse-submodules=no",
                f"--force-with-lease={ref}:",
                "origin",
                f"{commit}:{ref}",
            ],
            check=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise RuntimeError(
            "Git could not confirm the push. Check the branch on origin. The local commit remains available."
        ) from None
