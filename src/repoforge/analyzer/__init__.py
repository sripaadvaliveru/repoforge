"""Phase 3 - repository analyzer.

Produces ``data/knowledge_base.json``: a verified, reusable description of the
pinned repository (git evidence, AST modules + definitions, test inventory,
documentation outline, dependencies, baseline pointer). Every later phase reads
this file instead of re-walking the repository.
"""

from __future__ import annotations

import json
from pathlib import Path

from repoforge.analyzer.ast_walk import detect_source_dirs, walk_modules
from repoforge.analyzer.docs_extract import extract_docs, read_dependencies
from repoforge.analyzer.git_info import analyze_git
from repoforge.analyzer.test_discovery import (
    build_inventory,
    dirs_of,
    find_test_files,
    load_baseline,
)
from repoforge.config import DATA_DIR, Settings, clone_dir
from repoforge.schemas import RepoAnalysis
from repoforge.state import StateMachine

KNOWLEDGE_BASE = DATA_DIR / "knowledge_base.json"


def analyze(settings: Settings, state: StateMachine, options=None) -> dict[str, str]:
    clone = clone_dir(settings)
    if not clone.is_dir():
        raise RuntimeError(
            f"repository clone missing: {clone} - clone {settings.repo_url} first"
        )

    # 1. Git analysis - proves the working tree is the pinned, clean base.
    git_info = analyze_git(clone, settings)
    commit = git_info.commit

    # 2. Baseline verification - Phase 0 evidence must match the pin.
    baseline = load_baseline(commit)
    notes = list(git_info.notes)
    if baseline is None:
        notes.append("no baseline record found - run Phase 0 before discovery")
    elif baseline.status != "passed":
        notes.append(f"baseline status is {baseline.status!r}, not 'passed'")

    # 3. AST analysis (Python) with a generic fallback for other languages.
    source_dirs = detect_source_dirs(clone)
    definitions: list[str] = []
    modules = []
    python_files = 0
    lines_of_code = 0
    if settings.language.lower() == "python" and source_dirs:
        modules, definitions, python_files, lines_of_code, walk_notes = walk_modules(
            clone, source_dirs
        )
        notes.extend(walk_notes)
    else:
        notes.append(
            f"language {settings.language!r}: file inventory only, no AST walk"
        )

    # 4. Test discovery (totals come from the image-verified baseline).
    test_files = find_test_files(clone)
    inventory = build_inventory(test_files, settings.test_cmd, baseline)

    # 5. Documentation extraction - the "what already exists" signal.
    docs_files, docs_outline, behaviours = extract_docs(clone)

    analysis = RepoAnalysis(
        repository=settings.repo_name,
        repository_url=settings.repo_url,
        commit=commit,
        language=settings.language,
        source_dirs=source_dirs,
        test_dirs=dirs_of(clone, test_files),
        docs_files=docs_files,
        modules=modules,
        test_inventory=inventory,
        existing_behaviors=behaviours,
        git=git_info,
        baseline=baseline,
        docs_outline=docs_outline,
        dependencies=read_dependencies(clone),
        definitions=definitions,
        python_files=python_files,
        lines_of_code=lines_of_code,
        notes=notes,
    )
    # existing_behaviors were collected as documented headings in step 5

    KNOWLEDGE_BASE.parent.mkdir(parents=True, exist_ok=True)
    KNOWLEDGE_BASE.write_text(
        analysis.model_dump_json(indent=2), encoding="utf-8"
    )

    print(
        f"knowledge base: {len(modules)} modules, {len(definitions)} definitions, "
        f"{len(test_files)} test files ({inventory.total_tests} tests), "
        f"{len(docs_files)} docs, {len(docs_outline)} headings"
    )
    return {"knowledge_base": str(KNOWLEDGE_BASE)}
