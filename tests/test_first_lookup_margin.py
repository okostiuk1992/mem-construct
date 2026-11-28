import os
import unittest
from unittest.mock import patch

from mem_construct.memory.domain.policy import within_margin
from mem_construct.workspace.infrastructure.settings import first_lookup_margin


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
    def test_off_is_the_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(first_lookup_margin())
        with patch.dict(os.environ, {"MEMORY_FIRST_LOOKUP_MARGIN": "off"}):
            self.assertIsNone(first_lookup_margin())

    def test_a_number_of_at_least_one_is_the_margin(self):
        for raw, value in (("1", 1.0), ("1.5", 1.5)):
            with patch.dict(os.environ, {"MEMORY_FIRST_LOOKUP_MARGIN": raw}):
                self.assertEqual(first_lookup_margin(), value)

    def test_other_values_are_refused(self):
        for raw in ("0.9", "-2", "nan", "inf", "on", ""):
            with (
                patch.dict(os.environ, {"MEMORY_FIRST_LOOKUP_MARGIN": raw}),
                self.assertRaises(ValueError),
            ):
                first_lookup_margin()


if __name__ == "__main__":
    unittest.main()
