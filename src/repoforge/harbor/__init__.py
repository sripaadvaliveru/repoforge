"""Phase 6 - Harbor packaging and the NOP/Oracle validation gate.

``validate`` builds each task package, rebuilds the manifests inside the
image, then runs both agents: NOP must score ``NOP_REWARD`` (0.0) and Oracle
``ORACLE_REWARD`` (1.0) for every task. The stage only advances when the
whole task set passes.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from repoforge.config import BASELINE_RECORD, REPORTS_DIR, Settings
from repoforge.generator import TASK_SET
from repoforge.harbor import manifests, package_builder, runner
from repoforge.schemas import (
    ApprovedSpecs,
    FeatureCandidate,
    RepoAnalysis,
    TaskSet,
    TaskValidationReport,
    ValidationRun,
)
from repoforge.state import StateMachine

VALIDATION_SUMMARY = REPORTS_DIR / "validation_summary.json"
SUMMARY_SCHEMA = "repoforge.validation.v2"


def _load_approved(state: StateMachine) -> ApprovedSpecs:
    from repoforge.generator import APPROVED_SPECS

    path = Path(state.state.artifacts.get("approved_specs", str(APPROVED_SPECS)))
    if not path.is_file():
        raise RuntimeError("approved specs missing - run 'repoforge review --approve ...' first")
    return ApprovedSpecs.model_validate_json(path.read_text(encoding="utf-8"))


def _load_kb(state: StateMachine) -> RepoAnalysis:
    from repoforge.analyzer import KNOWLEDGE_BASE

    path = Path(state.state.artifacts.get("knowledge_base", str(KNOWLEDGE_BASE)))
    if not path.is_file():
        raise RuntimeError("knowledge base missing - run 'repoforge analyze' first")
    return RepoAnalysis.model_validate_json(path.read_text(encoding="utf-8"))


def _load_baseline() -> dict:
    if BASELINE_RECORD.is_file():
        try:
            return json.loads(BASELINE_RECORD.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _previous_reports() -> dict[str, TaskValidationReport]:
    """Reports already on disk, so ``--only`` retries merge instead of reset."""
    if not VALIDATION_SUMMARY.is_file():
        return {}
    try:
        data = json.loads(VALIDATION_SUMMARY.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if data.get("schema") != SUMMARY_SCHEMA:
        return {}
    reports: dict[str, TaskValidationReport] = {}
    for row in data.get("reports", []):
        try:
            report = TaskValidationReport.model_validate(row)
        except ValueError:
            continue
        reports[report.task_id] = report
    return reports


def _write_summary(
    task_set: TaskSet,
    reports: dict[str, TaskValidationReport],
    *,
    validated_now: list[str],
) -> dict:
    previous: dict = {}
    if VALIDATION_SUMMARY.is_file():
        try:
            previous = json.loads(VALIDATION_SUMMARY.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}
    # Preserve the Phase 1 reference-task evidence across v2 rewrites.
    phase1 = (
        previous.get("phase1_reference")
        if previous.get("schema") == SUMMARY_SCHEMA
        else (previous or None)
    )

    task_ids = {t.id for t in task_set.tasks}
    ordered: list[dict] = []
    for tid in sorted(reports):
        if tid not in task_ids:
            continue
        row = reports[tid].model_dump(mode="json")
        row["accepted"] = reports[tid].accepted  # property, not a model field
        ordered.append(row)
    accepted = sum(1 for row in ordered if row["accepted"])
    summary: dict = {
        "schema": SUMMARY_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repository": task_set.repository,
        "base_commit": task_set.base_commit,
        "tasks_total": len(task_set.tasks),
        "tasks_accepted": accepted,
        "all_passed": accepted == len(task_set.tasks) and len(ordered) == len(task_set.tasks),
        "validated_now": validated_now,
        "reports": ordered,
    }
    if phase1:
        summary["phase1_reference"] = phase1

    VALIDATION_SUMMARY.parent.mkdir(parents=True, exist_ok=True)
    VALIDATION_SUMMARY.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return summary


def validate(
    settings: Settings, state: StateMachine, options=None
) -> dict[str, str] | None:
    only = {
        part.strip()
        for part in (getattr(options, "only", "") or "").split(",")
        if part.strip()
    }

    task_path = Path(state.state.artifacts.get("task_set", str(TASK_SET)))
    if not task_path.is_file():
        raise RuntimeError("task set missing - run 'repoforge generate' first")
    task_set = TaskSet.model_validate_json(task_path.read_text(encoding="utf-8"))
    if not task_set.tasks:
        raise RuntimeError("task set is empty - run 'repoforge generate' first")

    unknown = only - {t.id for t in task_set.tasks}
    if unknown:
        raise RuntimeError(f"unknown task ids in --only: {sorted(unknown)}")

    approved = _load_approved(state)
    candidates: dict[str, FeatureCandidate] = {c.id: c for c in approved.specs}
    kb = _load_kb(state)
    test_dir = (kb.test_dirs[0] if kb.test_dirs else "tests").split("/")[0]
    baseline = _load_baseline()
    baseline_count = int(baseline.get("collected_test_count", 0) or 0)

    selected = [t for t in task_set.tasks if not only or t.id in only]
    reports = _previous_reports()
    failures: list[str] = []

    for spec in selected:
        candidate = candidates.get(spec.candidate_id)
        if candidate is None:
            raise RuntimeError(
                f"{spec.id}: candidate '{spec.candidate_id}' not found in approved specs"
            )
        task_dir = Path(spec.task_dir)
        print(f"validating {spec.id} (candidate '{spec.candidate_id}') ...")

        package_builder.build_package(
            spec, candidate, settings, test_dir=test_dir, baseline=baseline
        )

        image_tag = f"repoforge/{spec.id}"
        manifests.build_image(task_dir, image_tag)
        f2p, p2p = manifests.regenerate_manifests(
            task_dir, image_tag, spec, baseline_count=baseline_count
        )
        spec.fail_to_pass = f2p
        spec.pass_to_pass = p2p
        manifests.write_manifests(task_dir, f2p, p2p)
        package_builder.write_readme(
            spec,
            candidate,
            settings,
            test_dir=test_dir,
            f2p_count=len(f2p),
            p2p_count=len(p2p),
            baseline=baseline,
        )
        print(f"  manifests: {len(f2p)} fail_to_pass, {len(p2p)} pass_to_pass (in-image)")

        runs: list[ValidationRun] = []
        for agent in ("nop", "oracle"):
            outcome = runner.run_agent(task_dir, agent, REPORTS_DIR / spec.id, settings)
            runs.append(
                ValidationRun(
                    task_id=spec.id,
                    agent=agent,
                    reward=outcome["reward"],
                    expected_reward=outcome["expected"],
                    passed=outcome["passed"],
                    feature_tests_ok=outcome["feature_ok"],
                    regression_tests_ok=outcome["regression_ok"],
                    job_dir=outcome["job_dir"],
                    runtime_sec=outcome["runtime"],
                )
            )
            print(
                f"  {spec.id} {agent}: reward={outcome['reward']} "
                f"(expected {outcome['expected']})"
            )

        report = TaskValidationReport(task_id=spec.id, runs=runs)
        reports[spec.id] = report
        if not report.accepted:
            bad = [r for r in runs if not r.passed]
            failures.append(
                f"{spec.id}: "
                + ", ".join(
                    f"{r.agent.value}={r.reward} (want {r.expected_reward})" for r in bad
                )
                + f" - logs: {REPORTS_DIR / spec.id}"
            )

    # Persist the authoritative in-image manifests into the task set.
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.write_text(task_set.model_dump_json(indent=2), encoding="utf-8")

    _write_summary(task_set, reports, validated_now=[t.id for t in selected])

    # Stage advances only when EVERY task has a passing report on record.
    accepted_ids = {tid for tid, rep in reports.items() if rep.accepted}
    not_accepted = [t.id for t in task_set.tasks if t.id not in accepted_ids]
    if not_accepted:
        lines = list(failures)
        failed_now = {f.split(":", 1)[0] for f in failures}
        lines += [
            f"{tid}: no passing validation on record - run 'repoforge validate --only {tid}'"
            for tid in not_accepted
            if tid not in failed_now
        ]
        raise RuntimeError(
            "validation incomplete:\n" + "\n".join(f"  - {line}" for line in lines)
        )

    print(f"validated {len(selected)} task(s) -> {VALIDATION_SUMMARY}")
    return {"validation_summary": str(VALIDATION_SUMMARY), "task_set": str(task_path)}
