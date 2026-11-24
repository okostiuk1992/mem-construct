import ast
import unittest
from pathlib import Path

from project_memory import store


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module != "project_memory":
                yield node, node.module
            else:
                for alias in node.names:
                    yield node, alias.name


class ImportBoundaryTests(unittest.TestCase):
    def test_core_does_not_import_entry_points(self):
        for filename in ("store.py", "catalog.py"):
            source = Path(store.__file__).with_name(filename)
            for node, module in imports(ast.parse(source.read_text())):
                root = module.removeprefix("project_memory.").split(".")[0]
                self.assertNotIn(
                    root, {"cli", "codex", "mcp"}, f"{filename}:{node.lineno}"
                )

    def test_model_imports_stay_in_the_worker(self):
        for source in Path(store.__file__).parent.glob("*.py"):
            tree = ast.parse(source.read_text())
            worker_imports = {
                node
                for function in tree.body
                if source.stem == "catalog"
                and isinstance(function, ast.FunctionDef)
                and function.name == "worker"
                for node, _ in imports(function)
            }
            for node, module in imports(tree):
                root = module.split(".")[0]
                # The frozen configuration does not use Laya.
                self.assertNotEqual(root, "laya", f"{source.name}:{node.lineno}")
                if root in {"torch", "transformers"}:
                    self.assertIn(node, worker_imports, f"{source.name}:{node.lineno}")
