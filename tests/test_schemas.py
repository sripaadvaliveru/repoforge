"""Schema contract tests: validation defaults and stage metadata."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from repoforge.schemas import (
    STAGE_COMMAND,
    STAGE_ORDER,
    CandidatePool,
    CandidateStatus,
    FeatureCandidate,
    NoveltyVerdict,
    RepoAnalysis,
    Stage,
    TaskSpec,
    TaskValidationReport,
    ValidationRun,
    AgentKind,
)


def test_stage_order_is_contiguous_and_complete():
    assert [s.value for s in STAGE_ORDER] == [
        "created",
        "analyzed",
        "discovered",
        "reviewed",
        "generated",
        "validated",
        "reported",
    ]
    # every stage except the initial one is produced by a CLI command
    assert set(STAGE_ORDER[1:]) == set(STAGE_COMMAND)


def test_repo_analysis_requires_a_full_commit_hash():
    with pytest.raises(ValidationError, match="40-char"):
        RepoAnalysis(
            repository="x/y",
            repository_url="https://github.com/x/y.git",
            commit="abc123",
            language="Python",
        )


def test_candidate_defaults_are_unset_not_invented():
    candidate = FeatureCandidate(id="c1", title="T", summary="S")

    assert candidate.novelty is NoveltyVerdict.PENDING
    assert candidate.status is CandidateStatus.PROPOSED
    assert candidate.rejection_reason is None
    assert candidate.similarity_to == {}


def test_candidate_pool_rejects_partial_commit():
    with pytest.raises(ValidationError, match="40-char"):
        CandidatePool(repository="x/y", base_commit="cf19179", candidates=[])


def test_task_spec_carries_the_validation_manifests():
    spec = TaskSpec(
        id="task_02",
        title="T",
        repository="pallets/click",
        repository_url="https://github.com/pallets/click.git",
        base_commit="c" * 40,
        candidate_id="c1",
        task_dir="generated_tasks/task_02",
        instruction_path="generated_tasks/task_02/instruction.md",
        solution_patch="generated_tasks/task_02/solution/x.patch",
        fail_to_pass=["tests/a.py::test_x"],
        pass_to_pass=["tests/b.py::test_y"],
    )

    assert spec.status == "draft"
    assert len(spec.fail_to_pass) == 1


def test_validation_report_acceptance_requires_all_runs_to_pass():
    good = ValidationRun(
        task_id="t",
        agent=AgentKind.NOP,
        reward=0.0,
        expected_reward=0.0,
        passed=True,
    )
    bad = ValidationRun(
        task_id="t",
        agent=AgentKind.ORACLE,
        reward=0.5,
        expected_reward=1.0,
        passed=False,
    )

    assert TaskValidationReport(task_id="t", runs=[good]).accepted is True
    assert TaskValidationReport(task_id="t", runs=[good, bad]).accepted is False
    assert TaskValidationReport(task_id="t", runs=[]).accepted is False
