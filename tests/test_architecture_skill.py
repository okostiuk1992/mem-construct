"""Run the standalone architecture checker against isolated source snapshots."""

import json
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any

CHECKER = (
    Path(__file__).parents[1]
    / "skills"
    / "mem-construct-architecture"
    / "check_architecture.py"
)


class ArchitectureSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.head = self.root / "head"
        self.base = self.root / "base"

    def write(self, name: str, text: str, *, base: bool = False) -> None:
        path = (self.base if base else self.head) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def scan(self, *args: str, error: bool = False) -> dict[str, Any]:
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(CHECKER), str(self.head), *args],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(run.returncode, 2 if error else 0, run.stderr)
        if error:
            self.assertTrue(run.stderr)
            return {}
        return json.loads(run.stdout)

    def test_domain_import_cycle_and_database_boundary(self) -> None:
        self.write("src/shop/domain/bill.py", "from ..infrastructure import db\n")
        self.write(
            "src/shop/infrastructure/db.py",
            "import shop.domain.bill\nconn.execute('secret')\n",
        )
        self.write(
            "src/app.py",
            "from shop.domain import bill\nraise Exception('never execute')\n",
        )
        result = self.scan()
        self.assertEqual(result["mode"], "full")
        self.assertEqual(result["coverage"]["resolved_edges"], 3)
        self.assertEqual(
            Counter(item["rule"] for item in result["findings"]),
            {"cycle-edge": 2, "database-call": 1, "layer": 1},
        )
        self.assertNotIn("secret", json.dumps(result))
        allowed = self.scan("--allow-db", "src/shop/infrastructure/*.py")
        self.assertFalse(any(f["rule"] == "database-call" for f in allowed["findings"]))

    def test_package_root_and_type_checking_do_not_invent_runtime_cycles(self) -> None:
        self.write("__init__.py", "")
        self.write(
            "view.py",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from head.server import Server\n",
        )
        self.write("server.py", "from head.view import View\n")
        result = self.scan()
        self.assertEqual(result["coverage"]["resolved_edges"], 1)
        self.assertEqual(result["findings"], [])

    def test_java_and_typescript_and_custom_layers(self) -> None:
        self.write(
            "app/core/Bill.java",
            "package app.core;\nimport app.adapters.Db;\nimport org.springframework.context.Bean;",
        )
        self.write(
            "app/adapters/Db.java",
            'package app.adapters;\n// import app.core.Bill;\nclass Db { String s = "db.execute()"; }',
        )
        self.write(
            "core/bill.tsx",
            """/* import '../adapters/index' */
import { db } from '../adapters';
import React from 'react';
db.query('private');
""",
        )
        self.write(
            "adapters/index.ts",
            "import type {Bill} from '../core/bill.js';\n// db.query('text')",
        )
        result = self.scan("--forbid", "core:adapters")
        self.assertEqual(result["coverage"]["languages"], {"Java": 2, "TypeScript": 2})
        self.assertEqual(result["coverage"]["framework_hints"], ["React", "Spring"])
        self.assertEqual(
            [(i["path"], i["line"], i["rule"]) for i in result["findings"]],
            [
                ("app/core/Bill.java", 2, "layer"),
                ("core/bill.tsx", 2, "layer"),
                ("core/bill.tsx", 4, "database-call"),
            ],
        )

    def test_quick_includes_only_direct_neighbors(self) -> None:
        self.write("a.ts", "import './b.js';\na.execute();")
        self.write("b.ts", "export {x} from './c';")
        self.write("c.ts", "const d = require('./d');\nc.query();")
        self.write("d.ts", "d.query();")
        result = self.scan("--changed", "b.ts")
        self.assertEqual(result["mode"], "quick")
        self.assertEqual(result["coverage"]["files_reviewed"], 3)
        self.assertEqual([f["path"] for f in result["findings"]], ["a.ts", "c.ts"])
        self.scan("--changed", "absent.ts", error=True)

    def test_pr_reports_new_edges_without_repeating_shifted_findings(self) -> None:
        for base in (True, False):
            self.write(
                "domain/a.py",
                ("# moved\n" if not base else "") + "import infrastructure.b\n",
                base=base,
            )
            self.write(
                "infrastructure/b.py", "" if base else "import domain.a\n", base=base
            )
        result = self.scan("--base", str(self.base))
        self.assertEqual(result["mode"], "pr")
        self.assertEqual(result["existing_count"], 1)
        self.assertEqual(
            [i["rule"] for i in result["findings"]], ["cycle-edge", "cycle-edge"]
        )
        self.scan("--base", str(self.head), error=True)
        self.scan("--base", str(self.base), "--changed", "domain/a.py", error=True)

    def test_reports_partial_coverage_and_skips_links(self) -> None:
        self.write("broken.py", "def ()")
        self.write("unfinished.ts", 'import "unfinished')
        self.write("long.py", "pass\npass\n")
        self.write("node_modules/ignored.ts", "db.execute();")
        self.write("a/Thing.java", "package same;")
        self.write("b/Thing.java", "package same;")
        self.write("procurement/vendor/order.py", "db.execute('query')")
        self.base.mkdir()
        (self.head / "linked").symlink_to(self.base, target_is_directory=True)
        external = self.root / "external.py"
        external.write_text("db.execute('hidden')")
        (self.head / "outside.py").symlink_to(external)
        result = self.scan("--max-lines", "1")
        self.assertEqual(
            result["coverage"]["excluded"],
            ["linked", "node_modules", "procurement/vendor"],
        )
        self.assertTrue(result["coverage"]["incomplete"])
        self.assertCountEqual(
            result["coverage"]["skipped"], ["broken.py", "outside.py", "unfinished.ts"]
        )
        self.assertEqual(
            result["coverage"]["ambiguous"], ["a/Thing.java", "b/Thing.java"]
        )
        self.assertEqual([f["rule"] for f in result["findings"]], ["size"])
        self.scan("--max-lines", "0", error=True)
        self.scan("--forbid", "malformed", error=True)

    def test_empty_snapshot_cannot_establish_a_clean_baseline(self) -> None:
        self.write("README.md", "Example", base=True)
        self.write("app.py", "db.execute('query')")
        result = self.scan("--base", str(self.base))
        self.assertTrue(result["baseline"]["incomplete"])
        self.assertFalse(result["coverage"]["incomplete"])

    def test_typescript_only_reads_module_specifiers_in_import_clauses(self) -> None:
        self.write("infrastructure/db.ts", "export const db = 1")
        self.write(
            "domain/comment.ts",
            """export const value = 1
// from '../infrastructure/db'
export const other = 2
import type { DB } from '../infrastructure/db'
""",
        )
        self.write(
            "domain/reexport.ts",
            """export {
    db as database
} /* export from 'ignored' */ from '../infrastructure/db'
""",
        )
        self.write(
            "domain/multi.ts",
            """import client, {
  db
} from /* comment */ '../infrastructure/db'
""",
        )
        result = self.scan()
        self.assertEqual(
            [(f["path"], f["line"]) for f in result["findings"]],
            [("domain/multi.ts", 1), ("domain/reexport.ts", 1)],
        )

    def test_unclosed_comments_and_strings_do_not_block_other_files(self) -> None:
        self.write("unfinished.ts", "/* " * 60000 + "db.query()")
        self.write("label.tsx", "<kbd>`</kbd>\ndb.query('x')")
        self.write("Text.java", 'String s = """\n')
        self.write("broken.py", "\x00")
        self.write(
            "view.tsx",
            """const view = <p>Don't</p>
db.query('select')
""",
        )
        result = self.scan()
        self.assertEqual(
            result["findings"],
            [
                {
                    "path": "view.tsx",
                    "line": 2,
                    "rule": "database-call",
                    "target": "query",
                }
            ],
        )
        self.assertEqual(
            result["coverage"]["skipped"],
            ["Text.java", "broken.py", "label.tsx", "unfinished.ts"],
        )

    def test_innermost_layer_owns_each_module(self) -> None:
        self.write(
            "application/domain/a.py", "from . import b\nfrom .. import use_case\n"
        )
        self.write("application/domain/b.py", "")
        self.write("application/use_case.py", "")
        result = self.scan()
        self.assertEqual(result["coverage"]["resolved_edges"], 2)
        self.assertEqual(
            [(f["line"], f["target"]) for f in result["findings"]],
            [(2, "application/use_case.py")],
        )
