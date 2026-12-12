"""Exercise the CLI examples from the standalone skills."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from test_store import ProjectFixture

SKILLS = Path(__file__).parents[1] / "skills"


class SkillTests(ProjectFixture):
    def shell(self, script: str) -> str:
        env = {
            "HOME": str(self.base),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "MEMORY_STATE": os.environ["MEMORY_STATE"],
            "MEMORY_SOCKET": os.environ["MEMORY_SOCKET"],
        }
        run = subprocess.run(
            ["sh", "-eu", "-c", script],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout.strip()

    def test_learn_submits_from_a_new_shell(self) -> None:
        skill = (SKILLS / "mem-construct-learn" / "SKILL.md").read_text()
        start, submit = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
        task = self.shell(start).splitlines()[-1]
        result = json.loads(self.shell(submit.replace("TASK_ID", task)))
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(self.s.inspect(result["id"])["task"], task)
