"""Install bundled skills in one Git worktree."""

import fcntl
import hashlib
import json
import os
import shlex
import shutil
from collections.abc import Iterable
from pathlib import Path
from tempfile import mkdtemp

NAMES = ("setup", "recall", "learn", "onboard", "maintain", "architecture")
MARKER = ".memc-sha256"


def skill_directory(agent: str) -> Path:
    return Path(".claude" if agent == "claude" else ".agents") / "skills"


def bundled(name: str) -> dict[str, bytes]:
    package = Path(__file__).resolve().parents[2]
    base = package / "skills"
    if not base.exists() and package.parent.name == "src":
        base = package.parent.parent / "skills"
    files = ["SKILL.md"]
    if name == "architecture":
        files.append("check_architecture.py")
    return {f: (base / f"mem-construct-{name}" / f).read_bytes() for f in files}


def signature(files: dict[str, bytes]) -> dict[str, str]:
    return {key: hashlib.sha256(value).hexdigest() for key, value in files.items()}


def skill_status(path: Path, files: dict[str, bytes]) -> str:
    if path.is_symlink():
        return "unmanaged"
    if not path.exists():
        for backup in path.parent.glob(f".{path.name}-*/old"):
            raise ValueError(
                f"Interrupted skill replacement. Review {backup} before restoring it to {path}."
            )
        return "absent"
    if not path.is_dir() or not (path / MARKER).is_file():
        return "unmanaged"
    entries = list(path.iterdir())
    if any(p.is_symlink() or not p.is_file() for p in entries):
        return "modified"
    try:
        recorded = json.loads((path / MARKER).read_bytes())
    except ValueError:
        return "modified"
    names = {p.name for p in entries if p.name != MARKER}
    if (
        not isinstance(recorded, dict)
        or set(recorded) != names
        or "SKILL.md" not in names
    ):
        return "modified"
    current = {key: (path / key).read_bytes() for key in names}
    if recorded != signature(current):
        return "modified"
    return "installed" if current == files else "outdated"


def replace_skill(
    path: Path, files: dict[str, bytes], state: str, *, remove: bool = False
) -> None:
    temp = Path(mkdtemp(prefix=f".{path.name}-", dir=path.parent))
    new = temp / "new"
    old = temp / "old"
    try:
        if not remove:
            new.mkdir()
            for key, data in files.items():
                (new / key).write_bytes(data)
            (new / MARKER).write_text(json.dumps(signature(files), sort_keys=True))
        if state != "absent":
            path.rename(old)
        try:
            if state != "absent" and skill_status(old, files) != state:
                raise ValueError(f"{path} changed during installation.")
            if not remove:
                new.rename(path)
        except BaseException:
            if old.exists() or old.is_symlink():
                old.rename(path)
            raise
    except BaseException:
        # Keep the backup if a concurrent edit prevents restoration.
        if not old.exists() and not old.is_symlink():
            shutil.rmtree(temp)
        raise
    shutil.rmtree(temp)


def manage_skills(
    root: Path, agent: str, action: str, name: str | None
) -> dict[str, str]:
    """Serialize skill changes and check all destinations before replacing any."""
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        folder = root
        for part in skill_directory(agent).parts:
            folder /= part
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                raise ValueError(f"Expected a local directory at {folder}.")
        states = {}
        for key in (name,) if name else NAMES:
            path = folder / f"mem-construct-{key}"
            states[key] = skill_status(path, bundled(key))
        if action == "list":
            return states
        for key, state in states.items():
            if action == "install" and state == "outdated":
                raise ValueError(
                    f"{key} is outdated. Run memc --project {shlex.quote(str(root))} "
                    f"skills update --agent {agent} first."
                )
            if state in ("modified", "unmanaged"):
                raise ValueError(f"{key} is {state}. Review it before changing skills.")
        for key, state in states.items():
            if (action, state) in {("install", "absent"), ("update", "outdated")}:
                folder.mkdir(parents=True, exist_ok=True)
                replace_skill(folder / f"mem-construct-{key}", bundled(key), state)
                states[key] = "installed"
            elif action == "remove" and state != "absent":
                replace_skill(
                    folder / f"mem-construct-{key}", bundled(key), state, remove=True
                )
                states[key] = "absent"
        return states
    finally:
        os.close(fd)


def skill_warnings(
    root: Path, agents: Iterable[str] = ("codex", "claude")
) -> list[str]:
    """Check managed skill directories read-only and report outdated or interrupted skills."""
    warnings: list[str] = []
    seen_dirs: set[Path] = set()
    for agent in agents:
        rel_dir = skill_directory(agent)
        if rel_dir in seen_dirs:
            continue
        seen_dirs.add(rel_dir)
        folder = root
        valid_dir = True
        for part in rel_dir.parts:
            folder /= part
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                valid_dir = False
                break
        if not valid_dir or not folder.is_dir():
            continue
        outdated: list[str] = []
        for key in NAMES:
            try:
                status = skill_status(folder / f"mem-construct-{key}", bundled(key))
            except ValueError as exc:
                warnings.append(str(exc))
                continue
            if status == "outdated":
                outdated.append(key)
        if outdated:
            warnings.append(
                f"Outdated MemConstruct skills in {rel_dir}: {', '.join(outdated)}. "
                f"Run memc skills update --agent {agent}."
            )
    return warnings
