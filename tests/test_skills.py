"""Exercise the CLI examples from the standalone skills."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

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
            timeout=60,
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

    def test_setup_keeps_the_worker_out_of_the_install_block(self) -> None:
        skill = (SKILLS / "mem-construct-setup" / "SKILL.md").read_text()
        commands = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
        for command in commands:
            self.assertNotIn("mem-construct worker", command)

    def test_recall_uses_the_started_task_and_stops_on_failure(self) -> None:
        skill = (SKILLS / "mem-construct-recall" / "SKILL.md").read_text()
        (script,) = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
        output = self.shell(script).splitlines()
        result = json.loads(output[-1])
        self.assertEqual(result["task"], output[-2])
        self.assertIsInstance(result["records"], list)
        failure = 'set +e\nmemc() { echo "$1"; return 1; }\n'
        self.assertEqual(self.shell(failure + script + "\ntrue"), "start")

    def test_failed_recall_leaves_the_task_id_for_retry(self) -> None:
        skill = (SKILLS / "mem-construct-recall" / "SKILL.md").read_text()
        (script,) = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
        stub = 'set +e\nmemc() { test "$1" = start && command memc "$@"; }\n'
        task = self.shell(stub + script + "\ntrue").splitlines()[-1]
        self.assertTrue(self.s.has_task(task))

    def test_packages_contain_only_the_requested_skill(self) -> None:
        (self.root / "skills").symlink_to(SKILLS)
        for filename in ("Makefile", ".python-version"):
            (self.root / filename).symlink_to(SKILLS.parent / filename)
        self.shell("make agensi-skills")
        for action in ("setup", "recall", "learn"):
            name = f"mem-construct-{action}"
            with ZipFile(self.root / "dist" / f"{name}.zip") as archive:
                self.assertEqual(archive.namelist(), ["SKILL.md"])
                self.assertEqual(
                    archive.read("SKILL.md"), (SKILLS / name / "SKILL.md").read_bytes()
                )
