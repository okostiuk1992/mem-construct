"""Run the tests in separate processes, several at a time.

Each process runs the tests of one class, or a part of a large class, so no test shares
a module state with another class. The output of a process shows only when it fails.
`make test JOBS=1` runs the serial discovery instead, with the name of each test.
"""

import re
import subprocess
import sys
import time
import unittest
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).parent
# One process runs at most this many tests, so one large class does not set the run time.
PART_MAX_TESTS = 25
# The slowest parts that the summary names.
SLOWEST = 5
# The line of unittest that counts the tests of one process.
RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)


def test_ids(suite: unittest.TestSuite) -> Iterator[str]:
    """Yield the dotted name of each test in a discovered suite."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_ids(item)
        else:
            yield item.id()


def parts(ids: set[str]) -> list[list[str]]:
    """Group the tests by class, and split a large class. The largest parts come first."""
    classes = defaultdict(list)
    for test in sorted(ids):
        classes[test.rpartition(".")[0]].append(test)
    split = [
        tests[start : start + PART_MAX_TESTS]
        for tests in classes.values()
        for start in range(0, len(tests), PART_MAX_TESTS)
    ]
    return sorted(split, key=len, reverse=True)


def run_part(tests: list[str]) -> tuple[str, float, int, str]:
    """Run one part, and return its label, its seconds, its exit status and its output."""
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-m", "unittest", *tests],
        cwd=TESTS,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    label = f"{tests[0].rpartition('.')[0]} ({len(tests)} from {tests[0].rpartition('.')[2]})"
    return label, time.monotonic() - start, result.returncode, result.stdout


def main(jobs: int) -> int:
    start = time.monotonic()
    loader = unittest.TestLoader()
    ids = set(test_ids(loader.discover(str(TESTS))))
    if loader.errors:
        # A module that does not load has no test to run.
        print("\n".join(loader.errors))
        return 1

    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(run_part, parts(ids)))

    failed = [result for result in results if result[2]]
    for label, _, _, output in failed:
        print(f"{'=' * 70}\n{label}\n{output}")
    for label, seconds, _, _ in sorted(results, key=lambda r: -r[1])[:SLOWEST]:
        print(f"{seconds:6.1f} s  {label}")
    ran = sum(int(n) for result in results for n in RAN.findall(result[3]))
    total = time.monotonic() - start
    print(f"Ran {ran} of {len(ids)} tests in {total:.0f} s with {jobs} jobs.")
    if failed or ran != len(ids):
        print(f"FAILED (parts: {len(failed)})")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1])))
