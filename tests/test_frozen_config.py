import json
import unittest
from importlib import resources

from project_memory.store import PROFILE_SETTINGS, PROFILES

FROZEN = json.loads(
    (resources.files("project_memory") / "frozen-config.json").read_text()
)


class FrozenConfigTests(unittest.TestCase):
    def test_the_frozen_settings_are_profile_settings(self):
        # MEMORY_MODE selects the task mode, not a stored setting.
        names = set(FROZEN["settings"]) - {"MEMORY_MODE"}
        self.assertLessEqual(names, set(PROFILE_SETTINGS))

    def test_the_guarded_profile_agrees_with_the_freeze(self):
        guarded = PROFILES["guarded"]
        shared = set(guarded) & set(FROZEN["settings"])
        self.assertTrue(shared)
        for name in shared:
            self.assertEqual(guarded[name], FROZEN["settings"][name], name)


if __name__ == "__main__":
    unittest.main()
