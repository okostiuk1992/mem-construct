"""Check the bounded-context and layer rules that AGENTS.md states."""

import ast
import importlib
import unittest
from pathlib import Path

import mem_construct

PACKAGE = Path(mem_construct.__file__).parent
CONTEXTS = {"memory", "classification", "embedding", "workspace", "agents"}
LAYERS = ("domain", "application", "infrastructure", "interface")
# The composition roots. They can import every context.
# codex runs Codex headless for memory-harness, which reads the package folder from it.
APP = {"cli", "ui", "codex"}
# Import paths that memory-harness uses. They hold no code of their own.
COMPATIBILITY = {"store", "catalog", "policy"}
# The layers and areas that a module of each layer can import.
ALLOWED = {
    "domain": {"domain"},
    "application": {"domain", "application", "infrastructure", "shared"},
    "infrastructure": {"domain", "infrastructure", "shared"},
    "interface": {"domain", "application", "infrastructure", "interface", "shared"},
    "shared": {"shared"},
}
PURE_IMPORTS = {
    "collections",
    "dataclasses",
    "enum",
    "itertools",
    "math",
    "re",
    "time",
    "typing",
}
CLASS_SUFFIXES = ("Service", "Manager", "Helper")
STORE_MODULE = "memory.application.store"
WORKER_MODULE = "embedding.infrastructure.worker"
# The names that memory-harness imports from each compatibility path.
HARNESS_NAMES = {
    "store": [
        "Store",
        "MODE",
        "git",
        "informative_words",
        "INSTRUCTION_WORDS",
        "STOP_WORDS",
    ],
    "catalog": ["catalog", "terms", "embed", "worker_socket"],
    "cli": ["context", "main"],
    "codex": ["MODEL", "binary", "task", "uncached_tokens", "run"],
    "policy": ["ucb_action"],
}


def modules() -> list[str]:
    """Return the dotted name of each module, relative to the package."""
    names = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).with_suffix("")
        if relative.name != "__init__":
            names.append(".".join(relative.parts))
    return names


def tree_of(module: str) -> ast.Module:
    return ast.parse((PACKAGE / (module.replace(".", "/") + ".py")).read_text())


def area(module: str) -> str:
    """Return the layer of a context module, "shared", "app", or "compatibility"."""
    parts = module.split(".")
    if parts[0] in CONTEXTS:
        return parts[1]
    if parts[0] == "shared":
        return "shared"
    return "app" if parts[0] in APP else "compatibility"


def imports(tree, module: str = ""):
    """Yield each import node and the full name of each module that it imports.

    module is the dotted name of the importing module. It resolves relative imports.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = module.split(".")
                base = ["mem_construct", *parts[: len(parts) - node.level]]
                source = ".".join(base + ([node.module] if node.module else []))
            else:
                source = node.module or ""
            for alias in node.names:
                submodule = f"{source}.{alias.name}"
                local = submodule.removeprefix("mem_construct.").replace(".", "/")
                is_module = (PACKAGE / f"{local}.py").exists()
                yield node, submodule if is_module else source


def package_imports(tree, module: str):
    for node, name in imports(tree, module):
        if name.startswith("mem_construct."):
            yield node, name.removeprefix("mem_construct.")


class LayerTests(unittest.TestCase):
    def test_each_context_module_is_in_a_layer_folder(self):
        for module in modules():
            parts = module.split(".")
            if parts[0] in CONTEXTS:
                self.assertEqual(len(parts), 3, module)
                self.assertIn(parts[1], LAYERS, module)
            elif len(parts) > 1:
                self.assertEqual(parts[0], "shared", module)
            else:
                self.assertIn(module, APP | COMPATIBILITY, module)

    def test_package_files_hold_only_a_docstring(self):
        for path in sorted(PACKAGE.rglob("__init__.py")):
            body = ast.parse(path.read_text()).body
            only_docstring = len(body) <= 1 and all(
                isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                for node in body
            )
            self.assertTrue(only_docstring, str(path.relative_to(PACKAGE)))

    def test_each_layer_folder_holds_a_module(self):
        for context in sorted(CONTEXTS):
            for folder in sorted((PACKAGE / context).iterdir()):
                if folder.is_dir() and folder.name != "__pycache__":
                    names = {p.name for p in folder.glob("*.py")} - {"__init__.py"}
                    self.assertTrue(names, str(folder.relative_to(PACKAGE)))

    def test_imports_follow_the_layer_direction(self):
        for module in modules():
            layer = area(module)
            if layer not in ALLOWED:
                continue
            for node, imported in package_imports(tree_of(module), module):
                where = f"{module}:{node.lineno} imports {imported}"
                self.assertIn(area(imported), ALLOWED[layer], where)

    def test_domain_modules_use_only_pure_standard_modules(self):
        for module in modules():
            if area(module) != "domain":
                continue
            for node, imported in imports(tree_of(module), module):
                if not imported.startswith("mem_construct."):
                    root = imported.split(".")[0]
                    self.assertIn(root, PURE_IMPORTS, f"{module}:{node.lineno}")

    def test_domain_and_application_read_no_environment(self):
        for module in modules():
            if area(module) not in ("domain", "application"):
                continue
            for node in ast.walk(tree_of(module)):
                reads_os = (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "os"
                    and node.attr in ("environ", "getenv")
                )
                imports_reader = (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "os"
                    and any(a.name in ("environ", "getenv") for a in node.names)
                )
                if reads_os or imports_reader:
                    self.fail(f"{module}:{node.lineno} reads the environment.")

    def test_only_the_store_uses_its_database_connection(self):
        for module in modules():
            if module == STORE_MODULE:
                continue
            for node in ast.walk(tree_of(module)):
                # Store.one runs SQL that the caller supplies.
                if isinstance(node, ast.Attribute) and node.attr in ("db", "one"):
                    self.fail(f"{module}:{node.lineno} runs SQL through Store.")

    def test_classes_are_named_for_their_capability(self):
        for module in modules():
            for node in ast.walk(tree_of(module)):
                if isinstance(node, ast.ClassDef):
                    self.assertFalse(
                        node.name.endswith(CLASS_SUFFIXES),
                        f"{module}:{node.lineno} {node.name}",
                    )

    def test_model_imports_stay_in_the_worker(self):
        for module in modules():
            tree = tree_of(module)
            worker_imports = {
                node
                for function in tree.body
                if module == WORKER_MODULE
                and isinstance(function, ast.FunctionDef)
                and function.name == "worker"
                for node, _ in imports(function)
            }
            for node, imported in imports(tree):
                root = imported.split(".")[0]
                # The frozen configuration does not use Laya.
                self.assertNotEqual(root, "laya", f"{module}:{node.lineno}")
                if root in {"torch", "transformers"}:
                    self.assertIn(node, worker_imports, f"{module}:{node.lineno}")


class CompatibilityTests(unittest.TestCase):
    def test_compatibility_modules_hold_no_code(self):
        for module in sorted(COMPATIBILITY):
            for node in tree_of(module).body:
                allowed = isinstance(
                    node, (ast.Import, ast.ImportFrom, ast.Assign, ast.Expr, ast.If)
                )
                self.assertTrue(allowed, f"{module}:{node.lineno}")
                if isinstance(node, ast.If):
                    # Only the names for type checkers: if TYPE_CHECKING: from ... import *
                    is_type_check = isinstance(node.test, ast.Name) and (
                        node.test.id == "TYPE_CHECKING"
                    )
                    only_imports = all(isinstance(n, ast.ImportFrom) for n in node.body)
                    self.assertTrue(
                        is_type_check and only_imports, f"{module}:{node.lineno}"
                    )

    def test_harness_names_import_from_their_earlier_paths(self):
        for module, names in HARNESS_NAMES.items():
            loaded = importlib.import_module(f"mem_construct.{module}")
            for name in names:
                self.assertTrue(hasattr(loaded, name), f"mem_construct.{module}.{name}")

    def test_aliased_paths_name_the_same_module(self):
        targets = {
            "store": "memory.application.store",
            "policy": "memory.domain.policy",
        }
        for old, new in targets.items():
            self.assertIs(
                importlib.import_module(f"mem_construct.{old}"),
                importlib.import_module(f"mem_construct.{new}"),
            )

    def test_the_harness_finds_the_frozen_configuration_next_to_codex(self):
        codex = importlib.import_module("mem_construct.codex")
        self.assertTrue((Path(codex.__file__).parent / "frozen-config.json").is_file())
