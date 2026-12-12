"""Check the macOS menu bar app: its build, its installer, and its contract with memc ui."""

import re
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mem_construct.cli import build_parser

MACOS = Path(__file__).parents[1] / "macos"
TRAY = MACOS / "MemConstructTray.swift"


class TrayContractTests(unittest.TestCase):
    def test_the_tray_reads_the_line_that_memc_ui_prints(self) -> None:
        prefix = re.search(r'let addressPrefix = "([^"]+)"', TRAY.read_text())
        assert prefix is not None
        process = subprocess.Popen(
            [sys.executable, "-m", "mem_construct.cli", "ui"] + self.tray_arguments(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert process.stdin is not None and process.stdout is not None
        try:
            ready, _, _ = select.select([process.stdout], [], [], 30)
            self.assertTrue(ready, "memc ui printed no address")
            line = process.stdout.readline()
        finally:
            process.stdin.close()
            process.wait(timeout=30)
            process.stdout.close()
        self.assertTrue(line.startswith(prefix[1]), line)
        self.assertIn("http://127.0.0.1:", line)

    def tray_arguments(self) -> list[str]:
        """Return the arguments after "ui" that the tray gives memc."""
        found = re.search(r"process\.arguments = \[([^\]]+)\]", TRAY.read_text())
        assert found is not None
        arguments = re.findall(r'"([^"]+)"', found[1])
        self.assertEqual(arguments[0], "ui")
        return arguments[1:]

    def test_memc_ui_accepts_the_arguments_of_the_tray(self) -> None:
        arguments = ["ui", *self.tray_arguments()]
        self.assertIn("--stop-with-stdin", arguments)
        parsed = build_parser().parse_args(arguments)
        self.assertTrue(parsed.no_browser)
        self.assertTrue(parsed.stop_with_stdin)

    def test_the_installer_is_valid_shell(self) -> None:
        run = subprocess.run(
            ["sh", "-n", str(MACOS / "install.sh")], capture_output=True
        )
        self.assertEqual(run.returncode, 0, run.stderr)


@unittest.skipUnless(
    sys.platform == "darwin" and shutil.which("swiftc"),
    "The Swift compiler on macOS is required to build the menu bar app.",
)
class TrayBuildTests(unittest.TestCase):
    def test_the_swift_sources_type_check(self) -> None:
        for source in [TRAY, MACOS / "make_icon.swift"]:
            run = subprocess.run(
                ["swiftc", "-typecheck", str(source)],
                capture_output=True,
                text=True,
                timeout=600,
            )
            self.assertEqual(run.returncode, 0, f"{source.name}: {run.stderr}")

    def test_the_icon_script_draws_every_size(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            iconset = Path(folder) / "AppIcon.iconset"
            run = subprocess.run(
                ["swift", str(MACOS / "make_icon.swift"), str(iconset)],
                capture_output=True,
                text=True,
                timeout=600,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(len(list(iconset.glob("icon_*.png"))), 10)


if __name__ == "__main__":
    unittest.main()
