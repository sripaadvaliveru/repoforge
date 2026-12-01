"""AST analysis: source layout, modules, public API, definition inventory.

Python-only (the competition's three permitted repositories are analysed as
Python where applicable); non-Python layouts degrade to a file inventory with
an explicit note instead of pretending to have parsed them.
"""

from __future__ import annotations

import ast
from pathlib import Path

from repoforge.schemas import ModuleInfo

# Directories that are never the package under analysis.
_NON_SOURCE_DIRS = {"tests", "test", "docs", "vendor", "examples", "build", "dist"}


def detect_source_dirs(root: Path) -> list[str]:
    """Find package roots: ``src/<pkg>`` first, else top-level packages."""
    found: list[str] = []
    src = root / "src"
    if src.is_dir():
        for path in sorted(src.iterdir()):
            if path.is_dir() and (path / "__init__.py").is_file():
                found.append(f"src/{path.name}")
    if not found:
        for path in sorted(root.iterdir()):
            if (
                path.is_dir()
                and (path / "__init__.py").is_file()
                and path.name not in _NON_SOURCE_DIRS
                and not path.name.startswith(".")
            ):
                found.append(path.name)
    return found


def walk_modules(
    root: Path, source_dirs: list[str]
) -> tuple[list[ModuleInfo], list[str], int, int, list[str]]:
    """Parse every source file. Returns (modules, definitions, files, loc, notes)."""
    modules: list[ModuleInfo] = []
    definitions: set[str] = set()
    files = 0
    loc = 0
    notes: list[str] = []

    for source_dir in source_dirs:
        base = root / source_dir
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError) as e:
                notes.append(f"skipped {rel}: {e}")
                continue

            files += 1
            loc += len(text.splitlines())

            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError as e:
                notes.append(f"skipped {rel}: syntax error at line {e.lineno}")
                continue

            doc = (ast.get_docstring(tree) or "").strip()
            classes: list[str] = []
            functions: list[str] = []
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    classes.append(node.name)
                    definitions.add(node.name)
                    for member in node.body:
                        if isinstance(
                            member, (ast.FunctionDef, ast.AsyncFunctionDef)
                        ):
                            definitions.add(f"{node.name}.{member.name}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    functions.append(node.name)
                    definitions.add(node.name)

            # Dotted name is relative to the package root's parent, so a
            # ``src/<pkg>/mod.py`` layout yields ``<pkg>.mod`` (src is not a
            # package), while a top-level package keeps its own name.
            package_root = (root / source_dir).parent
            dotted = path.relative_to(package_root).with_suffix("").as_posix()
            dotted = dotted.replace("/", ".")
            if dotted.endswith(".__init__"):
                dotted = dotted[: -len(".__init__")]
            modules.append(
                ModuleInfo(
                    name=dotted,
                    path=rel,
                    docstring=doc[:300] or None,
                    classes=classes,
                    functions=functions,
                    public_api=[n for n in classes + functions if not n.startswith("_")],
                )
            )

    return modules, sorted(definitions), files, loc, notes
