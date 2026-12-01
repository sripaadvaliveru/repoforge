"""Phase 3 analyzer tests: AST walk, docs extraction, test discovery, e2e."""

from __future__ import annotations

import json

import pytest

from repoforge.analyzer import analyze
from repoforge.analyzer.ast_walk import detect_source_dirs, walk_modules
from repoforge.analyzer.docs_extract import extract_docs, read_dependencies
from repoforge.analyzer.test_discovery import dirs_of, find_test_files
from repoforge.config import load_settings
from repoforge.state import StateMachine

# --- AST walk ----------------------------------------------------------------


def _make_pkg(root):
    pkg = root / "src" / "mypkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('"""Package docstring."""\n', encoding="utf-8")
    (pkg / "core.py").write_text(
        "class Public:\n"
        "    def method(self): ...\n"
        "\n"
        "class _Private:\n"
        "    pass\n"
        "\n"
        "def helper(): ...\n"
        "def _hidden(): ...\n",
        encoding="utf-8",
    )
    (pkg / "broken.py").write_text("def ((: \n", encoding="utf-8")


def test_detect_source_dirs_finds_src_layout(tmp_path):
    _make_pkg(tmp_path)
    assert detect_source_dirs(tmp_path) == ["src/mypkg"]


def test_detect_source_dirs_falls_back_to_top_level_package(tmp_path):
    (tmp_path / "mylib").mkdir()
    (tmp_path / "mylib" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    assert detect_source_dirs(tmp_path) == ["mylib"]


def test_walk_modules_extracts_public_api_and_definitions(tmp_path):
    _make_pkg(tmp_path)

    modules, definitions, files, loc, notes = walk_modules(tmp_path, ["src/mypkg"])

    names = {m.name for m in modules}
    assert names == {"mypkg", "mypkg.core"}  # broken.py is skipped, not parsed
    core = next(m for m in modules if m.name == "mypkg.core")
    assert core.public_api == ["Public", "helper"]  # privates excluded
    assert core.classes == ["Public", "_Private"]
    assert "Public" in definitions and "Public.method" in definitions
    assert "helper" in definitions
    assert files == 3 and loc > 0  # broken.py still counted as a file
    assert any("broken.py" in n and "syntax error" in n for n in notes)


def test_walk_modules_handles_non_utf8_file(tmp_path):
    pkg = tmp_path / "p"
    pkg.mkdir()
    (pkg / "__init__.py").write_bytes(b"# \xff\xfe binary junk\n")
    modules, _, files, _, notes = walk_modules(tmp_path, ["p"])
    assert files == 0
    assert notes  # skipped with a reason, not a crash


# --- docs --------------------------------------------------------------------


def test_extract_docs_finds_rst_and_markdown_headings(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.rst").write_text(
        "Intro\n=====\n\ntext\n\nNested Commands\n--------------\n", encoding="utf-8"
    )
    (tmp_path / "README.md").write_text("# My Lib\n\n## Usage\n\ntext\n", encoding="utf-8")

    files, outline, behaviours = extract_docs(tmp_path)

    assert "docs/guide.rst" in files and "README.md" in files
    assert "docs/guide.rst: Intro" in outline
    assert "docs/guide.rst: Nested Commands" in outline
    assert "README.md: My Lib" in outline
    assert "Nested Commands" in behaviours and behaviours.count("Nested Commands") == 1


def test_extract_docs_ignores_junk_lines(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.rst").write_text(
        "short\n---\n\n* bullet\n~~~\n",  # bullet followed by tildes: not a heading
        encoding="utf-8",
    )
    _, outline, _ = extract_docs(tmp_path)
    assert outline == ["docs/a.rst: short"]


def test_read_dependencies(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = ["foo>=1", "bar"]\n', encoding="utf-8"
    )
    assert read_dependencies(tmp_path) == ["foo>=1", "bar"]
    assert read_dependencies(tmp_path / "missing") == []


# --- test discovery ----------------------------------------------------------


def test_find_test_files_skips_vendor_and_vcs(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    (tmp_path / "vendor" / "click" / "tests").mkdir(parents=True)
    (tmp_path / "vendor" / "click" / "tests" / "test_b.py").write_text("", encoding="utf-8")
    (tmp_path / ".git" / "x").mkdir(parents=True)
    (tmp_path / ".git" / "test_c.py").write_text("", encoding="utf-8")

    files = find_test_files(tmp_path)

    assert files == ["tests/test_a.py"]
    assert dirs_of(tmp_path, files) == ["tests"]


# --- end to end against the real clone --------------------------------------


def test_analyze_produces_knowledge_base(tmp_path):
    settings = load_settings()
    state = StateMachine(tmp_path / "state.json")

    artifacts = analyze(settings, state, options=None)

    kb_path = artifacts["knowledge_base"]
    data = json.loads(open(kb_path, encoding="utf-8").read())

    assert data["commit"] == settings.base_commit
    assert data["git"]["working_tree_clean"] is True
    assert data["git"]["head_matches_pinned"] is True
    assert data["baseline"]["matches_pin"] is True
    assert data["baseline"]["status"] == "passed"
    assert data["modules"], "expected parsed modules"
    assert data["definitions"], "expected definition inventory"
    assert data["docs_outline"], "expected docs outline"
    assert data["test_inventory"]["total_tests"] > 0
    assert data["test_inventory"]["files"], "expected test files"
    assert data["python_files"] > 0 and data["lines_of_code"] > 0
