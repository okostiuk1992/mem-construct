"""The default state folder, and the move of the folder of earlier versions."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem_construct.catalog import worker_socket
from mem_construct.state import default_state_root, state_warnings
from mem_construct.store import Store, store_folder


class StateFolderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.root = self.home / ".local/state/mem-construct"
        self.legacy = self.home / ".local/state/project-memory"
        self.repo = self.base / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "MEMORY_SOCKET": str(self.base / "missing.sock"),
        }
        self.env.pop("MEMORY_STATE", None)
        env = patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def legacy_store(self) -> Path:
        """Make a store of an earlier version with one record, and return its folder."""
        store = Store(self.repo, self.legacy)
        store.start("t", "Fix the ledger.")
        store.submit("t", "Old rule.", "Seen.", ["unknown"])
        store.db.close()
        return store_folder(self.repo, self.legacy)

    def test_a_new_machine_uses_the_new_folder_and_creates_nothing(self):
        self.assertEqual(default_state_root(), self.root)
        self.assertEqual(store_folder(self.repo).parent, self.root)
        with patch.dict(os.environ):
            del os.environ["MEMORY_SOCKET"]
            self.assertEqual(worker_socket(), self.root / "laya.sock")
        self.assertFalse(self.root.exists())
        self.assertFalse(self.legacy.exists())

    def test_the_folder_of_an_earlier_version_moves_once_and_keeps_a_link(self):
        folder = self.legacy_store()
        (self.legacy / "laya.lock").write_text("")
        self.assertEqual(store_folder(self.repo), self.root / folder.name)
        self.assertTrue((self.root / folder.name / "store.sqlite3").exists())
        self.assertTrue((self.root / "laya.lock").exists())
        self.assertTrue(self.legacy.is_symlink())
        self.assertEqual(self.legacy.resolve(), self.root.resolve())
        # The earlier path still reaches the same store.
        self.assertTrue((self.legacy / folder.name / "store.sqlite3").exists())
        # A second call changes nothing.
        self.assertEqual(default_state_root(), self.root)
        self.assertEqual(state_warnings(), [])

    def test_an_explicit_state_folder_moves_nothing(self):
        self.legacy_store()
        os.environ["MEMORY_STATE"] = str(self.base / "state")
        self.assertEqual(store_folder(self.repo).parent, self.base / "state")
        # The default socket stays in the earlier folder, which still holds the stores.
        with patch.dict(os.environ):
            del os.environ["MEMORY_SOCKET"]
            self.assertEqual(worker_socket(), self.legacy / "laya.sock")
        self.assertFalse(self.legacy.is_symlink())
        self.assertFalse(self.root.exists())
        self.assertEqual(state_warnings(), [])

    def test_a_failed_move_keeps_the_earlier_folder_in_use(self):
        folder = self.legacy_store()
        with patch("os.rename", side_effect=PermissionError("denied")):
            self.assertEqual(store_folder(self.repo), folder)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.legacy.is_symlink())

    def test_the_pebbletrail_folder_moves_and_older_links_still_reach_it(self):
        # The state of a pebbletrail install: its folder, and the link of the 0.1.0 move.
        pebbletrail = self.home / ".local/state/pebbletrail"
        folder = self.legacy_store()
        os.rename(self.legacy, pebbletrail)
        self.legacy.symlink_to(pebbletrail, target_is_directory=True)
        self.assertEqual(store_folder(self.repo), self.root / folder.name)
        self.assertTrue(pebbletrail.is_symlink())
        self.assertEqual(pebbletrail.resolve(), self.root.resolve())
        # The 0.1.0 path still reaches the same store through both links.
        self.assertTrue((self.legacy / folder.name / "store.sqlite3").exists())
        self.assertEqual(state_warnings(), [])

    def test_both_folders_stay_and_the_old_one_is_reported(self):
        self.legacy_store()
        self.root.mkdir(parents=True)
        self.assertEqual(store_folder(self.repo).parent, self.root)
        self.assertFalse(self.legacy.is_symlink())
        [warning] = state_warnings()
        self.assertIn(str(self.legacy), warning)

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "mem_construct.cli", "--project", str(self.repo)]
            + list(args),
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_the_cli_opens_a_store_of_an_earlier_version(self):
        self.legacy_store()
        run = self.cli("list")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([r["text"] for r in json.loads(run.stdout)], ["Old rule."])
        self.assertTrue(self.legacy.is_symlink())

    def test_doctor_reports_an_earlier_folder_beside_the_new_one(self):
        self.legacy_store()
        self.root.mkdir(parents=True)
        run = self.cli("doctor")
        self.assertEqual(run.returncode, 0, run.stderr)
        warnings = json.loads(run.stdout)["warnings"]
        self.assertTrue(any(str(self.legacy) in w for w in warnings), warnings)


if __name__ == "__main__":
    unittest.main()
