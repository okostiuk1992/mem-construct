import json
import os
import subprocess
import tempfile
import unittest
from importlib import resources
from pathlib import Path
from unittest.mock import patch

from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.project import store_folder
from mem_construct.workspace.infrastructure.settings import (
    vector_min_similarity,
    FIXED_SETTINGS,
    PROFILE_SETTINGS,
    RETIRED_SETTINGS,
    SETTINGS_FILE,
    VECTOR_MIN_SIMILARITY,
    read_settings,
    settings_text,
)
from mem_construct.memory.application.store import MODE, Store
from mem_construct.memory.domain.sources import LINK_MARGIN, SOURCE_DELIVERY_BYTES

FROZEN = json.loads(
    (resources.files("mem_construct") / "frozen-config.json").read_text()
)


class FrozenConfigTests(unittest.TestCase):
    def test_the_fixed_settings_come_from_the_frozen_file(self):
        self.assertEqual(
            FIXED_SETTINGS, {**FROZEN["settings"], "MEMORY_LEARNED_WORDING": "off"}
        )
        self.assertEqual(MODE, FROZEN["settings"]["MEMORY_MODE"])
        defaults = FROZEN["defaults_in_use"]
        self.assertEqual(
            VECTOR_MIN_SIMILARITY, defaults["MEMORY_VECTOR_MIN_SIMILARITY"]
        )

    def test_the_source_delivery_comes_from_the_frozen_file(self):
        delivery = FROZEN["source_delivery"]
        self.assertEqual(SOURCE_DELIVERY_BYTES, delivery["delivery_bytes"])
        self.assertEqual(LINK_MARGIN, delivery["link_margin"])

    def test_the_frozen_settings_are_profile_settings(self):
        # MEMORY_MODE selects the task mode, not a stored setting.
        names = set(FIXED_SETTINGS) - {"MEMORY_MODE"}
        self.assertLessEqual(names, set(PROFILE_SETTINGS))


class FixedSettingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "repo"
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.state = self.base / "state"
        self.folder = store_folder(self.root, self.state)
        env = patch.dict(
            os.environ,
            {
                "MEMORY_STATE": str(self.state),
                "MEMORY_SOCKET": str(self.base / "missing.sock"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        for key in FIXED_SETTINGS:
            os.environ.pop(key, None)

    def test_the_store_refuses_another_value_in_the_environment(self):
        for key, value in (
            ("MEMORY_MODE", "fixed"),
            ("MEMORY_CLASSIFIER", "laya"),
            ("MEMORY_RETRIEVAL", "lexical"),
            ("MEMORY_VECTOR_GUARD", "off"),
            ("MEMORY_LEARNED_WORDING", "on"),
        ):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                with self.assertRaisesRegex(ValueError, f"{key}={value}"):
                    Store(self.root, self.state)
        with patch.dict(os.environ, {"MEMORY_VECTOR_MIN_SIMILARITY": "2"}):
            with self.assertRaises(ValueError):
                vector_min_similarity()
        with patch.dict(os.environ, FIXED_SETTINGS):
            Store(self.root, self.state)
        # A shell of an earlier version can still set a retired setting, with any value.
        retired = {
            "MEMORY_ADAPTIVE_POLICY": "ucb",
            "MEMORY_ADAPTIVE_INITIAL": "learned",
            "MEMORY_INITIAL_SKIP": "learned",
        }
        self.assertEqual(set(retired), set(RETIRED_SETTINGS))
        self.assertFalse(set(retired) & set(FIXED_SETTINGS))
        with patch.dict(os.environ, retired):
            Store(self.root, self.state)

    def test_a_settings_file_keeps_only_the_frozen_values(self):
        # A guarded file of an earlier version names the frozen values. It still loads.
        older = {
            "MEMORY_CLASSIFIER": "rules-modules",
            "MEMORY_RETRIEVAL": "hybrid",
            "MEMORY_VECTOR_GUARD": "on",
            "MEMORY_DOMAIN_PROPOSALS": "on",
        }
        atomic(self.folder / SETTINGS_FILE, settings_text("guarded", older))
        self.assertEqual(read_settings(self.folder)["settings"], older)
        atomic(
            self.folder / SETTINGS_FILE,
            settings_text("default", {"MEMORY_RETRIEVAL": "lexical"}),
        )
        with self.assertRaisesRegex(ValueError, "MEMORY_RETRIEVAL=lexical"):
            read_settings(self.folder)
        retired = {name: "fixed" for name in RETIRED_SETTINGS}
        atomic(self.folder / SETTINGS_FILE, settings_text("default", retired))
        self.assertEqual(read_settings(self.folder)["settings"], retired)


if __name__ == "__main__":
    unittest.main()
