"""Documentation extraction: file inventory, heading outline, behaviours.

The heading outline is what tells the discovery phase which behaviours already
exist, so a candidate that restates a documented feature can be rejected
before any LLM novelty judgement is spent on it.
"""

from __future__ import annotations

import re
from pathlib import Path

RST_UNDERLINE_CHARS = set("=-~^\"'#*+:")
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_MAX_HEADING_LEN = 90
_MAX_BEHAVIOURS = 60

_DOCS_GLOBS = ("README*", "CHANGELOG*", "CHANGES*", "CONTRIBUTING*")


def _doc_files(root: Path) -> list[Path]:
    files: list[Path] = []
    docs = root / "docs"
    if docs.is_dir():
        files.extend(
            p
            for p in sorted(docs.rglob("*"))
            if p.suffix.lower() in {".rst", ".md", ".txt"} and p.is_file()
        )
    for pattern in _DOCS_GLOBS:
        files.extend(p for p in sorted(root.glob(pattern)) if p.is_file())
    return files


def _headings(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    found: list[str] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or len(stripped) > _MAX_HEADING_LEN:
            continue

        md = _MD_HEADING.match(stripped)
        if md:
            found.append(md.group(2).strip())
            continue

        # reStructuredText: the heading is the line *above* an underline.
        # Real-world files sometimes under-run the title by a character or two
        # (docutils only warns), so the length relation is advisory; list
        # items followed by a rule are rejected explicitly.
        if i + 1 < len(lines):
            underline = lines[i + 1].strip()
            is_rule = (
                len(underline) >= 3
                and set(underline) <= RST_UNDERLINE_CHARS
                and len(set(underline)) <= 2
            )
            looks_like_item = stripped[:2] in {"* ", "- ", "+ "} or stripped[:1].isdigit()
            if (
                is_rule
                and not set(stripped) <= RST_UNDERLINE_CHARS
                and (len(underline) >= len(stripped) or not looks_like_item)
            ):
                found.append(stripped)
    return found


def extract_docs(root: Path) -> tuple[list[str], list[str], list[str]]:
    """Returns (files, file-qualified outline, unique behaviour headings)."""
    files = _doc_files(root)
    rel_files = [p.relative_to(root).as_posix() for p in files]

    outline: list[str] = []
    behaviours: list[str] = []
    seen: set[str] = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        for heading in _headings(path):
            outline.append(f"{rel}: {heading}")
            if heading not in seen and len(behaviours) < _MAX_BEHAVIOURS:
                seen.add(heading)
                behaviours.append(heading)

    return rel_files, outline, behaviours


def read_dependencies(root: Path) -> list[str]:
    """Declared runtime dependencies from pyproject.toml, if present."""
    import tomllib

    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError):
        return []
    deps = data.get("project", {}).get("dependencies", [])
    return [d for d in deps if isinstance(d, str)]
