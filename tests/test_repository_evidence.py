"""Check which committed files a memory review receives."""

import re
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase

from mem_construct.agents.infrastructure.repository_evidence import (
    repository_evidence,
)


class RepositoryEvidenceTests(TestCase):
    def test_definitions_and_rare_terms_come_before_the_alphabet(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            files = {f"a{n}.py": "LimitPolicy()\n" for n in range(9)}
            files["secrets.py"] = "class LimitPolicy: ...\n"
            files["y.py"] = "LimitPolicy(RARE_LIMIT)\n"
            files["z.py"] = "class LimitPolicy: ...\n"
            for path, content in files.items():
                Path(name, path).write_text(content)
            for args in (
                ["init", "-q"],
                ["add", "."],
                ["-c", "user.name=t", "-c", "user.email=t@example.com"]
                + ["commit", "-qm", "files"],
            ):
                subprocess.run(["git", "-C", name, *args], check=True)
            found = repository_evidence(
                Path(name), "HEAD", None, "LimitPolicy uses RARE_LIMIT.", ""
            )
        order = re.findall(r"(?m)^(\w+\.py)$", found)
        self.assertEqual(order, ["z.py", "y.py", *(f"a{n}.py" for n in range(6))])
        self.assertNotIn("secrets.py\n", found)
