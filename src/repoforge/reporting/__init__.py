"""Phase 7 - the final report: mutation testing, quality scoring, metrics.

``report`` is the last stage (VALIDATED -> REPORTED). It:

1. re-runs ``repoforge.harbor.validate`` when the validation summary is older
   than ``VALIDATION_MAX_AGE_MIN`` or ``--revalidate`` was passed;
2. measures mutation scores for every task (feature tests must kill each
   dropped patch line);
3. scores task quality with the blueprint's fixed weights (LLM + local
   evidence);
4. aggregates metrics from the LLM telemetry log, validation runs and the
   state history;
5. renders ``reports/submission.md``.

Artifacts written: ``reports/{mutation_report,quality_scores,metrics}.json``
and ``reports/submission.md``.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import REPORTS_DIR, Settings
from repoforge.generator import APPROVED_SPECS, TASK_SET
from repoforge.harbor import VALIDATION_SUMMARY
from repoforge.llm import LLMClient
from repoforge.quality.mutation import TaskMutationReport, mutate_task
from repoforge.quality.scorer import QUALITY_GATE, WEIGHTS, score_task
from repoforge.reporting.metrics import build_metrics
from repoforge.reporting.submission import render_submission
from repoforge.schemas import ApprovedSpecs, RepoAnalysis, TaskSet
from repoforge.state import StateMachine

MUTATION_REPORT = REPORTS_DIR / "mutation_report.json"
QUALITY_SCORES = REPORTS_DIR / "quality_scores.json"
METRICS = REPORTS_DIR / "metrics.json"
SUBMISSION = REPORTS_DIR / "submission.md"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _is_stale(path: Path, settings: Settings) -> bool:
    age_min = (time.time() - path.stat().st_mtime) / 60.0
    return age_min > settings.validation_max_age_min


def _mutation_row(row: TaskMutationReport) -> dict:
    payload = asdict(row)
    payload["valid"] = row.valid
    payload["score"] = row.score
    return payload


def _validation_facts(summary: dict, task_id: str) -> str:
    for report in summary.get("reports", []):
        if report.get("task_id") != task_id:
            continue
        parts = []
        for run in report.get("runs", []):
            verdict = "ok" if run.get("passed") else "FAIL"
            parts.append(
                f"{run.get('agent')}={run.get('reward')} "
                f"(want {run.get('expected_reward')}) {verdict}"
            )
        return ", ".join(parts) or "no runs recorded"
    return "not validated"


def report(settings: Settings, state: StateMachine, options=None) -> dict[str, str] | None:
    revalidate = bool(getattr(options, "revalidate", False))

    # --- 1) validation freshness -------------------------------------------
    if revalidate or not VALIDATION_SUMMARY.is_file() or _is_stale(VALIDATION_SUMMARY, settings):
        from repoforge.harbor import validate as run_validate

        reason = "--revalidate" if revalidate else "summary missing or older than VALIDATION_MAX_AGE_MIN"
        print(f"validation summary stale ({reason}); re-running 'repoforge validate' ...")
        run_validate(settings, state, SimpleNamespace(only=""))

    summary = json.loads(VALIDATION_SUMMARY.read_text(encoding="utf-8"))
    if not summary.get("all_passed"):
        raise RuntimeError(
            "validation is not all-passed - fix the failing tasks with "
            "'repoforge validate --only <task_id>' before reporting"
        )

    # --- 2) task inputs -----------------------------------------------------
    task_path = Path(state.state.artifacts.get("task_set", str(TASK_SET)))
    task_set = TaskSet.model_validate_json(task_path.read_text(encoding="utf-8"))
    approved_path = Path(state.state.artifacts.get("approved_specs", str(APPROVED_SPECS)))
    approved = ApprovedSpecs.model_validate_json(approved_path.read_text(encoding="utf-8"))
    candidates = {c.id: c for c in approved.specs}
    kb_path = Path(state.state.artifacts.get("knowledge_base", str(KNOWLEDGE_BASE)))
    kb = RepoAnalysis.model_validate_json(kb_path.read_text(encoding="utf-8"))
    test_dir = (kb.test_dirs[0] if kb.test_dirs else "tests").split("/")[0]
    sibling_titles = {s.id: s.title for s in task_set.tasks}

    # --- 3) mutation testing ------------------------------------------------
    mutation_rows: list[dict] = []
    for spec in task_set.tasks:
        print(f"mutation testing {spec.id} ...")
        try:
            row = mutate_task(settings, spec, test_dir=test_dir)
        except Exception as e:  # noqa: BLE001 - one broken task must not kill the report
            row = TaskMutationReport(task_id=spec.id, error=f"{type(e).__name__}: {e}")
        mutation_rows.append(_mutation_row(row))
        detail = (
            f"score {row.score} ({row.detected}/{row.valid} valid)"
            if row.score is not None
            else (row.error or "no valid mutations")
        )
        print(f"  {spec.id}: {detail}")

    _write_json(
        MUTATION_REPORT,
        {
            "schema": "repoforge.mutation.v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "method": "drop each added patch line; feature tests must fail",
            "rows": mutation_rows,
        },
    )

    # --- 4) quality scoring (LLM) ------------------------------------------
    mutation_by_id = {r["task_id"]: r for r in mutation_rows}
    quality_rows: list[dict] = []
    client = LLMClient(settings)
    try:
        for spec in task_set.tasks:
            candidate = candidates.get(spec.candidate_id)
            if candidate is None:
                raise RuntimeError(
                    f"{spec.id}: candidate '{spec.candidate_id}' not in approved specs"
                )
            instruction = Path(spec.instruction_path).read_text(encoding="utf-8")
            patch = Path(spec.solution_patch).read_text(encoding="utf-8")
            feature_tests = "\n".join(
                Path(p).read_text(encoding="utf-8") for p in spec.feature_tests
            )
            mut = mutation_by_id.get(spec.id, {})
            counts = (
                f"{mut.get('attempted', 0)} attempted, {mut.get('detected', 0)} detected, "
                f"{mut.get('survived', 0)} survived, {mut.get('invalid', 0)} invalid"
            )
            siblings = [
                title for sid, title in sibling_titles.items() if sid != spec.id
            ]
            print(f"scoring quality for {spec.id} ...")
            row = score_task(
                client,
                spec,
                candidate,
                instruction=instruction,
                patch=patch,
                feature_tests=feature_tests,
                sibling_titles=siblings,
                mutation_score=mut.get("score"),
                mutation_counts=counts,
                validation_facts=_validation_facts(summary, spec.id),
            )
            quality_rows.append(row)
            flag = " FLAG" if row["below_gate"] else ""
            print(f"  {spec.id}: weighted {row['weighted_score']}/100{flag}")
    finally:
        client.close()

    _write_json(
        QUALITY_SCORES,
        {
            "schema": "repoforge.quality.v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "gate": QUALITY_GATE,
            "weights": dict(WEIGHTS),
            "rows": quality_rows,
        },
    )

    # --- 5) metrics + submission -------------------------------------------
    metrics = build_metrics(settings, state, summary, mutation_rows, quality_rows)
    _write_json(METRICS, metrics)

    submission = render_submission(settings, summary, mutation_rows, quality_rows, metrics)
    SUBMISSION.parent.mkdir(parents=True, exist_ok=True)
    SUBMISSION.write_text(submission, encoding="utf-8", newline="\n")

    print(f"report written -> {SUBMISSION}")
    return {
        "submission_report": str(SUBMISSION),
        "mutation_report": str(MUTATION_REPORT),
        "quality_scores": str(QUALITY_SCORES),
        "metrics": str(METRICS),
    }
