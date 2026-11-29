import os
import unittest
from unittest.mock import patch

from mem_construct.memory.domain.policy import within_margin
from mem_construct.workspace.infrastructure.settings import (
    FIRST_LOOKUP_MARGIN_SETTING,
    FIXED_SETTINGS,
    check_fixed_settings,
)


class WithinMarginTests(unittest.TestCase):
    def test_a_close_record_stays_and_a_distant_record_goes(self):
        keys = [(0, 3.0), (0, 2.5), (0, 1.0)]
        self.assertEqual(within_margin(keys, 1.25), [0, 1])
        self.assertEqual(within_margin(keys, 3.0), [0, 1, 2])
        self.assertEqual(within_margin(keys, 1.0), [0])

    def test_a_record_with_fewer_references_goes(self):
        self.assertEqual(within_margin([(1, 1.0), (0, 1.0)], 10.0), [0])

    def test_no_records_keep_nothing(self):
        self.assertEqual(within_margin([], 1.5), [])


class FirstLookupMarginSettingTests(unittest.TestCase):
    def test_the_frozen_margin_is_one_and_a_quarter(self):
        self.assertEqual(FIXED_SETTINGS[FIRST_LOOKUP_MARGIN_SETTING], "1.25")
        with patch.dict(os.environ, {FIRST_LOOKUP_MARGIN_SETTING: "1.25"}):
            check_fixed_settings()

    def test_other_margins_are_refused(self):
        for raw in ("off", "1.5", "1"):
            with (
                patch.dict(os.environ, {FIRST_LOOKUP_MARGIN_SETTING: raw}),
                self.assertRaisesRegex(ValueError, "MEMORY_FIRST_LOOKUP_MARGIN=1.25"),
            ):
                check_fixed_settings()


if __name__ == "__main__":
    unittest.main()
