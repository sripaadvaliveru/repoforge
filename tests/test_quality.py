"""Phase 7 quality tests: patch-line mutation measurement and weighted scoring.

The mutation test is a real end-to-end run (git worktree + pytest) on a
synthetic repo: one added line survives, one breaks syntax (invalid), two break
behaviour (detected) - exactly the three outcomes the report must distinguish.
"""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from repoforge.config import load_settings
from repoforge.llm import LLMError
from repoforge.quality.mutation import mutate_task, parse_added_lines, sample_points
from repoforge.quality.scorer import (
    QUALITY_GATE,
    WEIGHTS,
    local_similarity,
    score_task,
    weighted_score,
)
from repoforge.schemas import FeatureCandidate, NoveltyVerdict, TaskSpec

VALID_SCORES = {
    "novelty": {"score": 90, "rationale": "absent upstream"},
    "instruction_clarity": {"score": 80, "rationale": "complete"},
    "test_quality": {"score": 70, "rationale": "solid"},
    "implementation_correctness": {"score": 60, "rationale": "ok"},
    "independence_diversity": {"score": 50, "rationale": "related"},
}


# --- fixtures -----------------------------------------------------------------


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    """Small git repo + patches + feature tests for mutation runs."""
    base = tmp_path_factory.mktemp("mutbase")
    repo = base / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg.py").write_text(
        'def add(a, b):\n    return a + b\n\nVERSION = "1.0"\n', encoding="utf-8"
    )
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

    # Patch 1: multiply() with a two-statement body (each line drops cleanly).
    # The last context line is top-level (VERSION = ...), so dropping the
    # 'def' line leaves a stray indented block -> IndentationError (invalid).
    (repo / "pkg.py").write_text(
        'def add(a, b):\n    return a + b\n\nVERSION = "1.0"\n\n'
        "def multiply(a, b):\n    result = a * b\n    return result\n",
        encoding="utf-8",
    )
    patch_multiply = base / "multiply.patch"
    git("diff", f"--output={patch_multiply}", "--", "pkg.py")
    git("checkout", "--", "pkg.py")

    # Patch 2: a comment only - cannot make a multiply() feature test pass.
    (repo / "pkg.py").write_text(
        'def add(a, b):\n    return a + b\n\nVERSION = "1.0"\n# extension\n',
        encoding="utf-8",
    )
    patch_comment = base / "comment.patch"
    git("diff", f"--output={patch_comment}", "--", "pkg.py")
    git("checkout", "--", "pkg.py")

    feature_multiply = base / "test_feature_multiply.py"
    feature_multiply.write_text(
        "import pkg\n\n"
        "def test_multiply_basic():\n    assert pkg.multiply(2, 3) == 6\n",
        encoding="utf-8",
    )

    return SimpleNamespace(
        repo=repo, head=head, patch_multiply=patch_multiply,
        patch_comment=patch_comment, feature_multiply=feature_multiply, base=base,
    )


def _spec(synthetic, patch: Path) -> TaskSpec:
    return TaskSpec(
        id="task_m",
        title="Add multiply",
        repository="example/repo",
        repository_url="https://example.com/repo.git",
        base_commit=synthetic.head,
        candidate_id="cand_m",
        task_dir=str(synthetic.base),
        instruction_path=str(synthetic.base / "instruction.md"),
        solution_patch=str(patch),
        feature_tests=[str(synthetic.feature_multiply)],
        status="generated",
    )


@pytest.fixture
def isolated(tmp_path, monkeypatch, synthetic):
    monkeypatch.setattr("repoforge.generator.worktree.WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(
        "repoforge.generator.worktree.clone_dir", lambda settings: synthetic.repo
    )
    monkeypatch.setattr(
        "repoforge.quality.mutation.install_editable", lambda settings, target: None
    )
    monkeypatch.setattr(
        "repoforge.quality.mutation.restore_baseline_install", lambda settings: None
    )
    settings = dataclasses.replace(load_settings(), base_commit=synthetic.head)
    return settings


# --- patch parsing ------------------------------------------------------------


def test_parse_added_lines_maps_new_file_positions():
    patch = (
        "diff --git a/pkg.py b/pkg.py\n"
        "--- a/pkg.py\n"
        "+++ b/pkg.py\n"
        "@@ -1,2 +1,6 @@\n"
        " def add(a, b):\n"
        "     return a + b\n"
        " \n"
        "+def multiply(a, b):\n"
        "+    result = a * b\n"
        "+    return result\n"
        "+\n"
        "diff --git a/other.py b/other.py\n"
        "--- a/other.py\n"
        "+++ b/other.py\n"
        "@@ -1,1 +1,2 @@\n"
        " x = 1\n"
        "+y = 2\n"
    )
    points = parse_added_lines(patch)

    assert [(p.path, p.line_no) for p in points] == [
        ("pkg.py", 4),
        ("pkg.py", 5),
        ("pkg.py", 6),
        ("pkg.py", 7),
        ("other.py", 2),
    ]
    assert points[0].preview == "def multiply(a, b):"
    assert points[3].preview == ""  # added blank line


def test_sample_points_is_deterministic_even_cap():
    points = parse_added_lines(
        "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n"
        "@@ -0,0 +1,10 @@\n" + "".join(f"+line{i}\n" for i in range(1, 11))
    )
    assert len(points) == 10

    sampled = sample_points(points, 4)
    assert [p.line_no for p in sampled] == [1, 3, 6, 8]
    assert sample_points(points, 0) == points  # cap disabled
    assert sample_points(points, 50) == points  # under the cap


# --- mutation runs (real git + real pytest) -----------------------------------


def test_mutate_task_measures_detected_survived_invalid(tmp_path, isolated, synthetic):
    spec = _spec(synthetic, synthetic.patch_multiply)

    row = mutate_task(isolated, spec, test_dir="tests", max_points=10)

    assert row.error == ""
    assert row.sampled_from == 4  # blank, def, result, return
    assert row.attempted == 4
    # blank line dropped -> still valid, tests pass (survived)
    # def dropped -> IndentationError at import (invalid, not detected)
    # result dropped -> NameError (detected); return dropped -> None (detected)
    assert [m["outcome"] for m in row.mutations] == [
        "survived",
        "invalid",
        "detected",
        "detected",
    ]
    assert row.detected == 2
    assert row.survived == 1
    assert row.invalid == 1
    assert row.score == pytest.approx(2 / 3, abs=1e-4)
    # disposable worktree cleaned up
    assert not (tmp_path / "wt" / "task_m_mut").exists()


def test_mutate_task_skips_when_feature_tests_not_green(isolated, synthetic):
    # Comment-only patch cannot make the multiply test pass -> refuse to score.
    spec = _spec(synthetic, synthetic.patch_comment)

    row = mutate_task(isolated, spec, test_dir="tests")

    assert "not green" in row.error
    assert row.attempted == 0
    assert row.score is None


def test_mutate_task_reports_missing_patch(isolated, synthetic):
    spec = _spec(synthetic, synthetic.base / "does_not_exist.patch")

    row = mutate_task(isolated, spec, test_dir="tests")

    assert "patch missing" in row.error
    assert row.attempted == 0


# --- quality scoring ----------------------------------------------------------


def _spec_scored() -> TaskSpec:
    return TaskSpec(
        id="task_01",
        title="Add thing",
        repository="pallets/click",
        repository_url="https://github.com/pallets/click.git",
        base_commit="c" * 40,
        candidate_id="cand1",
        task_dir="task_01",
        instruction_path="instruction.md",
        solution_patch="thing.patch",
        feature_tests=["tests/test_feature_thing.py"],
        status="generated",
    )


def _candidate() -> FeatureCandidate:
    return FeatureCandidate(
        id="cand1",
        title="Add thing",
        summary="Adds a thing",
        motivation="motivation",
        api_surface=["add_thing"],
        novelty=NoveltyVerdict.ABSENT,
        novelty_evidence="probed the source: absent",
    )


class FakeClient:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = 0

    def chat_json(self, purpose, messages):
        self.calls += 1
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _score(client, **overrides):
    kwargs = dict(
        instruction="# Add thing",
        patch="+def thing(): ...",
        feature_tests="def test_thing(): ...",
        sibling_titles=["Other feature"],
        mutation_score=1.0,
        mutation_counts="4 attempted, 4 detected",
        validation_facts="nop=0.0 ok, oracle=1.0 ok",
    )
    kwargs.update(overrides)
    return score_task(client, _spec_scored(), _candidate(), **kwargs)


def test_weights_are_structural_and_sum_to_one():
    assert WEIGHTS == {
        "novelty": 0.25,
        "instruction_clarity": 0.20,
        "test_quality": 0.25,
        "implementation_correctness": 0.20,
        "independence_diversity": 0.10,
    }
    assert sum(WEIGHTS.values()) == pytest.approx(1.0)
    assert QUALITY_GATE == 80.0


def test_score_task_computes_weighted_score_and_gate():
    client = FakeClient(VALID_SCORES)

    row = _score(client)

    assert client.calls == 1
    # 90*.25 + 80*.20 + 70*.25 + 60*.20 + 50*.10 = 73.0
    assert row["weighted_score"] == 73.0
    assert row["below_gate"] is True  # 73 < 80
    assert row["criteria"]["novelty"]["score"] == 90.0
    assert row["weights"] == dict(WEIGHTS)


def test_score_task_retries_once_on_malformed_json():
    client = FakeClient(LLMError("invalid JSON in response: 'nope'"), VALID_SCORES)

    row = _score(client)

    assert client.calls == 2
    assert row["weighted_score"] == 73.0


def test_score_task_fails_fast_on_quota():
    client = FakeClient(LLMError("LLM quota exhausted - add credits (HTTP 429)"))

    with pytest.raises(LLMError, match="quota exhausted"):
        _score(client)

    assert client.calls == 1  # no corrective retry on quota


def test_score_task_raises_when_json_stays_invalid():
    client = FakeClient(
        LLMError("no JSON found in response: 'hello'"),
        LLMError("no JSON found in response: 'hello again'"),
    )

    with pytest.raises(LLMError, match="no JSON found"):
        _score(client)

    assert client.calls == 2


def test_validate_scores_rejects_missing_and_out_of_range():
    from repoforge.quality.scorer import _validate_scores

    with pytest.raises(LLMError, match="not an object"):
        _validate_scores(["novelty"])
    with pytest.raises(LLMError, match="missing criterion"):
        _validate_scores({k: dict(v) for k, v in VALID_SCORES.items()} | {"novelty": {}})
    broken = dict(VALID_SCORES)
    broken["novelty"] = {"score": 150, "rationale": "x"}
    with pytest.raises(LLMError, match="out of range"):
        _validate_scores(broken)
    broken2 = dict(VALID_SCORES)
    broken2["novelty"] = {"score": "high", "rationale": "x"}
    with pytest.raises(LLMError, match="not numeric"):
        _validate_scores(broken2)


def test_weighted_score_of_perfect_and_zero():
    zero = {k: {"score": 0, "rationale": ""} for k in WEIGHTS}
    hundred = {k: {"score": 100, "rationale": ""} for k in WEIGHTS}
    assert weighted_score(zero) == 0.0
    assert weighted_score(hundred) == 100.0


def test_local_similarity_bounds():
    assert local_similarity("Add subcommand aliases", "Add subcommand aliases") == 1.0
    assert local_similarity("Add subcommand aliases", "Improve error messages") == 0.0
    assert local_similarity("", "anything") == 0.0
    assert 0 < local_similarity("Add subcommand aliases", "Add subcommand help") < 1
