"""Phase 7 reporting tests: metrics collection and the report orchestrator.

Docker, Harbor and the LLM are faked; the artifacts and their contents are
real. Staleness drives a real re-validation call through the harbor module.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import load_settings
from repoforge.quality.mutation import TaskMutationReport
from repoforge.quality.scorer import WEIGHTS
from repoforge.reporting import report
from repoforge.reporting.metrics import (
    build_metrics,
    collect_llm_usage,
    collect_mutation,
    collect_quality,
    collect_validation,
)
from repoforge.schemas import ApprovedSpecs, FeatureCandidate, NoveltyVerdict, Stage, TaskSet, TaskSpec
from repoforge.state import StateMachine

COMMIT = "c" * 40


# --- helpers ------------------------------------------------------------------


def _summary(task_id: str = "task_01", *, all_passed: bool = True) -> dict:
    return {
        "schema": "repoforge.validation.v2",
        "generated_at": "2026-12-01T00:00:00+00:00",
        "repository": "pallets/click",
        "base_commit": COMMIT,
        "tasks_total": 1,
        "tasks_accepted": 1 if all_passed else 0,
        "all_passed": all_passed,
        "validated_now": [task_id],
        "reports": [
            {
                "task_id": task_id,
                "accepted": all_passed,
                "runs": [
                    {
                        "task_id": task_id,
                        "agent": "nop",
                        "reward": 0.0,
                        "expected_reward": 0.0,
                        "passed": True,
                        "feature_tests_ok": True,
                        "regression_tests_ok": True,
                        "job_dir": "reports/task_01/nop/...",
                        "runtime_sec": 20.5,
                        "ran_at": "2026-12-01T00:00:00+00:00",
                    },
                    {
                        "task_id": task_id,
                        "agent": "oracle",
                        "reward": 1.0,
                        "expected_reward": 1.0,
                        "passed": True,
                        "feature_tests_ok": True,
                        "regression_tests_ok": True,
                        "job_dir": "reports/task_01/oracle/...",
                        "runtime_sec": 21.5,
                        "ran_at": "2026-12-01T00:01:00+00:00",
                    },
                ],
            }
        ],
    }


def _setup(tmp_path: Path, monkeypatch, *, all_passed: bool = True, age_sec: float = 0.0):
    settings = load_settings()

    # task package files (report reads instruction/patch/feature texts)
    task_dir = tmp_path / "generated_tasks" / "task_01"
    instruction = task_dir / "instruction.md"
    patch = task_dir / "solution" / "thing.patch"
    feature = task_dir / "tests" / "test_feature_thing.py"
    for path, content in (
        (instruction, "# Add thing\n"),
        (patch, "diff --git a/x.py b/x.py\n+thing()\n"),
        (feature, "def test_thing():\n    assert True\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    candidate = FeatureCandidate(
        id="cand1",
        title="Add thing",
        summary="Adds a thing",
        motivation="motivation",
        api_surface=["add_thing"],
        novelty=NoveltyVerdict.ABSENT,
        novelty_evidence="probed: absent",
    )
    approved_path = tmp_path / "approved.json"
    approved_path.write_text(
        ApprovedSpecs(
            repository=settings.repo_name, base_commit=COMMIT, specs=[candidate]
        ).model_dump_json(indent=2),
        encoding="utf-8",
    )

    spec = TaskSpec(
        id="task_01",
        title="Add thing",
        repository=settings.repo_name,
        repository_url=settings.repo_url,
        base_commit=COMMIT,
        candidate_id="cand1",
        task_dir=str(task_dir),
        instruction_path=str(instruction),
        solution_patch=str(patch),
        feature_tests=[str(feature)],
        fail_to_pass=["tests/test_feature_thing.py::test_thing"],
        pass_to_pass=["tests/test_x.py::test_x"],
        status="validated",
    )
    task_set_path = tmp_path / "task_set.json"
    task_set_path.write_text(
        TaskSet(
            repository=settings.repo_name, base_commit=COMMIT, tasks=[spec]
        ).model_dump_json(indent=2),
        encoding="utf-8",
    )

    state = StateMachine(tmp_path / "state.json")
    state.advance(Stage.ANALYZED, artifacts={"knowledge_base": str(KNOWLEDGE_BASE)})
    state.advance(Stage.DISCOVERED)
    state.advance(Stage.REVIEWED, artifacts={"approved_specs": str(approved_path)})
    state.advance(Stage.GENERATED, artifacts={"task_set": str(task_set_path)})
    state.advance(
        Stage.VALIDATED, artifacts={"validation_summary": str(tmp_path / "validation_summary.json")}
    )

    # point every artifact path at tmp
    for name in ("VALIDATION_SUMMARY", "MUTATION_REPORT", "QUALITY_SCORES", "METRICS", "SUBMISSION"):
        monkeypatch.setattr(f"repoforge.reporting.{name}", tmp_path / name.lower())

    summary_path = tmp_path / "validation_summary"
    summary_path.write_text(json.dumps(_summary(all_passed=all_passed)), encoding="utf-8")
    if age_sec:
        old = time.time() - age_sec
        os.utime(summary_path, (old, old))

    return settings, state


def _stub_work(monkeypatch, *, weighted: float = 88.0):
    """Fake mutation measurement, quality scoring and the LLM client."""
    calls = {"mutate": 0, "score": 0, "revalidate": 0}

    def fake_mutate(settings, spec, *, test_dir="tests", **kwargs):
        calls["mutate"] += 1
        assert test_dir  # report must derive the test dir from the knowledge base
        return TaskMutationReport(
            task_id=spec.id,
            attempted=4,
            detected=4,
            survived=0,
            invalid=0,
            sampled_from=4,
            mutations=[{"path": "x.py", "line_no": 1, "preview": "thing()", "outcome": "detected"}],
        )

    def fake_score(client, spec, candidate, **kwargs):
        calls["score"] += 1
        criteria = {k: {"score": weighted, "rationale": "measured"} for k in WEIGHTS}
        return {
            "task_id": spec.id,
            "title": spec.title,
            "criteria": criteria,
            "weights": dict(WEIGHTS),
            "weighted_score": weighted,
            "below_gate": weighted < 80.0,
            "gate": 80.0,
        }

    class FakeLLM:
        def __init__(self, settings=None):
            self.settings = settings

        def close(self):
            pass

    def fake_validate(settings, state, options):
        calls["revalidate"] += 1
        return {"validation_summary": "x"}

    monkeypatch.setattr("repoforge.reporting.mutate_task", fake_mutate)
    monkeypatch.setattr("repoforge.reporting.score_task", fake_score)
    monkeypatch.setattr("repoforge.reporting.LLMClient", FakeLLM)
    monkeypatch.setattr("repoforge.harbor.validate", fake_validate)
    return calls


# --- metrics units -------------------------------------------------------------


def test_collect_llm_usage_from_telemetry_log(tmp_path):
    log = tmp_path / "llm_calls.jsonl"
    rows = [
        {"purpose": "instruction-task_01", "prompt_tokens": 100, "completion_tokens": 50, "latency_ms": 1200, "ok": True},
        {"purpose": "tests-task_01", "prompt_tokens": 200, "completion_tokens": 80, "latency_ms": 900, "ok": True},
        {"purpose": "quality-task_01", "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 500, "ok": False},
        "not json at all",
    ]
    log.write_text(
        "\n".join(
            row if isinstance(row, str) else json.dumps(row) for row in rows
        )
        + "\n",
        encoding="utf-8",
    )

    usage = collect_llm_usage(log)

    assert usage["calls"] == 3  # malformed line skipped
    assert usage["ok"] == 2
    assert usage["failed"] == 1
    assert usage["prompt_tokens"] == 300
    assert usage["completion_tokens"] == 130
    assert usage["latency_sec"] == 2.6
    assert set(usage["by_purpose"]) == {"instruction", "tests", "quality"}
    assert usage["by_purpose"]["instruction"]["calls"] == 1


def test_collect_validation_mutation_quality_sections():
    summary = _summary()
    mutation_rows = [
        {"task_id": "task_01", "attempted": 4, "detected": 3, "survived": 1, "invalid": 0, "score": 0.75, "error": ""}
    ]
    quality_rows = [
        {
            "task_id": "task_01",
            "weighted_score": 88.0,
            "below_gate": False,
            "criteria": {k: {"score": 88, "rationale": ""} for k in WEIGHTS},
        },
        {
            "task_id": "task_02",
            "weighted_score": 70.0,
            "below_gate": True,
            "criteria": {k: {"score": 70, "rationale": ""} for k in WEIGHTS},
        },
    ]

    val = collect_validation(summary)
    assert val["runs"] == 2
    assert val["runtime_sec_total"] == 42.0
    assert val["rewards"]["task_01/nop"] == 0.0

    mut = collect_mutation(mutation_rows)
    assert mut["attempted"] == 4 and mut["detected"] == 3
    assert mut["score"] == 0.75
    assert mut["per_task"]["task_01"]["survived"] == 1

    qual = collect_quality(quality_rows)
    assert qual["mean_weighted"] == 79.0
    assert qual["below_gate"] == ["task_02"]


def test_build_metrics_shape(tmp_path):
    settings = load_settings()
    state = StateMachine(tmp_path / "state.json")
    metrics = build_metrics(
        settings,
        state,
        _summary(),
        [{"task_id": "task_01", "attempted": 1, "detected": 1, "survived": 0, "invalid": 0, "score": 1.0, "error": ""}],
        [{"task_id": "task_01", "weighted_score": 90.0, "below_gate": False, "criteria": {k: {"score": 90} for k in WEIGHTS}}],
        llm_log=tmp_path / "no_log.jsonl",  # missing telemetry -> zeros, no crash
    )

    assert metrics["schema"] == "repoforge.metrics.v1"
    assert metrics["llm"]["calls"] == 0
    assert metrics["mutation"]["score"] == 1.0
    assert metrics["quality"]["mean_weighted"] == 90.0
    assert isinstance(metrics["stages"], list)


# --- report orchestration ------------------------------------------------------


def test_report_writes_all_artifacts(tmp_path, monkeypatch):
    settings, state = _setup(tmp_path, monkeypatch)
    calls = _stub_work(monkeypatch)  # includes a counting harbor.validate fake

    artifacts = report(settings, state, SimpleNamespace(revalidate=False))

    assert calls["mutate"] == 1
    assert calls["score"] == 1
    assert calls["revalidate"] == 0

    assert set(artifacts) == {
        "submission_report",
        "mutation_report",
        "quality_scores",
        "metrics",
    }
    for path in artifacts.values():
        assert Path(path).is_file()

    mutation = json.loads((tmp_path / "mutation_report").read_text(encoding="utf-8"))
    assert mutation["schema"] == "repoforge.mutation.v1"
    assert mutation["rows"][0]["score"] == 1.0
    assert mutation["rows"][0]["detected"] == 4

    quality = json.loads((tmp_path / "quality_scores").read_text(encoding="utf-8"))
    assert quality["schema"] == "repoforge.quality.v1"
    assert quality["rows"][0]["weighted_score"] == 88.0
    assert quality["rows"][0]["below_gate"] is False
    assert quality["gate"] == 80.0

    metrics = json.loads((tmp_path / "metrics").read_text(encoding="utf-8"))
    assert metrics["schema"] == "repoforge.metrics.v1"
    assert metrics["validation"]["runs"] == 2
    assert metrics["mutation"]["attempted"] == 4
    assert metrics["quality"]["mean_weighted"] == 88.0

    submission = (tmp_path / "submission").read_text(encoding="utf-8")
    assert "# RepoForge AI - Innodata AI Hackathon Track 1 submission" in submission
    assert "| task_01 |" in submission
    assert "0.0 (want 0.0) ok" in submission
    assert "1.0 (want 1.0) ok" in submission
    assert "88" in submission
    assert "Mutation testing" in submission
    assert "Quality scoring" in submission
    assert "reports/failure_cases.md" in submission
    assert "harbor run -p <task_dir> -a nop" in submission


def test_report_revalidates_stale_summary(tmp_path, monkeypatch):
    settings, state = _setup(
        tmp_path, monkeypatch, age_sec=3 * 3600  # 180 min > 120 min limit
    )
    calls = _stub_work(monkeypatch)

    report(settings, state, SimpleNamespace(revalidate=False))

    assert calls["revalidate"] == 1


def test_report_revalidate_flag_forces_rerun(tmp_path, monkeypatch):
    settings, state = _setup(tmp_path, monkeypatch)  # fresh summary
    calls = _stub_work(monkeypatch)

    report(settings, state, SimpleNamespace(revalidate=True))

    assert calls["revalidate"] == 1


def test_report_refuses_when_validation_not_passed(tmp_path, monkeypatch):
    settings, state = _setup(tmp_path, monkeypatch, all_passed=False)
    _stub_work(monkeypatch)

    with pytest.raises(RuntimeError, match="not all-passed"):
        report(settings, state, SimpleNamespace(revalidate=False))


def test_report_cli_flag_parses():
    from repoforge.cli import build_parser

    assert build_parser().parse_args(["report", "--revalidate"]).revalidate is True
    assert build_parser().parse_args(["report"]).revalidate is False
