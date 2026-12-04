"""Generation prompts: instruction, solution patch, feature tests.

All repository facts arrive at runtime from the knowledge base, the approved
candidate spec and the actual source files; nothing here names a feature.
"""

from __future__ import annotations

import ast
import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from repoforge.config import optional
from repoforge.schemas import FeatureCandidate, RepoAnalysis


def _env_int(name: str, default: int) -> int:
    try:
        return int(optional(name) or default)
    except ValueError:
        return default


# Prompt budgets are configuration (see .env.example): smaller values let
# low-context/free models run, at the cost of showing fewer source lines.
_MAX_SOURCE_CHARS = _env_int("GEN_MAX_SOURCE_CHARS", 300_000)  # total across files
_MAX_SINGLE_FILE_CHARS = _env_int("GEN_MAX_SINGLE_FILE_CHARS", 120_000)  # one file
_MAX_TEST_EXCERPT_LINES = _env_int("GEN_MAX_TEST_EXCERPT_LINES", 120)
# Below this many chars for a file we fall back to a plain head slice; above
# it we pick definitions by relevance so the edit sites are more likely to
# appear than an arbitrary prefix would give.
_RELEVANCE_EXCERPT_BELOW = 160_000

_INSTRUCTION_SYSTEM = (
    "You are a senior software engineer writing a precise feature specification "
    "for another engineer who sees ONLY the document you produce. The document "
    "must read as a standalone feature request: never mention hidden tests, "
    "patches, an oracle, a factory, or the evaluation process."
)


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when",
    "which", "will", "should", "must", "can", "may", "are", "was", "were",
    "has", "have", "had", "its", "their", "then", "than", "also", "such",
    "using", "use", "used", "new", "add", "adds", "added", "allow", "allows",
    "allowing", "feature", "features", "value", "values", "user", "users",
    "one", "two", "same", "only", "more", "most", "all", "any", "each",
}


def _words(text: str) -> set[str]:
    found = re.findall(r"[A-Za-z][A-Za-z0-9]*", text.lower())
    return {w for w in found if len(w) >= 3 and w not in _STOPWORDS}


def _keywords(spec: FeatureCandidate) -> set[str]:
    """Identifier-ish words that tell us which definitions matter."""
    return _words(" ".join([spec.title, spec.summary, spec.motivation, *spec.api_surface]))


def _surface_words(spec: FeatureCandidate) -> set[str]:
    """Words naming the public API to change - the strongest relevance signal."""
    return _words(" ".join(spec.api_surface))


@dataclass
class _Block:
    start: int  # 1-based, inclusive
    end: int  # 1-based, inclusive
    score: int


def _parts(name: str) -> set[str]:
    return {p for p in re.split(r"[^a-z0-9]+", name.lower()) if p}


def _block_score(
    name: str, doc: str | None, body: str, keywords: set[str], surface: set[str]
) -> int:
    parts = _parts(name)
    # A definition named by the API surface is where the edit belongs: rank it
    # far above blocks that merely mention the feature vocabulary in prose.
    score = 16 * len(parts & surface) + 4 * len(parts & keywords)
    doc_words = set(re.findall(r"[a-z][a-z0-9]+", (doc or "").lower()))
    score += 2 * len(doc_words & keywords)
    low = body.lower()
    score += sum(min(low.count(word), 4) for word in keywords)
    return score


def _node_span(node: ast.AST) -> tuple[int, int]:
    start = min(
        [node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]
    )
    return start, node.end_lineno


def _node_text(node: ast.AST, lines: list[str]) -> str:
    start, end = _node_span(node)
    return "\n".join(lines[start - 1 : end])


def _def_blocks(
    node: ast.AST,
    lines: list[str],
    keywords: set[str],
    surface: set[str],
    strong_surface: set[str] | None = None,
) -> list[_Block]:
    strong_surface = surface if strong_surface is None else strong_surface
    start, end = _node_span(node)
    if isinstance(node, ast.ClassDef):
        doc = ast.get_docstring(node) or ""
        doc_end = node.body[0].end_lineno if (
            node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ) else node.lineno
        methods = [
            n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        header = "\n".join(lines[start - 1 : doc_end])
        class_score = _block_score(node.name, doc, header, keywords, surface)
        blocks = [_Block(start, doc_end, class_score)]
        if len(methods) <= 3:
            # Small class: cheaper to show it whole than to splice methods.
            body = _node_text(node, lines)
            return [_Block(start, end, _block_score(node.name, doc, body, keywords, surface))]
        # Constructors of the classes named by the API surface are where new
        # public attributes/parameters belong: show them even when other
        # methods score higher.
        surface_class = bool(_parts(node.name) & strong_surface)
        for method in methods:
            m_start, m_end = _node_span(method)
            m_body = "\n".join(lines[m_start - 1 : m_end])
            m_doc = ast.get_docstring(method) or ""
            score = _block_score(method.name, m_doc, m_body, keywords, surface)
            if method.name in {"__init__", "__new__"}:
                score += 500 if surface_class else 15
            blocks.append(_Block(m_start, m_end, score))
        return blocks
    body = _node_text(node, lines)
    doc = ast.get_docstring(node) or "" if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef)
    ) else ""
    name = getattr(node, "name", "")
    return [_Block(start, end, _block_score(name, doc, body, keywords, surface))]


def _trim_to_relevance(
    text: str,
    keywords: set[str],
    surface: set[str],
    budget: int,
    strong_surface: set[str] | None = None,
) -> str:
    """Keep the header plus the highest-scoring definitions within *budget*.

    Whole definitions named by the API surface are preferred: a complete class
    shows existing constructors and call sites, which is what a patch needs.
    Only when one does not fit do we fall back to its individual methods.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text[:budget] + f"\n... (truncated at {budget} chars) ...\n"
    lines = text.splitlines()
    defs = [
        n for n in tree.body
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if not defs:
        return text[:budget] + f"\n... (truncated at {budget} chars) ...\n"

    first_def = min(
        [n.lineno for n in defs]
        + [d.lineno for n in defs for d in getattr(n, "decorator_list", [])]
    )
    header = "\n".join(lines[: first_def - 1])
    chunks = [header]
    used = len(header)

    def span_len(block: _Block) -> int:
        return sum(len(lines[i - 1]) + 1 for i in range(block.start, block.end + 1))

    def overlaps(block: _Block, chosen: list[_Block]) -> bool:
        return any(not (block.end < c.start or block.start > c.end) for c in chosen)

    chosen: list[_Block] = []
    # Pass 1: whole definitions, API-surface-named first. A single large class
    # must not consume the whole budget: when the file has several relevant
    # classes (e.g. Command and Group), show the small ones whole and fall back
    # to per-method blocks for the big ones so both stay visible.
    fair_share = max(2_000, budget // 2)
    ranked = sorted(
        defs,
        key=lambda node: (
            0 if _parts(getattr(node, "name", "")) & surface else 1,
            -_block_score(
                getattr(node, "name", ""),
                ast.get_docstring(node) or "",
                _node_text(node, lines),
                keywords,
                surface,
            ),
            node.lineno,
        ),
    )
    for node in ranked:
        name = getattr(node, "name", "")
        score = _block_score(
            name,
            ast.get_docstring(node) or "",
            _node_text(node, lines),
            keywords,
            surface,
        )
        if score <= 0:
            continue
        start, end = _node_span(node)
        block = _Block(start, end, score)
        if span_len(block) > fair_share:
            continue  # too big to monopolise the budget; use methods instead
        if used + span_len(block) <= budget:
            chosen.append(block)
            used += span_len(block)

    # Pass 2: fill the remaining budget with individual definitions/methods.
    candidates = [
        b
        for n in defs
        for b in _def_blocks(n, lines, keywords, surface, strong_surface)
    ]
    candidates.sort(key=lambda b: (-b.score, b.start))
    for block in candidates:
        if block.score <= 0 or overlaps(block, chosen):
            continue
        if used + span_len(block) > budget:
            continue
        chosen.append(block)
        used += span_len(block)

    chosen.sort(key=lambda b: b.start)
    cursor = first_def
    for block in chosen:
        if block.start > cursor:
            chunks.append(f"\n... (lines {cursor}-{block.start - 1} omitted) ...\n")
        chunks.append("\n".join(lines[block.start - 1 : block.end]))
        cursor = block.end + 1
    if cursor <= len(lines):
        chunks.append(f"\n... (lines {cursor}-{len(lines)} omitted) ...\n")
    out = "\n".join(chunks)
    if len(out) > budget:
        # Omission markers pushed us over: hard-cut so the caller's budget holds.
        suffix = "\n... (truncated) ...\n"
        out = out[: max(budget - len(suffix), 0)] + suffix
    return out


def _source_excerpt(
    root: Path,
    rel_paths: list[str],
    keywords: set[str],
    surface: set[str],
    strong_surface: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Contents of the files the feature is likely to touch.

    Files are shown in full while they fit the budget. Larger files are cut
    down to the definitions that best match the feature's own vocabulary so a
    small-context model still sees the code it is being asked to change.
    """
    chunks: list[str] = []
    used: list[str] = []
    total = 0
    for rel in rel_paths:
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        budget = min(_MAX_SINGLE_FILE_CHARS, _MAX_SOURCE_CHARS - total)
        if len(text) > budget:
            if budget < _RELEVANCE_EXCERPT_BELOW:
                text = _trim_to_relevance(
                    text, keywords, surface, budget, strong_surface
                )
            else:
                # Keep the head of the file: the model needs real context lines,
                # an empty "(truncated)" marker would make git apply impossible.
                text = (
                    text[:budget]
                    + f"\n... (truncated at {budget} chars) ...\n"
                )
        if total + len(text) > _MAX_SOURCE_CHARS:
            chunks.append(f"\n--- {rel} (omitted: source budget reached) ---\n")
            break
        chunks.append(f"\n--- {rel} ---\n{text}")
        used.append(rel)
        total += len(text)
    return "".join(chunks), used


def _existing_test_excerpt(root: Path, kb: RepoAnalysis) -> str:
    for rel in kb.test_inventory.files:
        path = root / rel
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        excerpt = "\n".join(lines[:_MAX_TEST_EXCERPT_LINES])
        return f"--- existing test file {rel} (style reference) ---\n{excerpt}"
    return "(no existing test file available for style reference)"


def strip_code_fences(text: str) -> str:
    """Drop ``` fences the model may add despite instructions.

    Always returns LF-only content ending in exactly one newline: task files
    must be byte-LF (Linux image), even though the factory runs on Windows.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped + "\n"
    lines = stripped.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip() + "\n"


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$")


def _dedupe_diff_sections(text: str) -> str:
    """Keep the first diff section per file.

    Models sometimes repeat the whole patch (with drifting offsets) when they
    run out of output budget; only the first copy is complete and coherent, so
    later duplicates would make ``git apply`` fail.
    """
    lines = text.split("\n")
    preamble: list[str] = []
    sections: list[tuple[str | None, list[str]]] = []
    current: list[str] | None = None
    current_path: str | None = None
    for line in lines:
        if line.startswith("diff --git "):
            match = _DIFF_HEADER_RE.match(line)
            current_path = match.group(2) if match else None
            current = [line]
            sections.append((current_path, current))
        elif current is None:
            preamble.append(line)
        else:
            current.append(line)

    seen: set[str] = set()
    kept: list[str] = []
    for path, body in sections:
        key = path or f"__anon_{len(seen)}"
        if path is not None and path in seen:
            continue
        seen.add(key)
        kept.extend(body)
    return "\n".join(preamble + kept)


def repair_unified_diff(text: str) -> str:
    """Recompute hunk line counts and offsets in a model-written diff.

    Models routinely miscount ``@@ -a,b +c,d @@``; git then rejects the file as
    corrupt even though the edits are fine. Counting the actual body lines is
    deterministic, so do it here instead of burning another model call.
    """
    text = _dedupe_diff_sections(text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    delta = 0
    while i < len(lines):
        line = lines[i]
        match = _HUNK_RE.match(line)
        out.append(line)
        i += 1
        if not match:
            continue
        old_start = int(match.group(1))
        body: list[str] = []
        while i < len(lines):
            candidate = lines[i]
            if _HUNK_RE.match(candidate) or candidate.startswith("diff --git "):
                break
            if (
                candidate.startswith("--- ")
                and i + 1 < len(lines)
                and lines[i + 1].startswith("+++ ")
            ):
                break
            if candidate == "":
                i += 1  # unknown blank line: drop rather than corrupt the hunk
                continue
            if candidate[0] in " +-\\":
                body.append(candidate)
                i += 1
                continue
            break
        old = sum(1 for b in body if b[0] in " -")
        new = sum(1 for b in body if b[0] in " +")
        new_start = max(old_start + delta, 0)
        out[-1] = f"@@ -{old_start},{old} +{new_start},{new} @@{match.group(5)}"
        out.extend(body)
        delta += new - old
    result = "\n".join(out)
    if result and not result.endswith("\n"):
        # git treats a patch whose last line has no newline as corrupt.
        result += "\n"
    return result


# --- search/replace edits -----------------------------------------------------
#
# Asks the model for short, exact SEARCH/REPLACE blocks instead of a unified
# diff. We locate each SEARCH in the real file and build the diff ourselves, so
# hunk headers and context are always correct even when the model cannot
# reproduce long runs of source verbatim.


class EditError(ValueError):
    """A model reply did not contain applicable edit blocks."""


_SEARCH_MARK = re.compile(r"^\s*<<<<<<<\s*SEARCH\s*$")
_REPLACE_MARK = re.compile(r"^\s*=======\s*$")
_END_MARK = re.compile(r"^\s*>>>>>>>\s*REPLACE\s*$")
_FILE_MARK = re.compile(r"^\s*FILE:\s*(.+?)\s*$")
_SYMBOL_MARK = re.compile(r"^\s*SYMBOL:\s*(.+?)\s*$")


def parse_edits(text: str) -> list[tuple[str, str | None, str, str]]:
    """Parse ``FILE: path`` / ``SYMBOL: Class.method`` + edit blocks."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    edits: list[tuple[str, str | None, str, str]] = []
    path: str | None = None
    symbol: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        file_match = _FILE_MARK.match(line)
        if file_match:
            path = file_match.group(1).strip().strip("`\"'")
            symbol = None
            i += 1
            continue
        symbol_match = _SYMBOL_MARK.match(line)
        if symbol_match:
            symbol = symbol_match.group(1).strip().strip("`\"'")
            i += 1
            continue
        if _SEARCH_MARK.match(line):
            if path is None:
                raise EditError("SEARCH block appeared before any 'FILE:' line")
            i += 1
            search: list[str] = []
            while i < len(lines) and not _REPLACE_MARK.match(lines[i]):
                if _END_MARK.match(lines[i]):
                    raise EditError("SEARCH block is missing its '=======' separator")
                search.append(lines[i])
                i += 1
            if i >= len(lines):
                # Output budget ran out mid-block: keep the complete blocks
                # already parsed rather than discarding a usable partial reply.
                if edits:
                    break
                raise EditError("reply was truncated inside a SEARCH block")
            i += 1
            replace: list[str] = []
            while i < len(lines) and not _END_MARK.match(lines[i]):
                replace.append(lines[i])
                i += 1
            if i >= len(lines):
                if edits:
                    break
                raise EditError("reply was truncated inside a REPLACE block")
            i += 1
            if not any(s.strip() for s in search):
                raise EditError("empty SEARCH block")
            edits.append((path, symbol, "\n".join(search), "\n".join(replace)))
            continue
        i += 1
    return edits


def _line_offsets(lines: list[str]) -> list[int]:
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    return offsets


def _symbol_span(content: str, symbol: str) -> tuple[int, int] | None:
    """Char span of ``Class.method`` (or a top-level name), or None."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return None
    node: ast.AST | None = None
    body: list[ast.stmt] = list(tree.body)
    for part in symbol.split("."):
        node = next(
            (
                n
                for n in body
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == part
            ),
            None,
        )
        if node is None:
            return None
        body = list(node.body) if isinstance(node, ast.ClassDef) else []
    assert node is not None
    start_line = min(
        [node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]
    )
    assert getattr(node, "end_lineno", None) is not None
    offsets = _line_offsets(content.split("\n"))
    return offsets[start_line - 1], offsets[node.end_lineno] - 1


def _find_span(
    content: str, search: str, within: tuple[int, int] | None = None
) -> tuple[int, int] | None:
    """Return the (start, end) char span of *search* in *content*.

    Exact match first, then a trailing-whitespace-insensitive line match, then a
    conservative fuzzy window (>=70% of lines equal after ``strip()``) so a
    model that slightly misquotes a long excerpt still lands on the right code.
    *within* restricts the search to a symbol's char range.
    """
    base = 0
    if within is not None:
        base, upper = within
        content = content[base:upper]

    index = content.find(search)
    if index >= 0:
        return base + index, base + index + len(search)

    haystack = content.split("\n")
    wanted = [line.rstrip() for line in search.split("\n")]
    width = len(wanted)
    offsets = _line_offsets(haystack)
    for start in range(len(haystack) - width + 1):
        if [line.rstrip() for line in haystack[start : start + width]] == wanted:
            return base + offsets[start], base + offsets[start + width] - 1

    # Blank-line-insensitive: small models routinely drop blank lines when
    # copying an excerpt. Match the non-blank lines in order and map the span
    # back onto the real file (blank lines inside are consumed).
    h_nonblank = [i for i, line in enumerate(haystack) if line.strip()]
    w_nonblank = [i for i, line in enumerate(wanted) if line.strip()]
    if len(w_nonblank) >= 2:
        h_norm = [haystack[i].strip() for i in h_nonblank]
        w_norm = [wanted[i].strip() for i in w_nonblank]
        for start in range(len(h_norm) - len(w_norm) + 1):
            if h_norm[start : start + len(w_norm)] == w_norm:
                first = h_nonblank[start]
                last = h_nonblank[start + len(w_norm) - 1]
                if last - first + 1 == len(w_norm):
                    continue  # already handled by the exact line match
                return base + offsets[first], base + offsets[last + 1] - 1

    if width < 2:
        return None
    normalized = [line.strip() for line in haystack]
    target = [line.strip() for line in wanted]
    matcher = difflib.SequenceMatcher(None, normalized, target, autojunk=False)
    block = matcher.find_longest_match(0, len(normalized), 0, len(target))
    if block.size < max(2, (width + 1) // 2):
        return None
    start = block.a - block.b
    if start < 0 or start + width > len(haystack):
        return None
    # This window is what the splice replaces, so its boundaries must be the
    # search's boundaries. A window ending on a *different* definition swallows
    # the real header and leaves the replacement followed by an orphaned body
    # (a syntax error). Interior lines may differ slightly - a word changed -
    # but never wholesale: stitching lines the model found across an omission
    # marker must be rejected and reported instead of applied.
    if normalized[start] != target[0] or normalized[start + width - 1] != target[-1]:
        return None
    matched = 0
    for i in range(width):
        if normalized[start + i] == target[i]:
            matched += 1
            continue
        if difflib.SequenceMatcher(None, target[i], normalized[start + i]).ratio() < 0.6:
            return None
    if matched / width < 0.7:
        return None
    return base + offsets[start], base + offsets[start + width] - 1


def _split_edit(search: str, replace: str) -> list[tuple[str, str]]:
    """Split one SEARCH/REPLACE pair into minimal edits, one per change.

    A model often quotes a whole class to add a parameter. The unused lines are
    equal in SEARCH and REPLACE, so dropping them leaves small, unambiguous
    snippets without the model having to be terse.
    """
    old = search.split("\n")
    new = replace.split("\n")
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    regions: list[tuple[int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if regions and i1 <= regions[-1][1] and j1 <= regions[-1][3]:
            prev = regions[-1]
            regions[-1] = (prev[0], max(prev[1], i2), prev[2], max(prev[3], j2))
        else:
            regions.append((i1, i2, j1, j2))
    if not regions:
        return []

    context = 2
    parts: list[tuple[str, str]] = []
    for i1, i2, j1, j2 in regions:
        before = min(context, i1, j1)
        after = min(context, len(old) - i2, len(new) - j2)
        parts.append(
            (
                "\n".join(old[i1 - before : i2 + after]),
                "\n".join(new[j1 - before : j2 + after]),
            )
        )
    return parts


def _unified_file_diff(path: str, old: str, new: str) -> str:
    diff = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
        )
    )
    if not diff:
        return ""
    return "\n".join([f"diff --git a/{path} b/{path}", *diff]) + "\n"


def edits_to_patch(root: Path, text: str) -> str:
    """Turn SEARCH/REPLACE edit blocks into a unified diff for *root*.

    Raises :class:`EditError` with an actionable message when a SEARCH snippet
    cannot be found, so the generator can feed it back to the model.
    """
    edits = parse_edits(text)
    if not edits:
        raise EditError(
            "no edit blocks found - reply with 'FILE: <path>' followed by "
            "'<<<<<<< SEARCH' ... '=======' ... '>>>>>>> REPLACE' blocks"
        )

    counts: dict[tuple[str | None, str, str], int] = {}
    for rel_path, symbol, search, replace in edits:
        key = (symbol, search, replace)
        counts[key] = counts.get(key, 0) + 1
    if max(counts.values()) >= 3:
        raise EditError(
            "reply is looping: the same edit block repeats "
            f"{max(counts.values())} times - output each edit exactly once"
        )

    # Collapse occasional duplicate blocks while preserving order.
    deduped: list[tuple[str, str | None, str, str]] = []
    seen_edits: set[tuple[str, str | None, str, str]] = set()
    for edit in edits:
        if edit in seen_edits:
            continue
        seen_edits.add(edit)
        deduped.append(edit)
    edits = deduped

    originals: dict[str, str] = {}
    current: dict[str, str] = {}
    order: list[str] = []
    by_file: dict[str, list[tuple[str | None, str, str]]] = {}
    for rel_path, symbol, search, replace in edits:
        if rel_path not in by_file:
            target = (root / rel_path).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError as e:
                raise EditError(f"path escapes the repository: {rel_path}") from e
            if not target.is_file():
                raise EditError(f"file does not exist: {rel_path}")
            originals[rel_path] = target.read_text(encoding="utf-8")
            current[rel_path] = originals[rel_path]
            order.append(rel_path)
            by_file[rel_path] = []
        by_file[rel_path].append((symbol, search, replace))

    for rel_path in order:
        content = current[rel_path]
        # Resolve every edit against the original file, then drop the ones that
        # overlap (models sometimes send both an incremental edit and a full
        # method rewrite; the larger span supersedes the smaller one).
        candidates: list[tuple[int, int, str]] = []
        for symbol, search, replace in by_file[rel_path]:
            pieces = _split_edit(search, replace)
            if not pieces:
                raise EditError(f"no change detected in the edit block for {rel_path}")
            # Resolve the symbol once. When it names real code, the edit must
            # land inside it (or its enclosing class); searching the whole file
            # would let a hallucinated snippet silently patch a look-alike
            # method in an unrelated class.
            within = _symbol_span(content, symbol) if symbol else None
            scoped = within is not None
            if within is None and symbol and "." in symbol:
                within = _symbol_span(content, symbol.rsplit(".", 1)[0])
                scoped = within is not None
            for piece_search, piece_replace in pieces:
                span = _find_span(content, piece_search, within)
                if span is None and symbol and "." in symbol and scoped:
                    # A block may mix a method edit with a class-level edit.
                    class_span = _symbol_span(content, symbol.rsplit(".", 1)[0])
                    if class_span is not None:
                        span = _find_span(content, piece_search, class_span)
                if span is None and (piece_search, piece_replace) != (search, replace):
                    # Minimal context can be too short to be unique; retry the
                    # model's original excerpt before giving up.
                    span = _find_span(content, search, within)
                    if span is None and not scoped:
                        span = _find_span(content, search)
                    if span is not None:
                        piece_replace = replace
                if span is None:
                    snippet = "\n".join(piece_search.split("\n")[:4])
                    where = f" in {symbol}" if symbol else ""
                    # The model cannot fix a misquote it cannot see: when the
                    # symbol resolved, quote the real body back so the retry
                    # copies the file instead of its memory of the file.
                    actual = ""
                    if within is not None:
                        real = content[within[0] : within[1]].splitlines()
                        if len(real) > 70:
                            real = [
                                *real[:35],
                                "...",
                                *real[-35:],
                            ]
                        actual = (
                            "\nActual content of this definition (copy from "
                            f"here, verbatim):\n" + "\n".join(real)
                        )
                    raise EditError(
                        f"SEARCH snippet not found{where} in {rel_path} (copy it "
                        f"verbatim, including indentation):\n{snippet}{actual}"
                    )
                candidates.append((span[0], span[1], piece_replace))

        kept: list[tuple[int, int, str]] = []
        for start, end, replacement in sorted(
            candidates, key=lambda c: (c[0], -(c[1] - c[0]))
        ):
            overlapping = [k for k in kept if not (end <= k[0] or start >= k[1])]
            if not overlapping:
                kept.append((start, end, replacement))
                continue
            # Keep the widest edit in an overlap cluster: it usually replaces
            # the smaller one wholesale.
            if all(start <= k[0] and end >= k[1] for k in overlapping):
                kept = [k for k in kept if k not in overlapping]
                kept.append((start, end, replacement))
            else:
                continue

        updated = content
        for start, end, replacement in sorted(kept, key=lambda c: c[0], reverse=True):
            updated = updated[:start] + replacement + updated[end:]
        current[rel_path] = updated

    for rel_path in order:
        if not rel_path.endswith(".py"):
            continue
        try:
            ast.parse(current[rel_path])
        except SyntaxError as e:
            raise EditError(
                f"edits produced invalid Python in {rel_path}: {e.msg} "
                f"(line {e.lineno})"
            ) from e

    patches = [
        _unified_file_diff(rel_path, originals[rel_path], current[rel_path])
        for rel_path in order
    ]
    patch = "".join(patches)
    if not patch:
        raise EditError("edits produced no changes")
    return patch


# --- instruction --------------------------------------------------------------


def instruction_messages(
    spec: FeatureCandidate, kb: RepoAnalysis, feedback: str = ""
) -> list[dict[str, str]]:
    user = f"""Write the instruction.md for a NEW feature task in {kb.repository}.

Feature candidate (approved by human review):
- title: {spec.title}
- summary: {spec.summary}
- motivation: {spec.motivation}
- public API to introduce: {', '.join(spec.api_surface)}
- files likely touched: {', '.join(spec.files_affected)}
- novelty evidence (the feature does NOT exist yet): {spec.novelty_evidence}

Repository context:
- language: {kb.language}, commit: {kb.commit}, {kb.python_files} files / {kb.lines_of_code} lines
- modules: {', '.join(m.path for m in kb.modules)}
- existing behaviours (must keep working): {'; '.join(kb.existing_behaviors[:25])}

Document requirements (Markdown, these exact sections):
# <title>
## Background   - what the library does today and why this feature is missing
## Objective    - one paragraph: what the engineer must make work
## Requirements - numbered, testable statements of observable behaviour
## Expected behaviour - concrete examples of inputs/outputs the tests will check
## Constraints  - no new third-party dependencies; the full existing test suite
                 must keep passing; do not delete/skip/weaken existing tests;
                 follow the codebase's style; keep the change localized
## Acceptance criteria - numbered checklist a reviewer can verify

Rules:
- The reader sees ONLY this file: fully specify behaviour, names, defaults,
  edge cases and error handling as a standalone specification.
- Specify behaviour observably through the public API; do not dictate internal
  implementation beyond the named public surface.
- Requirements must be precise enough that independent implementations agree.
- Describe invocation exactly as the framework parses arguments: a Group
  selects subcommands by name/alias, while a standalone top-level command is
  entered directly and does NOT receive its own name as an argument. State
  explicitly which public API performs name lookup; do not write examples that
  pass a top-level command's own name or alias as an argument to it.
- Never mention that the change is small or that tests exist elsewhere.
{('Previous attempt failed; fix these problems in the specification: ' + feedback) if feedback else ''}
"""
    return [
        {"role": "system", "content": _INSTRUCTION_SYSTEM},
        {"role": "user", "content": user},
    ]


# --- solution -----------------------------------------------------------------


def solution_messages(
    spec: FeatureCandidate,
    kb: RepoAnalysis,
    instruction: str,
    root: Path,
    feedback: str = "",
) -> list[dict[str, str]]:
    existing = [p for p in spec.files_affected if (root / p).is_file()]
    # A new top-level name must be reachable as ``from pkg import Name``, so
    # show the package __init__ (small, and it would never fit after a large
    # module). An attribute API (``Option.group``) is added to an existing
    # class - no export, and showing it would only crowd the real file.
    needs_export = any("." not in s for s in spec.api_surface)
    inits: list[str] = []
    for rel in existing:
        init = (Path(rel).parent / "__init__.py").as_posix()
        if init not in inits and init not in existing and (root / init).is_file():
            inits.append(init)
    if needs_export:
        existing = inits + existing
    # The instruction names the classes/behaviours the change touches, so its
    # vocabulary is a strong relevance signal alongside the candidate API.
    keywords = _keywords(spec) | _words(instruction)
    surface = _surface_words(spec) | _words(instruction)
    source, used = _source_excerpt(
        root,
        existing or [m.path for m in kb.modules[:6]],
        keywords,
        surface,
        strong_surface=_surface_words(spec),
    )
    user = f"""Implement the feature below by editing the files shown, for
{kb.repository} at commit {kb.commit}.

## instruction.md
{instruction}

## candidate API surface
{chr(10).join('- ' + s for s in spec.api_surface)}

## source files{f" ({', '.join(used)})" if used else ''}
{source}

Rules:
- Output ONLY edit blocks, in exactly this format (one or more blocks):

FILE: src/click/core.py
SYMBOL: Class.method
<<<<<<< SEARCH
<existing lines copied verbatim from the source above>
=======
<the same lines with your change applied>
>>>>>>> REPLACE

- SYMBOL names the definition you are changing (``Command.__init__``,
  ``Group.get_command``, or a top-level function). It scopes the edit; omit it
  only when the change is outside any definition.
- Be extremely terse. Your ENTIRE reply must stay under 100 lines: there is a
  hard output limit and a truncated reply is unusable.
- SEARCH must be the smallest contiguous run that identifies the edit: at most
  3 lines, copied exactly (including indentation). NEVER quote a docstring, a
  whole class, or a whole function. REPLACE repeats those lines with the change.
- Do not write comments or explanations anywhere; output code only.
- To add lines, pick a nearby unique line as SEARCH and repeat it unchanged in
  REPLACE together with the new lines.
- Source may contain markers like "... (lines 40-90 omitted) ...". Those are
  not file content: never copy a marker, and never rely on lines across one.
- Change existing definitions in place. If the source already shows a class's
  ``__init__`` or a method, edit that one; never add a second definition with
  the same name.
- Touch only the files shown (or the minimal set needed), no unrelated changes,
  no test files, no metadata/version churn.
- If you introduce a new public class, function or constant, also export it
  from the package ``__init__.py`` that re-exports sibling public names, so
  ``from <package> import Name`` works.
- Implement every requirement of the instruction, including edge cases.
- The public API receives real runtime types - a command line hands you a raw
  ``str`` before any conversion. Trace the instruction's examples through your
  code: every one must produce the stated result. Never short-circuit the
  required transformation with a type guard that hands the input back unchanged.
- No new third-party dependencies.
{('Your previous attempt failed validation: ' + feedback) if feedback else ''}
"""
    return [
        {
            "role": "system",
            "content": (
                "You make minimal, correct source edits. Reply with terse "
                "SEARCH/REPLACE blocks only - never restate unchanged code, "
                "never repeat a block, never narrate or think out loud. Stop "
                "as soon as the edits are written."
            ),
        },
        {"role": "user", "content": user},
    ]


# --- feature tests -------------------------------------------------------------


def test_messages(
    spec: FeatureCandidate,
    kb: RepoAnalysis,
    instruction: str,
    root: Path,
    feedback: str = "",
) -> list[dict[str, str]]:
    user = f"""Write a pytest file that verifies the feature specified below in
{kb.repository}.

## instruction.md
{instruction}

## public API the tests may use
{chr(10).join('- ' + s for s in spec.api_surface)}

## existing test style
{_existing_test_excerpt(root, kb)}

Rules:
- Output ONLY Python source for one file (no fences, no commentary).
- Use only the library's public API and the test helpers shown above.
- Cover EVERY requirement and acceptance criterion in the instruction,
  including edge cases and error cases: aim for 8-15 focused tests.
- Every test MUST fail on the untouched base commit (the feature does not
  exist yet) and pass once the feature is implemented correctly.
- Do NOT test merely that a new keyword argument or attribute raises TypeError
  or AttributeError: on the base commit the unknown keyword already raises
  TypeError, so that test passes without the feature. Assert new observable
  behaviour instead.
- Invoke behaviour exactly the way the framework dispatches it. For Click,
  name/alias resolution happens when a Group looks up a SUBCOMMAND, so nest the
  aliased command in a Group and invoke the group with the alias:
      @click.group()
      def cli(): ...
      @cli.command(name="list", aliases=["ls"])
      def list_cmd(): ...
      runner.invoke(cli, ["ls"])          # right
  Never pass a command's own name or alias as an argument to a standalone
  (top-level) Command: ``runner.invoke(cmd, ["ls"])`` sends "ls" to cmd as a
  parameter, not as a command selection, and a top-level group's own alias is
  likewise not an argument to it. To test a Group alias, nest that group in an
  outer Group and invoke the outer group with the inner alias.
- Always invoke through to a LEAF command and assert its output: a childless
  Group prints help and exits with a non-zero status (a UsageError), so do not
  assert ``exit_code == 0`` for a group with no subcommand.
- An alias resolves only in its immediate parent's lookup. Invoke the full path
  from the top-level group down to a leaf command; never skip an intermediate
  group (for ``cli -> level1 -> level2 -> final``, test
  ``["l1", "l2", "f"]``, not ``["l1", "f"]``).
- Module-level imports may only reference symbols that EXIST on the base
  commit (import the library module, not the new names). Access the new API
  inside test functions so tests FAIL on base instead of erroring during
  collection.
- Deterministic on any platform: no network, no wall-clock assertions, no
  parametrization over filesystem paths (plain strings/ints only in
  parametrize), no dependence on dict/set ordering or locale.
- Do not assert the exact wording, punctuation or quoting of a library's own
  error messages or usage text. Assert the stable part (for example
  ``"No such command" in result.output``) or the exit code / exception type,
  so a cosmetic difference does not fail the feature.
- Do not import or reference the implementation module's private internals;
  test through the public surface the instruction defines.
{('Your previous test file failed validation: ' + feedback) if feedback else ''}
"""
    return [
        {
            "role": "system",
            "content": "You write rigorous, deterministic pytest files - nothing else.",
        },
        {"role": "user", "content": user},
    ]
