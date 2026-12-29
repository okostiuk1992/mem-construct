"""Check the bounded-context and layer rules that AGENTS.md states."""

import ast
import importlib
import unittest
from pathlib import Path

import mem_construct

PACKAGE = Path(mem_construct.__file__).parent
CONTEXTS = {"memory", "classification", "embedding", "workspace", "agents", "ui"}
LAYERS = ("domain", "application", "infrastructure", "interface")
# The composition root. It can import every context.
APP = {"cli"}
# Old module paths that memory-harness imports. Each one is the module of its new path.
MOVED = {"codex": "agents.interface.codex"}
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
    "functools",
    "hashlib",
    "itertools",
    "json",
    "math",
    "re",
    "time",
    "typing",
}
CLASS_SUFFIXES = ("Service", "Manager", "Helper")
# Store is the last class of a chain of part classes, one module for each purpose.
STORE_MODULES = {
    f"memory.application.{name}"
    for name in (
        "store",
        "store_connection",
        "store_catalog",
        "store_tasks",
        "store_modules",
        "store_source_lines",
        "store_records",
        "store_domains",
        "store_approvals",
        "store_sharing",
        "store_reports",
        "store_summaries",
        "store_evidence",
    )
}
WORKER_MODULE = "embedding.infrastructure.worker"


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
    """Return the layer of a context module, "shared", or "app"."""
    parts = module.split(".")
    if parts[0] in CONTEXTS:
        return parts[1]
    if parts[0] == "shared":
        return "shared"
    return "app"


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
                self.assertIn(module, APP | MOVED.keys(), module)

    def test_each_old_path_is_the_module_of_its_new_path(self):
        for old, new in MOVED.items():
            self.assertIs(
                importlib.import_module(f"mem_construct.{old}"),
                importlib.import_module(f"mem_construct.{new}"),
            )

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
            if module in STORE_MODULES:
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

    def test_mcp_tools_take_only_builtin_types(self) -> None:
        """Pydantic refuses typing.TypedDict on Python 3.11, and the server then never starts."""
        allowed = {"str", "int", "float", "bool", "list", "dict", "object"}
        tools = [
            node
            for node in ast.walk(tree_of("agents.interface.mcp_server"))
            if isinstance(node, ast.FunctionDef)
            and any("server.tool" in ast.unparse(d) for d in node.decorator_list)
        ]
        self.assertTrue(tools)
        for tool in tools:
            for argument in tool.args.args:
                assert argument.annotation is not None
                names = {
                    node.id
                    for node in ast.walk(argument.annotation)
                    if isinstance(node, ast.Name)
                }
                self.assertLessEqual(names, allowed, f"{tool.name}: {argument.arg}")
