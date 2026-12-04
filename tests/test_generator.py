"""Phase 5 tests: prompts, validation gates (real, synthetic repo), routing,
and the self-healing generate loop with a fake model."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import load_settings
from repoforge.generator import _route_failure, generate, prompts
from repoforge.generator.validate import validate_task
from repoforge.generator.worktree import create_worktree, parse_counts, pytest_command
from repoforge.schemas import (
    ApprovedSpecs,
    FeatureCandidate,
    NoveltyVerdict,
    RepoAnalysis,
    Stage,
    TestInventory,
)
from repoforge.state import StateMachine


def spec(cid: str, title: str) -> FeatureCandidate:
    return FeatureCandidate(
        id=cid,
        title=title,
        summary=f"{title} summary",
        motivation="motivation",
        api_surface=[f"{cid}_api"],
        files_affected=["src/click/core.py"],
        novelty=NoveltyVerdict.ABSENT,
        novelty_evidence="no definition or mention found",
    )


# --- worktree helpers ---------------------------------------------------------


def test_pytest_command_follows_test_cmd_forms():
    settings = load_settings()

    cmd = pytest_command(settings, ["-x"])
    assert cmd[0].endswith("python.exe") or cmd[0].endswith("python")
    assert cmd[1:4] == ["-m", "pytest", "-q"]
    assert cmd[-1] == "-x"

    alt = dataclasses.replace(settings, test_cmd="pytest --tb=short")
    cmd2 = pytest_command(alt, [])
    assert cmd2[0].endswith("pytest.exe") or cmd2[0].endswith("pytest")
    assert "--tb=short" in cmd2

def test_parse_counts_takes_the_final_summary():
    output = "tests/test_a.py:12: something passed\n2 failed, 1 passed in 0.31s\n"
    counts = parse_counts(output)
    assert counts["failed"] == 2 and counts["passed"] == 1

    assert parse_counts("collected 0 items")["failed"] == 0


# --- prompts ------------------------------------------------------------------


def test_instruction_prompt_has_required_sections_and_no_internals():
    messages = prompts.instruction_messages(spec("x", "A Feature"), _kb())
    body = messages[1]["content"]

    for section in ("## Background", "## Objective", "## Requirements",
                    "## Expected behaviour", "## Constraints", "## Acceptance criteria"):
        assert section in body
    assert "A Feature" in body
    for leaked in ("patch", "oracle", "fail_to_pass", "hidden test"):
        assert leaked not in body.lower()


def test_solution_prompt_embeds_source_and_feedback():
    root = Path("vendor/click")
    messages = prompts.solution_messages(
        spec("x", "T"), _kb(), "# instruction", root, feedback="apply failed"
    )
    body = messages[1]["content"]

    assert "--- src/click/core.py ---" in body
    assert "def " in body  # real source made it in
    assert "apply failed" in body
    assert body.startswith("Implement the feature")


def test_test_prompt_demands_base_failing_tests():
    messages = prompts.test_messages(
        spec("x", "T"), _kb(), "# instruction", Path("vendor/click")
    )
    body = messages[1]["content"]

    assert "fail on the untouched base" in body
    assert "inside test functions" in body  # no collection errors on base
    assert "style reference" in body


def test_strip_code_fences():
    assert prompts.strip_code_fences("```python\nx = 1\n```\n") == "x = 1\n"
    assert prompts.strip_code_fences("plain\n") == "plain\n"


def test_repair_unified_diff_recounts_hunks_and_adds_newline():
    raw = (
        "diff --git a/pkg.py b/pkg.py\n"
        "--- a/pkg.py\n"
        "+++ b/pkg.py\n"
        "@@ -1,1 +1,5 @@\n"
        " def add(a, b):\n"
        "-    return a + b\n"
        "+    if a is None:\n"
        "+        return b\n"
        "+    return a + b"
    )
    fixed = prompts.repair_unified_diff(raw)
    assert fixed.endswith("\n")
    assert "@@ -1,2 +1,4 @@" in fixed


def test_source_excerpt_keeps_matching_class_constructors():
    root = Path("vendor/click")
    excerpt, _ = prompts._source_excerpt(
        root,
        ["src/click/core.py"],
        prompts._keywords(spec("command_aliases", "Command Aliases")),
        prompts._surface_words(spec("command_aliases", "Command Aliases")),
    )
    assert "class Command" in excerpt
    assert "def __init__" in excerpt
    assert len(excerpt) <= prompts._MAX_SOURCE_CHARS


def test_parse_edits_and_build_applicable_patch(tmp_path):
    target = tmp_path / "pkg.py"
    target.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    reply = (
        "FILE: pkg.py\n"
        "<<<<<<< SEARCH\n"
        "def add(a, b):\n"
        "=======\n"
        "def add(a, b, verbose=False):\n"
        ">>>>>>> REPLACE\n"
    )
    patch = prompts.edits_to_patch(tmp_path, reply)
    assert patch.startswith("diff --git a/pkg.py b/pkg.py")
    # The diff must describe the real change.
    assert "@@ -1,2 +1,2 @@" in patch
    assert "+def add(a, b, verbose=False):" in patch


def test_edits_to_patch_rejects_unknown_search(tmp_path):
    (tmp_path / "pkg.py").write_text("x = 1\n", encoding="utf-8")
    reply = (
        "FILE: pkg.py\n"
        "<<<<<<< SEARCH\n"
        "y = 2\n"
        "=======\n"
        "y = 3\n"
        ">>>>>>> REPLACE\n"
    )
    with pytest.raises(prompts.EditError):
        prompts.edits_to_patch(tmp_path, reply)


def test_failed_symbol_edit_feedback_quotes_the_real_body(tmp_path):
    # A small model often misquotes a definition it cannot see (here it
    # appends a signature closer that really lives earlier in the file).
    # The feedback must hand back the actual body so the retry can copy it.
    (tmp_path / "m.py").write_text(
        "class Command:\n"
        "    def __init__(self, hidden=False) -> None:\n"
        "        self.hidden = hidden\n"
        "\n"
        "    def run(self):\n"
        "        return 1\n",
        encoding="utf-8",
    )
    reply = (
        "FILE: m.py\n"
        "SYMBOL: Command.__init__\n"
        "<<<<<<< SEARCH\n"
        "        self.hidden = hidden\n"
        "    ) -> None:\n"
        "=======\n"
        "        self.hidden = hidden\n"
        ">>>>>>> REPLACE\n"
    )
    with pytest.raises(prompts.EditError) as exc:
        prompts.edits_to_patch(tmp_path, reply)
    message = str(exc.value)
    assert "Actual content of this definition" in message
    assert "def __init__" in message
    assert "self.hidden = hidden" in message


def test_symbol_disambiguates_identical_snippets(tmp_path):
    (tmp_path / "m.py").write_text(
        "class A:\n"
        "    hidden: bool\n"
        "    def __init__(self):\n"
        "        pass\n"
        "\n"
        "class B:\n"
        "    hidden: bool\n"
        "    def __init__(self):\n"
        "        pass\n",
        encoding="utf-8",
    )
    reply = (
        "FILE: m.py\n"
        "SYMBOL: B.__init__\n"
        "<<<<<<< SEARCH\n"
        "    hidden: bool\n"
        "=======\n"
        "    hidden: int\n"
        ">>>>>>> REPLACE\n"
    )
    patch = prompts.edits_to_patch(tmp_path, reply)
    assert " class B:\n-    hidden: bool\n+    hidden: int" in patch


def test_fuzzy_match_rejects_window_with_wrong_boundary(tmp_path):
    """A window ending on a *different* definition must not be spliced.

    The model stitched lines either side of an omission marker, so its SEARCH
    claimed ``def __repr__ / return "UUID"`` was directly followed by
    ``class File(...)`` while the real file has another class in between. The
    old fuzzy path accepted a 3-of-4-line window and the splice then left
    ``class File(...)`` immediately before an orphaned body -> SyntaxError.
    """
    (tmp_path / "m.py").write_text(
        "class A:\n"
        "    def __repr__(self) -> str:\n"
        "        return 'A'\n"
        "\n"
        "\n"
        "class Other:\n"
        "    mode = 1\n"
        "\n"
        "\n"
        "class File:\n"
        "    pass\n",
        encoding="utf-8",
    )
    reply = (
        "FILE: m.py\n"
        "<<<<<<< SEARCH\n"
        "    def __repr__(self) -> str:\n"
        "        return 'A'\n"
        "\n"
        "class File:\n"
        "=======\n"
        "    def __repr__(self) -> str:\n"
        "        return 'A'\n"
        "\n"
        "class New:\n"
        "    pass\n"
        "\n"
        "class File:\n"
        ">>>>>>> REPLACE\n"
    )
    with pytest.raises(prompts.EditError, match="not found"):
        prompts.edits_to_patch(tmp_path, reply)


def test_edits_tolerate_omitted_blank_lines(tmp_path):
    (tmp_path / "m.py").write_text(
        "class A:\n"
        "    def __init__(self):\n"
        "        self.x = x\n"
        "\n"
        "    def info(self):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    # The model dropped the blank line between the two definitions, exactly
    # the failure seen with the free model.
    reply = (
        "FILE: m.py\n"
        "SYMBOL: A.__init__\n"
        "<<<<<<< SEARCH\n"
        "        self.x = x\n"
        "    def info(self):\n"
        "=======\n"
        "        self.x = x\n"
        "        self.aliases = []\n"
        "    def info(self):\n"
        ">>>>>>> REPLACE\n"
    )
    patch = prompts.edits_to_patch(tmp_path, reply)
    assert "+        self.aliases = []" in patch


def test_edits_to_patch_rejects_looping_reply(tmp_path):
    (tmp_path / "pkg.py").write_text("x = 1\n", encoding="utf-8")
    block = (
        "FILE: pkg.py\n"
        "<<<<<<< SEARCH\n"
        "x = 1\n"
        "=======\n"
        "x = 2\n"
        ">>>>>>> REPLACE\n"
    )
    with pytest.raises(prompts.EditError, match="looping"):
        prompts.edits_to_patch(tmp_path, block * 4)



def _kb() -> RepoAnalysis:
    if KNOWLEDGE_BASE.is_file():
        return RepoAnalysis.model_validate_json(KNOWLEDGE_BASE.read_text(encoding="utf-8"))
    return RepoAnalysis(
        repository="x/y",
        repository_url="https://github.com/x/y.git",
        commit="a" * 40,
        language="Python",
        test_inventory=TestInventory(files=["tests/test_style.py"]),
    )


# --- validation gates (real git + real pytest on a synthetic repo) ------------


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    base = tmp_path_factory.mktemp("synthetic")
    repo = base / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text(
        "import sys as _sys\nimport pathlib as _p\n"
        "_sys.path.insert(0, str(_p.Path(__file__).resolve().parent.parent))\n",
        encoding="utf-8",
    )

    def git(*args, check=True):
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {args} failed: {proc.stderr}")
        return proc

    git("init", "-q")
    git("add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
    head = git("rev-parse", "HEAD").stdout.strip()

    # Build the reference patch: add multiply(), diff, then revert.
    (repo / "pkg.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    patch_ok = base / "mult.patch"
    git("diff", f"--output={patch_ok}", "--", "pkg.py")
    git("checkout", "--", "pkg.py")

    feature_mult = base / "test_feature_mult.py"
    feature_mult.write_text(
        "import pkg\n\n"
        "def test_multiply_basic():\n    assert pkg.multiply(2, 3) == 6\n\n"
        "def test_multiply_negative():\n    assert pkg.multiply(-2, 3) == -6\n",
        encoding="utf-8",
    )
    feature_basepass = base / "test_feature_basepass.py"
    feature_basepass.write_text(
        "import pkg\n\ndef test_trivial():\n    assert pkg.add(1, 2) == 3\n",
        encoding="utf-8",
    )
    patch_garbage = base / "garbage.patch"
    patch_garbage.write_text("this is not a diff\n", encoding="utf-8")

    return SimpleNamespace(
        repo=repo, head=head, patch_ok=patch_ok, patch_garbage=patch_garbage,
        feature_mult=feature_mult, feature_basepass=feature_basepass,
        base=base,
    )


@pytest.fixture
def isolated_worktree(tmp_path, monkeypatch, synthetic):
    monkeypatch.setattr("repoforge.generator.worktree.WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(
        "repoforge.generator.worktree.clone_dir", lambda settings: synthetic.repo
    )
    settings = dataclasses.replace(load_settings(), base_commit=synthetic.head)
    worktree = create_worktree(settings, "task_test")
    yield settings, worktree
    subprocess.run(
        ["git", "-C", str(synthetic.repo), "worktree", "remove", "--force", str(worktree)],
        capture_output=True,
    )


def test_validate_task_passes_all_gates(isolated_worktree, synthetic):
    settings, worktree = isolated_worktree

    result = validate_task(
        settings, worktree, synthetic.patch_ok, synthetic.feature_mult
    )

    assert result.ok, result.detail
    assert result.f2p_ids == [
        "tests/test_feature_mult.py::test_multiply_basic",
        "tests/test_feature_mult.py::test_multiply_negative",
    ]
    assert "2/2 failed on base" in result.base_summary
    assert "pass with patch" in result.patch_summary
    assert "2 passed" in result.regression_summary


def test_validate_task_rejects_non_applying_patch(isolated_worktree, synthetic):
    settings, worktree = isolated_worktree

    result = validate_task(
        settings, worktree, synthetic.patch_garbage, synthetic.feature_mult
    )

    assert not result.ok and result.stage == "apply"
    assert "git apply --check failed" in result.detail


def test_validate_task_rejects_tests_that_already_pass(isolated_worktree, synthetic):
    settings, worktree = isolated_worktree

    result = validate_task(
        settings, worktree, synthetic.patch_ok, synthetic.feature_basepass
    )

    assert not result.ok and result.stage == "base_feature"
    assert "already pass on the untouched base" in result.detail


def test_validate_task_drops_tests_that_pass_on_base(
    isolated_worktree, synthetic, tmp_path
):
    settings, worktree = isolated_worktree
    tests = tmp_path / "test_feature_mixed.py"
    tests.write_text(
        "import pkg\n\n"
        "def test_multiply_basic():\n    assert pkg.multiply(2, 3) == 6\n\n"
        "def test_add_trivial():\n    assert pkg.add(1, 2) == 3\n",
        encoding="utf-8",
    )

    result = validate_task(settings, worktree, synthetic.patch_ok, tests)

    assert result.ok, result.detail
    assert result.f2p_ids == ["tests/test_feature_mixed.py::test_multiply_basic"]
    body = tests.read_text(encoding="utf-8")
    assert "test_multiply_basic" in body
    assert "test_add_trivial" not in body
    assert "dropped 1" in result.base_summary


# --- failure routing -----------------------------------------------------------


def test_route_failure_sends_each_gate_to_the_right_artifact():
    assert _route_failure("apply", None) == "patch"
    assert _route_failure("regression", None) == "patch"
    assert _route_failure("base_feature", None) == "tests"
    assert _route_failure("patch_feature", None) == "tests"       # first time
    assert _route_failure("patch_feature", "patch_feature") == "patch"  # then suspect the patch


# --- generate loop (fake model, scripted gates) --------------------------------


class FakeGenLLM:
    def __init__(self, *a, **k):
        self.purposes: list[str] = []

    def chat(self, purpose, messages, **kwargs):
        self.purposes.append(purpose)
        if purpose.startswith("instruction-"):
            return "# Title\n## Background\n## Objective\n## Requirements\n"
        if purpose.startswith("solution-"):
            return "diff --git a/src/click/core.py b/src/click/core.py\n+fake\n"
        if purpose.startswith("tests-"):
            return "def test_feature():\n    assert True\n"
        raise AssertionError(f"unexpected purpose {purpose}")

    def close(self):
        pass


def test_generate_retries_failed_gate_and_writes_task_set(tmp_path, monkeypatch):
    # Approved specs for all five tasks.
    approved = ApprovedSpecs(
        repository="pallets/click",
        base_commit="c" * 40,
        specs=[spec(f"feature_{i}", f"Feature {i}") for i in range(1, 6)],
    )
    approved_path = tmp_path / "approved.json"
    approved_path.write_text(approved.model_dump_json(indent=2), encoding="utf-8")

    from repoforge.analyzer import KNOWLEDGE_BASE

    state = StateMachine(tmp_path / "state.json")
    state.advance(Stage.ANALYZED, artifacts={"knowledge_base": str(KNOWLEDGE_BASE)})
    state.advance(Stage.DISCOVERED)
    state.advance(
        Stage.REVIEWED,
        artifacts={"approved_specs": str(approved_path)},
    )

    # Script: task_01's first patch fails the apply gate; everything else passes.
    calls = {"n": 0}

    def fake_validate(settings, worktree, patch_path, feature_path, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            from repoforge.generator.validate import TaskValidation

            return TaskValidation(ok=False, stage="apply", detail="bad diff")
        from repoforge.generator.validate import TaskValidation

        return TaskValidation(
            ok=True,
            f2p_ids=["tests/test_feature_x.py::test_one"],
            base_summary="1/1 failed on base (as required)",
            patch_summary="all 1 feature tests pass with patch",
            regression_summary="2459 passed",
        )

    monkeypatch.setattr("repoforge.generator.LLMClient", FakeGenLLM)
    monkeypatch.setattr("repoforge.generator.validate_task", fake_validate)
    monkeypatch.setattr(
        "repoforge.generator.create_worktree",
        lambda settings, task_id: (tmp_path / task_id).mkdir() or tmp_path / task_id,
    )
    monkeypatch.setattr("repoforge.generator.install_editable", lambda *a: None)
    monkeypatch.setattr("repoforge.generator.reset_worktree", lambda *a: None)
    monkeypatch.setattr("repoforge.generator.remove_worktree", lambda *a: None)
    monkeypatch.setattr("repoforge.generator.restore_baseline_install", lambda *a: None)
    monkeypatch.setattr("repoforge.generator.TASKS_DIR", tmp_path / "generated_tasks")
    monkeypatch.setattr("repoforge.generator.TASK_SET", tmp_path / "task_set.json")
    monkeypatch.setattr("repoforge.generator.GENERATION_EVIDENCE", tmp_path / "evidence")

    settings = load_settings()
    artifacts = generate(settings, state, options=None)

    task_set = json.loads(Path(artifacts["task_set"]).read_text(encoding="utf-8"))
    assert [t["id"] for t in task_set["tasks"]] == [
        f"task_{i:02d}" for i in range(1, 6)
    ]
    assert all(t["status"] == "generated" for t in task_set["tasks"])
    assert all(t["fail_to_pass"] for t in task_set["tasks"])

    evidence = json.loads((tmp_path / "evidence" / "summary.json").read_text(encoding="utf-8"))
    assert evidence[0]["attempts"] == 2  # task_01 retried after the apply failure
    assert all(row["attempts"] == 1 for row in evidence[1:])

    task01_dir = tmp_path / "generated_tasks" / "task_01"
    assert (task01_dir / "instruction.md").is_file()
    assert (task01_dir / "solution").is_dir()
    assert list((task01_dir / "tests").glob("test_feature_*.py"))
