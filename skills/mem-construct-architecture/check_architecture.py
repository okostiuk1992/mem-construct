"""Inspect local source snapshots without importing or executing project code."""

import argparse
import ast
import json
import os
import posixpath
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

LANGUAGES = {
    ".py": "Python",
    ".java": "Java",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
}
SKIP = {
    "node_modules",
    "vendor",
    "target",
    "dist",
    "build",
    "venv",
    "__pycache__",
    "coverage",
}
MAX_BYTES = 2_000_000
DEFAULT_LAYERS = ["domain:application", "domain:infrastructure", "domain:interface"]
DATABASE_CALLS = {
    "execute",
    "executemany",
    "executescript",
    "prepareStatement",
    "executeQuery",
    "executeUpdate",
    "query",
}


@dataclass
class Source:
    path: str
    module: str
    lines: int
    imports: list[tuple[int, str]] = field(default_factory=list)
    calls: list[tuple[int, str]] = field(default_factory=list)


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    rule: str
    target: str

    def key(self) -> tuple[str, str, str]:
        # A comment inserted above the finding does not introduce another violation.
        return self.path, self.rule, self.target if self.rule != "size" else ""


def python_source(path: str, text: str, package_root: str) -> Source:
    relative = package_root + "/" + path if package_root else path.removeprefix("src/")
    name = relative.removesuffix(".py").replace("/", ".")
    source = Source(path, name.removesuffix(".__init__"), len(text.splitlines()))
    package = name.split(".")[:-1]
    tree = ast.parse(text)
    for branch in ast.walk(tree):
        if isinstance(branch, ast.If) and ast.unparse(branch.test) in (
            "TYPE_CHECKING",
            "typing.TYPE_CHECKING",
        ):
            branch.body = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            source.imports.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            parts = package[: len(package) + 1 - node.level] if node.level else []
            if node.module:
                parts.append(node.module)
            for alias in node.names:
                source.imports.append((node.lineno, ".".join([*parts, alias.name])))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in DATABASE_CALLS:
                source.calls.append((node.lineno, node.func.attr))
    return source


# Match comments and literals before scanning statements. Preserve source offsets.
TOKENS = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:(\*/)|\Z)|"""[\s\S]*?(?:(""")|\Z)'
    r"|\x60(?:\\[\s\S]|[^\x60\\])*(\x60)?"
    r"""|"(?:\\[\s\S]|[^"\\\n])*(")?|'(?:\\[\s\S]|[^'\\\n])*(')?"""
)
TS_IMPORT = re.compile(
    r"""\b(?:
        import\b\s*(?!type\b)(?:
            (?:[\w$]+\s*,\s*)?(?:\{[^{};"]*\}|\*\s+as\s+[\w$]+|[\w$]+)\s*\bfrom\s*
        )?
        |export\s*(?:\{[^{};"]*\}|\*(?:\s+as\s+[\w$]+)?)\s*\bfrom\s*
        |require\s*\(\s*
    )(")""",
    re.VERBOSE,
)
JAVA_IMPORT = re.compile(r"\bimport\s+(?:static\s+)?([\w.$]+)\s*;")
DB_CALL = re.compile(r"\.\s*(" + "|".join(sorted(DATABASE_CALLS)) + r")\s*\(")


def other_source(path: str, text: str) -> Source:
    literals: dict[int, str] = {}

    def blank(match: re.Match[str]) -> str:
        value = match.group()
        if value.startswith(("/*", '"""', "\x60")) and not match.lastindex:
            raise SyntaxError("Incomplete block comment or multiline literal.")
        if value[0] in ("'", '"') and not value.startswith('"""'):
            # Only a closing quote creates a usable module specifier.
            if match.lastindex:
                literals[match.start()] = value[1:-1]
            return '"' + " " * (len(value) - 1)
        return " " * len(value)

    code = TOKENS.sub(blank, text)
    breaks = [i for i, char in enumerate(text) if char == "\n"]
    java = path.endswith(".java")
    module = posixpath.splitext(path)[0]
    if java:
        package = re.search(r"\bpackage\s+([\w.]+)\s*;", code)
        module = (package[1] + "." if package else "") + posixpath.basename(module)
    source = Source(path, module, len(text.splitlines()))
    imports = JAVA_IMPORT if java else TS_IMPORT
    for match in imports.finditer(code):
        if not java and match.start(1) not in literals:
            raise SyntaxError("Incomplete module specifier.")
        target = match[1] if java else literals[match.start(1)]
        if not java and target.startswith("."):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            target = re.sub(r"\.(?:tsx?|jsx?)$", "", target)
        elif not java:
            target = "external:" + target
        source.imports.append((bisect_right(breaks, match.start()) + 1, target))
    for match in DB_CALL.finditer(code):
        source.calls.append((bisect_right(breaks, match.start()) + 1, match[1]))
    return source


def read_sources(root: Path) -> tuple[list[Source], list[str], list[str]]:
    sources = []
    skipped = []
    excluded = []
    package_root = root.resolve().name if (root / "__init__.py").is_file() else ""

    def fail(error: OSError) -> None:
        raise error

    for directory, folders, files in os.walk(root, onerror=fail):
        included = []
        for folder in sorted(folders):
            child = Path(directory) / folder
            if folder in SKIP or folder.startswith(".") or child.is_symlink():
                excluded.append(child.relative_to(root).as_posix())
            else:
                included.append(folder)
        folders[:] = included
        for filename in sorted(files):
            file = Path(directory) / filename
            if file.suffix not in LANGUAGES:
                continue
            path = file.relative_to(root).as_posix()
            if (
                file.is_symlink()
                or not file.is_file()
                or file.stat().st_size > MAX_BYTES
            ):
                skipped.append(path)
                continue
            try:
                text = file.read_text(encoding="utf-8-sig")
                if file.suffix == ".py":
                    sources.append(python_source(path, text, package_root))
                else:
                    sources.append(other_source(path, text))
            except (UnicodeError, SyntaxError, RecursionError):
                skipped.append(path)
    return sources, skipped, excluded


def dependencies(sources: list[Source]) -> tuple[dict[str, dict[str, int]], list[str]]:
    modules: dict[tuple[str, str], list[str]] = defaultdict(list)
    for src in sources:
        modules[LANGUAGES[Path(src.path).suffix], src.module].append(src.path)
    graph: dict[str, dict[str, int]] = {src.path: {} for src in sources}
    ambiguous = [path for paths in modules.values() if len(paths) > 1 for path in paths]
    for src in sources:
        language = LANGUAGES[Path(src.path).suffix]
        for line, name in src.imports:
            fallback = (
                name + "/index" if language == "TypeScript" else name.rpartition(".")[0]
            )
            paths = modules.get((language, name)) or modules.get((language, fallback))
            if paths and len(paths) == 1 and paths[0] != src.path:
                graph[src.path].setdefault(paths[0], line)
    return graph, sorted(ambiguous)


def framework_hints(sources: list[Source]) -> list[str]:
    prefixes = {
        "django.": "Django",
        "flask.": "Flask",
        "fastapi.": "FastAPI",
        "mcp.": "MCP",
        "org.springframework.": "Spring",
        "jakarta.persistence.": "Jakarta Persistence",
        "external:@angular/": "Angular",
        "external:@nestjs/": "NestJS",
        "external:react.": "React",
        "external:express.": "Express",
    }
    return sorted(
        {
            framework
            for src in sources
            for _, name in src.imports
            for prefix, framework in prefixes.items()
            if (name + ".").startswith(prefix)
        }
    )


def components(graph: dict[str, dict[str, int]]) -> dict[str, str]:
    """Group mutually reachable files with two iterative depth-first traversals."""
    reverse: dict[str, list[str]] = {path: [] for path in graph}
    for path, targets in graph.items():
        for target in targets:
            reverse[target].append(path)

    seen: set[str] = set()
    order = []
    for path in graph:
        stack = [(path, False)]
        while stack:
            node, finished = stack.pop()
            if finished:
                order.append(node)
            elif node not in seen:
                seen.add(node)
                stack.append((node, True))
                stack.extend((target, False) for target in graph[node])

    groups = {}
    for path in reversed(order):
        pending = [path]
        while pending:
            node = pending.pop()
            if node not in groups:
                groups[node] = path
                pending.extend(reverse[node])
    return groups


def analyze(
    root: Path, args: argparse.Namespace
) -> tuple[list[Finding], dict[str, object]]:
    sources, skipped, excluded = read_sources(root)
    graph, ambiguous = dependencies(sources)
    groups = components(graph)
    included = set(graph)
    if args.changed:
        selected = {Path(path).as_posix() for path in args.changed}
        missing = selected - included
        if missing:
            raise ValueError(f"Unscanned change paths: {sorted(missing)}")
        included = selected.copy()
        for path, targets in graph.items():
            if path in selected:
                included.update(targets)
            if selected.intersection(targets):
                included.add(path)

    rules = {tuple(rule.split(":")) for rule in args.forbid or DEFAULT_LAYERS}
    names = {name for rule in rules for name in rule}
    layers = {
        path: next((p.name for p in Path(path).parents if p.name in names), "")
        for path in graph
    }
    findings = []
    for src in sources:
        path = src.path
        if path not in included:
            continue
        if src.lines > args.max_lines:
            findings.append(Finding(path, 1, "size", str(src.lines)))
        if not any(fnmatchcase(path, pattern) for pattern in args.allow_db):
            for line, method in src.calls:
                findings.append(Finding(path, line, "database-call", method))
        for target, line in graph[path].items():
            if groups[path] == groups[target]:
                findings.append(Finding(path, line, "cycle-edge", target))
            if (layers[path], layers[target]) in rules:
                findings.append(Finding(path, line, "layer", target))
    return sorted(findings), {
        "incomplete": bool(skipped or ambiguous or not sources),
        "languages": Counter(LANGUAGES[Path(s.path).suffix] for s in sources),
        "framework_hints": framework_hints(sources),
        "files_reviewed": len(included),
        "resolved_edges": sum(map(len, graph.values())),
        "skipped": skipped,
        "excluded": excluded,
        "ambiguous": ambiguous,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Source snapshot to review.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--changed",
        action="append",
        help="Review this relative file and direct neighbors. Repeat for more files.",
    )
    mode.add_argument(
        "--base", type=Path, help="Compare with a separate baseline snapshot."
    )
    parser.add_argument(
        "--forbid",
        action="append",
        help="Replace default rules with repeated source:target directory names.",
    )
    parser.add_argument(
        "--allow-db",
        action="append",
        default=[],
        help="Skip database hints for this relative path pattern.",
    )
    parser.add_argument("--max-lines", type=int, default=500)
    args = parser.parse_args()
    if args.max_lines < 1 or any(
        not re.fullmatch(r"[^/:]+:[^/:]+", r) for r in args.forbid or []
    ):
        parser.error("Use positive line limits and source:target rules.")
    if args.base and args.root.resolve() == args.base.resolve():
        parser.error("Use separate base and head snapshots.")
    try:
        findings, coverage = analyze(args.root, args)
        result: dict[str, object] = {
            "mode": "quick" if args.changed else "full",
            "coverage": coverage,
        }
        if args.base:
            previous, baseline = analyze(args.base, args)
            result.update(mode="pr", baseline=baseline)
            existing = Counter(item.key() for item in previous)
            introduced = []
            for item in findings:
                if existing[item.key()]:
                    existing[item.key()] -= 1
                else:
                    introduced.append(item)
            result["existing_count"] = len(findings) - len(introduced)
            findings = introduced
        result["findings"] = [asdict(item) for item in findings]
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
