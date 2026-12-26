"""Exercise the CLI examples from the standalone skills."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

from test_judge import FAKE_CODEX
from test_store import ProjectFixture
from mem_construct.workspace.infrastructure.project import record_project, store_folder

SKILLS = Path(__file__).parents[1] / "skills"


class SkillTests(ProjectFixture):
    def shell(self, script: str, *, answers: str = "", **variables: str) -> str:
        env = {
            **variables,
            "HOME": str(self.base),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "MEMORY_STATE": os.environ["MEMORY_STATE"],
            "MEMORY_SOCKET": os.environ["MEMORY_SOCKET"],
        }
        run = subprocess.run(
            ["sh", "-eu", "-c", script],
            cwd=self.root,
            env=env,
            input=answers,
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

    def test_setup_checks_for_init_before_using_it(self) -> None:
        skill = (SKILLS / "mem-construct-setup" / "SKILL.md").read_text()
        probe = skill.index("memc init --help")
        upgrade = skill.index("request approval to upgrade", probe)
        self.assertLess(upgrade, skill.index("stop setup", probe))
        self.assertLess(probe, skill.index("`memc init`"))
        self.assertLess(probe, skill.index("memc init --agent"))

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

    def test_onboard_imports_into_a_fresh_clone_and_leaves_review_to_user(self) -> None:
        skill = (SKILLS / "mem-construct-onboard" / "SKILL.md").read_text()
        clone, load, review = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
        memory = self.record("Round the refund down.", "r")
        self.shell(
            f"memc export-jsonl {memory} > .memory/memories.jsonl\n"
            "git add .memory/domains.json .memory/memories.jsonl\n"
            "git -c user.name=Team -c user.email=team@example.org commit -qm Share"
        )
        checkout = self.base / "new developer"
        self.shell(clone, repo_url=str(self.root), project=str(checkout))
        link = self.base / "team project"
        link.symlink_to(checkout)
        project = str(link)
        env = {"project": project, "memc_path": self.shell("command -v memc")}
        load = "PATH=/usr/bin:/bin\n" + load
        review = "PATH=/usr/bin:/bin\n" + review
        export = str(Path(project) / ".memory/memories.jsonl")
        result = json.loads(self.shell(load, memory_file=export, **env))
        (local_id,) = result["imported"]
        inspect = f'memc --project "$project" inspect {local_id}'
        self.assertEqual(
            json.loads(self.shell(inspect, project=project))["status"], "candidate"
        )
        lookup = (
            'memc --project "$project" start "$task" refund\n'
            'memc --project "$project" recall "$task" refund'
        )
        before = self.shell(lookup, project=project, task="before")
        self.assertEqual(json.loads(before.splitlines()[-1])["records"], [])
        self.shell(review, answers="a\nChecked the refund test.\n", **env)
        after = self.shell(lookup, project=project, task="after")
        self.assertEqual(
            json.loads(after.splitlines()[-1])["records"][0]["id"], local_id
        )
        retry = json.loads(self.shell(load, memory_file=export, **env))
        self.assertEqual(retry, {"imported": [], "skipped": 1})
        local = json.loads(self.shell(inspect, project=project))
        self.assertEqual(local["status"], "active")
        self.assertEqual(local["proof"], "Checked the refund test.")
        self.assertEqual(self.s.inspect(memory)["proof"], "Confirmed by maintainer.")

    def test_diagnosis_detects_a_missing_store_without_creating_it(self) -> None:
        for name in ("setup", "maintain"):
            skill = (SKILLS / f"mem-construct-{name}" / "SKILL.md").read_text()
            probe = re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)[0]
            self.assertEqual(self.shell(probe, memc_python=sys.executable), "True")
            for metadata in (False, True):
                with self.subTest(skill=name, metadata=metadata):
                    fresh = self.repo(f"{name}-{metadata}")
                    folder = store_folder(fresh)
                    if metadata:
                        record_project(fresh, folder)
                    before = set(folder.glob("*"))
                    result = self.shell(
                        'cd "$fresh"\n' + probe,
                        fresh=str(fresh),
                        memc_python=sys.executable,
                    )
                    self.assertEqual(result, "False")
                    self.assertEqual(folder.exists(), metadata)
                    self.assertEqual(set(folder.glob("*")), before)

    def test_diagnosis_checks_literal_prompts_without_changing_records(self) -> None:
        for number in range(5):
            self.record(f"Round refund amount {number} down.", "r")
        catalog = self.root / ".memory/domains.json"
        original = catalog.read_bytes()
        records = self.s.record_summaries()
        history = self.s.trace_tables()

        prompt = "Check a user's refund with $(echo example) and `date`."
        for name in ("setup", "maintain"):
            skill = (SKILLS / f"mem-construct-{name}" / "SKILL.md").read_text()
            script = next(
                block
                for block in re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
                if "catalog-check --prompt" in block
            )
            report = json.loads(self.shell(script, task_prompt=prompt))
            self.assertEqual(report["prompts"][0]["prompt"], prompt)
            self.assertIn("r", report["prompts"][0]["scopes"])
            self.assertIn("r", [row["domain"] for row in report["broad_domains"]])
        self.assertEqual(catalog.read_bytes(), original)
        self.assertEqual(self.s.record_summaries(), records)
        self.assertEqual(self.s.trace_tables(), history)

    def test_maintain_reviews_and_previews_before_applying(self) -> None:
        self.addCleanup(self.s.close)
        skill = (SKILLS / "mem-construct-maintain" / "SKILL.md").read_text()
        local, analyze, preview, apply = [
            block
            for block in re.findall(r"```sh\n(.*?)\n```", skill, re.DOTALL)
            if block.startswith("memc domain-health")
        ]
        path = self.s.catalog_path()
        catalog = json.loads(path.read_text())
        catalog["domains"].append({"id": "app", "name": "App", "background": True})
        path.write_text(json.dumps(catalog))
        original = path.read_bytes()
        for index in range(5):
            task = f"example-{index}"
            prompt = "Private shipping and billing in the app."
            self.s.start(task, prompt)
            self.s.record_host_turn(task, task, "turn", None)
            self.s.recall(task, prompt, "turn")
        history = self.s.trace_tables()
        log = self.base / "judge.log"
        judge = self.base / "judge"
        judge.write_text(FAKE_CODEX.format(python=sys.executable, log=str(log)))
        judge.chmod(0o700)
        env = {
            "MEMORY_JUDGE_CODEX": str(judge),
            "FAKE_CODEX_DOMAINS": json.dumps(
                {
                    "suggestions": [
                        {"id": "s", "action": "background", "reason": "Shared layer."},
                        {
                            "id": "app",
                            "action": "foreground",
                            "reason": "Hidden feature.",
                        },
                    ]
                }
            ),
            "recent": "10",
            "judge": "codex",
            "broad": "s",
            "specific": "app",
        }
        stats = json.loads(self.shell(local, **env))
        self.assertFalse(log.exists())
        self.assertEqual(set(stats["domains"]), {"app", "s", "r", "b"})
        self.assertTrue(stats["domains"]["app"]["background"])
        self.assertEqual(stats["usage"]["app"]["hidden"], 5)
        report = json.loads(self.shell(analyze, **env))
        self.assertEqual(report["usage"], stats["usage"])
        self.assertNotIn("Private", log.read_text())
        self.assertNotIn("example-", log.read_text())
        # Each match of App has another domain, so the report leaves out its foreground priority.
        self.assertEqual([row["id"] for row in report["suggestions"]], ["s"])
        confidence = report["suggestions"][0]["overlap_confidence"]
        self.assertEqual(confidence["level"], "Moderate")
        self.assertIn("5 of 5", confidence["reason"])
        log.unlink()
        result = json.loads(self.shell(preview, **env))
        self.assertEqual(result["sample"], report["sample"])
        self.assertEqual(result["impact"]["changed"], 5)
        example = result["impact"]["examples"][0]
        self.assertEqual(example["current"], ["b", "s"])
        self.assertEqual(example["proposed"], ["app", "b"])
        self.assertNotIn("Private", json.dumps(result))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.s.trace_tables(), history)
        applied = json.loads(self.shell(apply, token=result["preview_token"], **env))
        self.assertEqual(applied["applied"], {"s": "background", "app": "foreground"})
        self.assertFalse(log.exists())
        after = json.loads(self.shell(local, **env))
        self.assertTrue(after["domains"]["s"]["background"])
        self.assertFalse(after["domains"]["app"]["background"])

    def test_domain_health_local_preview_with_invalid_judge(self) -> None:
        self.addCleanup(self.s.close)
        result = json.loads(
            self.shell("memc domain-health --background s", MEMORY_JUDGE_CODEX="")
        )
        self.assertIsNone(result["agent"])
        self.assertIn("MEMORY_JUDGE_CODEX", result["judge_error"])
        self.assertIn("preview_token", result)

    def test_domain_health_binds_approval_to_catalog_target(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        original = path.read_bytes()
        first = self.root / "first.json"
        second = self.root / "second.json"
        path.rename(first)
        second.write_bytes(original)
        path.symlink_to(first)
        preview = json.loads(self.shell("memc domain-health --background s"))
        path.unlink()
        path.symlink_to(second)
        result = self.shell(
            'if memc domain-health --background s --apply "$token"; then echo saved; else echo refused; fi',
            token=preview["preview_token"],
        )
        self.assertEqual(result, "refused")
        self.assertEqual(second.read_bytes(), original)

    def test_domain_health_rejects_stale_and_mismatched_changes(self) -> None:
        self.addCleanup(self.s.close)
        path = self.s.catalog_path()
        original = path.read_bytes()
        preview = json.loads(self.shell("memc domain-health --background s"))
        token = preview["preview_token"]

        def refused(*args: str, root: Path = self.root) -> None:
            result = subprocess.run(
                [sys.executable, "-m", "mem_construct.cli", "domain-health", *args],
                cwd=root,
                text=True,
                capture_output=True,
                timeout=30,
                env={
                    **os.environ,
                    "MEMORY_JUDGE_PROVIDER": "codex",
                    "MEMORY_JUDGE_CODEX": str(self.base / "missing"),
                },
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(path.read_bytes(), original)

        fresh = self.repo("fresh")
        refused(root=fresh)
        self.assertFalse(store_folder(fresh).exists())
        refused("--recent", "0")
        refused("--analyze", "claude")
        refused("--analyze", "codex", "--background", "s")
        refused("--background", "s", "--foreground", "s")
        refused("--background", "missing")
        refused("--apply", token)
        refused("--background", "b", "--apply", token)
        refused("--background", "s", "--recent", "10", "--apply", token)
        self.record("Shipping is free.", "s")
        refused("--background", "s", "--apply", token)

    def test_packages_contain_only_the_requested_skill(self) -> None:
        (self.root / "skills").symlink_to(SKILLS)
        for filename in ("Makefile", ".python-version"):
            (self.root / filename).symlink_to(SKILLS.parent / filename)
        self.shell("make agensi-skills")
        actions = ("setup", "recall", "learn", "onboard", "maintain", "architecture")
        names = {f"mem-construct-{action}" for action in actions}
        self.assertEqual(
            {path.stem for path in (self.root / "dist").glob("*.zip")},
            names | {"mem-construct-starter-kit"},
        )
        with ZipFile(self.root / "dist/mem-construct-starter-kit.zip") as kit:
            files = {f"{name}/SKILL.md" for name in names}
            files.add("mem-construct-architecture/check_architecture.py")
            self.assertEqual(set(kit.namelist()), files)
            for name in files:
                self.assertEqual(kit.read(name), (SKILLS / name).read_bytes())
        for name in sorted(names):
            with ZipFile(self.root / "dist" / f"{name}.zip") as archive:
                files = ["SKILL.md"]
                if name == "mem-construct-architecture":
                    files.append("check_architecture.py")
                self.assertEqual(archive.namelist(), files)
                for filename in files:
                    self.assertEqual(
                        archive.read(filename), (SKILLS / name / filename).read_bytes()
                    )

    def test_bundled_skills_document_current_cli_workflows(self) -> None:
        maintain = (SKILLS / "mem-construct-maintain" / "SKILL.md").read_text()
        self.assertIn("memc aliases local", maintain)
        self.assertIn("memc aliases promote", maintain)
        self.assertIn("memc catalog-check --fix-scopes", maintain)
        self.assertIn("memc recheck --stale --dry-run", maintain)
        self.assertIn("crowded_domains", maintain)
        self.assertIn("kept_overlaps", maintain)
        self.assertIn("Tidy up", maintain)

        learn = (SKILLS / "mem-construct-learn" / "SKILL.md").read_text()
        self.assertIn("repository-relative paths", learn)
        self.assertIn("strips background domains automatically", learn)

        onboard = (SKILLS / "mem-construct-onboard" / "SKILL.md").read_text()
        self.assertIn("sync pull --dry-run", onboard)
        self.assertIn(".memory/team.jsonl", onboard)
        self.assertIn("Domain check of new modules", onboard)

        setup = (SKILLS / "mem-construct-setup" / "SKILL.md").read_text()
        # Both skills name the source code that the button of a tidy-up plan sends.
        for skill in (maintain, setup):
            self.assertIn("first 200 lines of up to 10 committed modules", skill)
        self.assertIn("memc skills update", setup)
        self.assertNotIn("**Recommendations** in", setup)
        self.assertIn("Domain check of new modules", setup)
