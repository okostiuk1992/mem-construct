"""Exercise team exchange with separate stores and a local Git remote."""

import json
import os
import re
import sys
from contextlib import nullcontext
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from test_store import ProjectFixture
from mem_construct.memory.application.store import Store
from mem_construct.memory.domain.sharing import (
    PRIVATE,
    change,
    encode_changes,
    redact_output,
)
from mem_construct.memory.infrastructure.check_process import output_tail
from mem_construct.memory.infrastructure.team_git import TEAM_FILE, snapshot, team_diff
from mem_construct.memory.interface.team import merged_snapshot, send_export, team_file


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


class SharingTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        root = self.repo("second")
        shutil.copytree(self.root / ".memory", root / ".memory")
        self.other = Store(root)
        self.addCleanup(self.other.close)
        self.addCleanup(self.s.close)

    def transfer(self, memory: int) -> list:
        items = self.s.prepare_export([memory])
        data = send_export(lambda: nullcontext(self.s), items, "download")["data"]
        return team_file(data)

    def receive(
        self, changes: list, action: str | None = None, record: dict | None = None
    ) -> dict:
        preview = self.other.preview_team(changes)
        decisions = (
            {changes[0]["lineage"]: {"action": action, "record": record}}
            if action
            else {}
        )
        return self.other.apply_team(changes, preview["token"], decisions)

    def test_review_uses_the_last_exported_copy_until_retraction(self) -> None:
        memory = self.record("See /Users/demo/local.", "r")
        self.assertIsNone(self.s.last_team_export())
        items = self.s.prepare_export([memory], True)
        self.s.finish_export(items, "download")
        self.assertEqual(self.s.last_team_export()["total"], 1)
        self.s.edit(memory, "scope", scopes=["s"])
        view = self.s.export_views()[0]
        self.assertEqual(view["previous"], items[0]["change"]["record"])
        self.assertEqual(view["previous"]["scopes"], ["r"])
        self.assertNotIn("/Users/", view["previous"]["text"])
        self.assertEqual(view["history"][0]["action"], "download")
        self.assertIn("/Users/", view["local"]["text"])
        self.s.edit(memory, "forget")
        view = self.s.export_views()[0]
        self.assertEqual(view["previous"], items[0]["change"]["record"])
        self.assertIsNone(view["change"]["record"])
        self.assertFalse(view["findings"])
        self.transfer(memory)
        self.assertFalse(self.s.export_views())
        self.assertFalse(
            self.s.db.execute("SELECT * FROM team_export_copies").fetchall()
        )

    def test_review_of_older_exports_requires_an_exact_match(self) -> None:
        memory = self.record("Check refunds.", "r")
        initial = self.transfer(memory)[0]
        with self.s.db:
            self.s.db.execute("DELETE FROM team_export_copies")
        self.s.edit(memory, "scope", scopes=["s"])
        self.assertIsNone(self.s.export_views()[0]["previous"])
        self.s.edit(memory, "scope", scopes=["r"])
        replacement = self.record("Check monthly refunds.", "r")
        self.s.edit(replacement, "verify", "Revised.", replaces=memory)
        self.assertEqual(self.s.export_views()[0]["previous"], initial["record"])

    def test_revision_requires_verification_and_retraction_requires_confirmation(
        self,
    ) -> None:
        original = self.record("Retain invoices for 30 days.", "r")
        first = self.transfer(original)
        self.assertEqual(self.other.preview_team(first)["items"][0]["status"], "new")
        self.assertEqual(self.other.records(), [])
        local = self.receive(first)["imported"][0]
        self.assertEqual(self.receive(first)["skipped"], 1)
        self.other.edit(local, "verify", "Checked.")
        self.assertEqual(self.other.team_exports()[0]["status"], "unchanged")
        replacement = self.record("Retain invoices for 7 days.", "r")
        self.s.edit(replacement, "verify", "Revised.", replaces=original)
        revised = self.transfer(replacement)
        self.assertEqual(first[0]["revision"], revised[0]["parent"])
        self.assertEqual(
            self.other.preview_team(revised)["items"][0]["status"], "revised"
        )
        new = self.receive(revised)["imported"][0]
        self.assertEqual(self.other.inspect(new)["revision_of"], local)
        self.assertEqual(self.other.inspect(local)["status"], "active")
        self.other.edit(new, "verify", "Checked again.")
        self.assertEqual(self.other.inspect(local)["status"], "superseded")
        self.s.edit(replacement, "forget")
        deletion = self.transfer(replacement)
        self.assertIsNone(deletion[0]["record"])
        with self.assertRaises(ValueError):
            self.receive(deletion)
        self.assertEqual(self.other.inspect(new)["status"], "active")
        self.assertEqual(self.receive(deletion, "forget")["forgotten"], [new])
        self.assertEqual(self.other.inspect(new)["status"], "forgotten")
        self.assertEqual(self.other.team_exports(), [])
        self.assertEqual(self.receive(deletion)["skipped"], 1)

    def test_divergence_merge_and_stale_preview(self) -> None:
        memory = self.record("Refunds expire.", "r")
        local = self.receive(self.transfer(memory))["imported"][0]
        self.other.edit(local, "verify", "Checked.")
        self.s.edit(memory, "scope", scopes=["s"])
        revised = self.transfer(memory)
        plan = self.other.preview_team(revised)
        self.other.edit(local, "scope", scopes=["b"])
        with self.assertRaisesRegex(ValueError, "preview changed"):
            self.other.apply_team(revised, plan["token"], {})
        self.assertEqual(
            self.other.preview_team(revised)["items"][0]["status"], "conflict"
        )
        with self.assertRaisesRegex(ValueError, "Resolve"):
            self.receive(revised)
        merged = {**revised[0]["record"], "text": "Merge the evidence."}
        candidate = self.receive(revised, "merge", merged)["imported"][0]
        self.assertEqual(self.other.inspect(candidate)["text"], merged["text"])
        self.other.edit(local, "scope", scopes=["s"])
        with self.assertRaisesRegex(ValueError, "original record changed"):
            self.other.edit(candidate, "verify", "Checked.")
        self.assertEqual(self.other.inspect(local)["status"], "active")

    def test_rejected_revision_and_overlap_do_not_replace_local_work(self) -> None:
        memory = self.record("Keep each order for 10 days.", "r")
        first = self.transfer(memory)
        local = self.receive(first)["imported"][0]
        self.other.edit(local, "forget")
        self.s.edit(memory, "scope", scopes=["s"])
        revised = self.transfer(memory)
        self.assertEqual(
            self.other.preview_team(revised)["items"][0]["status"], "conflict"
        )
        self.receive(revised, "keep")
        self.assertEqual(self.receive(revised)["skipped"], 1)
        self.other.edit(local, "restore")
        self.other.edit(local, "verify", "Checked.")
        similar = self.transfer(self.record("Keep each order for 12 days.", "r"))
        self.assertEqual(
            self.other.preview_team(similar)["items"][0]["status"], "overlap"
        )
        second = self.receive(similar, "both")["imported"][0]
        self.assertIsNone(self.other.inspect(second)["revision_of"])

    def test_secrets_leave_check_output_and_exports(self) -> None:
        # The header is in two parts, so the commit hook does not report a key.
        header = "-----BEGIN RSA " + "PRIVATE KEY-----"
        block = f"{header}\nhunter2\n{header.replace('BEGIN', 'END')}"
        secrets = (
            "AWS_SECRET_ACCESS_KEY=hunter2",
            '{"password": "hunter2"}',
            '{"password": "correct \\"horse\\", hunter2"}',
            "password='correct horse; hunter2'",
            '{"access_token": "Bearer hunter2"}',
            "PRIVATE_KEY = hunter2",
            f"PRIVATE_KEY={block}",
            json.dumps({"private_key": block}),
            f"private_key=b'{block}'",
            'assert token == "hunter2"',
            'headers = {"token" => "hunter2"}',
            '{"secret": {"password": "hunter2"}}',
            'token=["a", "hunter2"]',
            '{\\"password\\": \\"hunter2 x\\"}',
            "password:\n  hunter2",
            "private_key:\n  password: hunter2",
            "password={noop}hunter2",
            'password="a"hunter2',
            "Authorization: Basic hunter2",
            "xoxb-123456789012-hunter2",
            "glpat-abcdefghijkl-hunter2",
            "eyJhbGciOiJI.eyJzdWIiOiIx.hunter2",
        )
        for text in secrets:
            with self.subTest(text=text):
                self.assertNotIn("hunter2", redact_output(text))
                self.assertNotIn("hunter2", PRIVATE.sub("[redacted]", text))
        self.assertEqual(redact_output(f"a {block} b"), "a [redacted] b")
        long_key = block.replace("hunter2", "\n".join(["hunter2"] * 30))
        self.assertEqual(
            output_tail(f"start\n{long_key}\nend"), "start\n[redacted]\nend"
        )
        cut = output_tail(long_key.partition("\n")[2] + "\nend", partial_start=True)
        self.assertEqual(cut, "[redacted]\nend")
        for text in (
            "Basic exports use a public key.",
            "The token expires: never.",
            '{"token": null}',
        ):
            with self.subTest(text=text):
                self.assertIsNone(PRIVATE.search(text))

    def test_a_wider_redaction_exports_a_revision(self) -> None:
        memory = self.record("Staging reads key glpat-abcdefghijkl1234.", "r")
        earlier = re.compile("no secret matches this")
        with patch("mem_construct.memory.domain.sharing.PRIVATE", earlier):
            first = self.s.prepare_export([memory])
            self.s.finish_export(first)
        for ids in ([memory], None):
            with self.subTest(ids=ids):
                (item,) = self.s.prepare_export(ids, redacted=True)
                self.assertEqual(item["status"], "revised")
                self.assertEqual(
                    item["change"]["parent"], first[0]["change"]["revision"]
                )
        self.s.finish_export([item])
        (again,) = self.s.prepare_export([memory], redacted=True)
        self.assertEqual(again["status"], "unchanged")

    def test_partial_redaction_and_invalid_input(self) -> None:
        safe = self.record("Share this.", "r")
        private = self.record("Use /Users/example/private and token=private-value", "s")
        self.transfer(safe)
        with self.assertRaisesRegex(ValueError, "private"):
            self.s.prepare_export(None)
        items = self.s.prepare_export(None, True)
        self.assertEqual([x["memory"] for x in items], [private])
        result = send_export(lambda: nullcontext(self.s), items, "download")["data"]
        self.assertNotIn("private-value", result)
        self.assertNotIn("/Users/", result)
        self.assertIn("private-value", self.s.inspect(private)["text"])
        self.assertEqual(
            [x["status"] for x in self.s.team_exports()], ["unchanged", "unchanged"]
        )
        with self.assertRaises(ValueError):
            team_file(result.replace("redacted", "tampered"))
        item = team_file(result)[0]
        invalid = change({**item["record"], "scopes": ["absent"]}, "b" * 64, None)
        with self.assertRaisesRegex(ValueError, "Line 2"):
            self.other.preview_team([item, invalid])
        with self.assertRaisesRegex(ValueError, "one revision"):
            team_file(
                result
                + encode_changes([change(None, item["lineage"], item["revision"])])
            )
        self.assertEqual(self.other.records(), [])

    def test_keep_local_bases_the_next_export_on_the_declined_revision(self) -> None:
        source = self.record("Apply the refund policy.", "r")
        local = self.receive(self.transfer(source))["imported"][0]
        self.other.edit(local, "verify", "Checked.")
        self.other.edit(local, "scope", scopes=["b"])
        self.s.edit(source, "scope", scopes=["s"])
        remote = self.transfer(source)
        data = encode_changes(remote)
        with self.assertRaisesRegex(ValueError, "different revision"):
            merged_snapshot(self.other, data, self.other.prepare_export(None))
        self.receive(remote, "keep")
        merged = team_file(
            merged_snapshot(self.other, data, self.other.prepare_export(None))
        )
        self.assertEqual(merged[0]["parent"], remote[0]["revision"])
        self.assertEqual(merged[0]["record"]["scopes"], ["b"])
        self.assertEqual(self.other.inspect(local)["status"], "active")

    def test_matching_local_record_links_without_a_duplicate(self) -> None:
        source = self.record("First.", "r")
        self.other.start("task", "refund")
        local = self.other.submit("task", "First.", "Evidence for this record.", ["r"])[
            "id"
        ]
        self.other.edit(local, "verify", "Checked.")
        first = self.transfer(source)
        self.assertEqual(self.receive(first)["skipped"], 1)
        self.s.edit(source, "scope", scopes=["s"])
        candidate = self.receive(self.transfer(source))["imported"][0]
        self.assertEqual(self.other.inspect(candidate)["revision_of"], local)

    def test_failed_decision_rolls_back_the_whole_batch(self) -> None:
        self.other.start("task", "refund")
        local = self.other.submit(
            "task", "Keep each order for 10 days.", "Source.", ["r"]
        )["id"]
        self.other.edit(local, "verify", "Checked.")
        one = self.transfer(self.record("A new rule.", "s"))
        two = self.transfer(self.record("Keep each order for 15 days.", "r"))
        with self.assertRaisesRegex(ValueError, "Resolve"):
            self.receive(one + two)
        self.assertEqual(len(self.other.records()), 1)
        self.assertEqual(self.other.team_activity(), [])
        self.assertEqual(len(self.receive(one)["imported"]), 1)

    def test_stage_refuses_an_unrelated_push_destination(self) -> None:
        self.remote()
        self.record("Share this.", "r")
        git(
            self.root,
            "remote",
            "set-url",
            "--push",
            "origin",
            str(self.base / "unrelated"),
        )
        with self.assertRaisesRegex(ValueError, "matching fetch"):
            send_export(
                lambda: nullcontext(self.s), self.s.prepare_export(None), "direct"
            )
        send_export(lambda: nullcontext(self.s), self.s.prepare_export(None), "stage")
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), TEAM_FILE)
        self.assertEqual(len(team_file((self.root / TEAM_FILE).read_text())), 1)

    def remote(self) -> Path:
        bare = self.base / "remote.git"
        git(self.base, "init", "--bare", "-q", str(bare))
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.org")
        git(self.root, "add", ".memory/domains.json")
        git(self.root, "commit", "-qm", "Start")
        git(self.root, "remote", "add", "origin", str(bare))
        git(self.root, "push", "-q", "origin", "HEAD:main")
        return bare

    def test_cli_sync_between_clones_preserves_review_boundary(self) -> None:
        bare = self.remote()
        target = self.base / "clone"
        git(self.base, "clone", "-q", "--branch", "main", str(bare), str(target))

        def run(root: Path, *args: str) -> dict:
            output = subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "mem_construct.cli",
                    "--project",
                    str(root),
                    "sync",
                    *args,
                ],
                text=True,
            )
            return json.loads(output)

        memory = self.record("Apply the refund policy.", "r")
        run(self.root, "push", "--direct", str(memory))
        plan = run(target, "pull", "--dry-run")
        self.assertEqual(plan["items"][0]["status"], "new")
        self.assertIn("Apply the refund policy.", team_diff(target, plan["commit"]))
        self.assertFalse((target / TEAM_FILE).exists())
        store = Store(target)
        self.addCleanup(store.close)
        self.assertEqual(store.records(), [])
        local = run(target, "pull")["imported"][0]
        self.assertEqual(store.inspect(local)["status"], "candidate")
        self.assertEqual(run(target, "pull")["skipped"], 1)
        self.assertEqual(git(target, "status", "--porcelain"), "")

    def test_git_transport_preserves_index_snapshot_and_unselected_memories(
        self,
    ) -> None:
        bare = self.remote()
        (self.root / "local").write_text("Private")
        git(self.root, "add", "local")
        status = git(self.root, "status", "--porcelain")
        head = git(self.root, "rev-parse", "HEAD")
        one = self.record("First.", "r")
        two = self.record("Second.", "s")
        send_export(lambda: nullcontext(self.s), self.s.prepare_export([one]), "direct")
        before = snapshot(self.root)
        self.assertEqual(len(team_file(before["data"])), 1)
        self.assertEqual(git(bare, "diff", "--name-only", head, "main"), TEAM_FILE)
        gh = self.base / "gh"
        gh.write_text('#!/bin/sh\necho "$@"\n')
        gh.chmod(0o700)
        with patch.dict(
            os.environ, {"PATH": str(self.base) + os.pathsep + os.environ["PATH"]}
        ):
            reply = send_export(
                lambda: nullcontext(self.s),
                self.s.prepare_export(None),
                "pr",
                "memc/sync-test",
            )
        self.assertIn("--draft", reply["message"])
        self.assertEqual(snapshot(self.root)["commit"], before["commit"])
        pr = git(bare, "show", "memc/sync-test:" + TEAM_FILE)
        self.assertEqual(len(team_file(pr)), 2)
        self.assertEqual(git(self.root, "status", "--porcelain"), status)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), head)
        self.assertFalse((self.root / TEAM_FILE).exists())
        self.assertEqual(self.s.inspect(two)["status"], "active")

    def test_change_during_fetch_stops_the_push(self) -> None:
        bare = self.remote()
        memory = self.record("Current policy.", "r")
        original = git(bare, "rev-parse", "main")

        def fetch(root: Path, local: bool) -> dict:
            self.s.edit(memory, "scope", scopes=["s"])
            return snapshot(root, local)

        with patch("mem_construct.memory.interface.team.snapshot", side_effect=fetch):
            with self.assertRaisesRegex(ValueError, "changed during"):
                send_export(
                    lambda: nullcontext(self.s), self.s.prepare_export(None), "direct"
                )
        self.assertEqual(git(bare, "rev-parse", "main"), original)
        self.assertEqual(self.s.team_activity(), [])

    def test_failed_pr_keeps_delta_and_stage_refuses_dirty_file(self) -> None:
        self.remote()
        self.record("Share this.", "r")
        gh = self.base / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o700)
        with patch.dict(
            os.environ, {"PATH": str(self.base) + os.pathsep + os.environ["PATH"]}
        ):
            with self.assertRaisesRegex(ValueError, "remains pending"):
                send_export(
                    lambda: nullcontext(self.s),
                    self.s.prepare_export(None),
                    "pr",
                    "memc/sync-failed",
                )
        (self.root / TEAM_FILE).write_text("Local edit")
        with self.assertRaisesRegex(ValueError, "existing changes"):
            send_export(
                lambda: nullcontext(self.s), self.s.prepare_export(None), "stage"
            )
        self.assertEqual((self.root / TEAM_FILE).read_text(), "Local edit")
        self.assertEqual(self.s.team_activity(), [])

    def test_sharing_status_and_preview_report_default_branch(self) -> None:
        from mem_construct.memory.infrastructure.team_git import local_default_branch
        from mem_construct.ui.interface.sharing import sharing_request

        bare = self.base / "master-origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        git(bare, "symbolic-ref", "HEAD", "refs/heads/master")
        work = self.base / "master-work"
        git(self.base, "clone", "-q", str(bare), str(work))
        (work / ".memory").mkdir()
        (work / ".memory/domains.json").write_text(
            (self.root / ".memory/domains.json").read_text()
        )
        git(work, "add", ".memory/domains.json")
        git(
            work,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "init",
        )
        git(work, "branch", "-M", "master")
        git(work, "push", "-q", "-u", "origin", "master")
        git(work, "remote", "set-head", "origin", "master")

        self.assertEqual(local_default_branch(work), "master")
        store = Store(work)
        self.addCleanup(store.close)
        status = sharing_request(lambda: nullcontext(store), "status", {})
        self.assertEqual(status["default_branch"], "master")
        preview = sharing_request(lambda: nullcontext(store), "preview", {})
        self.assertEqual(preview["default_branch"], "master")
