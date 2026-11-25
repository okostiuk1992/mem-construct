"""Write files in one step."""

import os
import stat
import tempfile
from pathlib import Path


def atomic(path: Path, content: str) -> None:
    """Replace the file in one step. A replaced file keeps its permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(content)
    if path.exists():
        os.chmod(f.name, stat.S_IMODE(path.stat().st_mode))
    os.replace(f.name, path)
