"""Phase 7 - metrics: API usage, validation runtimes, mutation and quality.

Everything is derived from artifacts the earlier phases already wrote:
``logs/llm_calls.jsonl`` (telemetry), ``reports/validation_summary.json``,
the mutation/quality reports and the pipeline state history.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from repoforge.config import LOGS_DIR, Settings
from repoforge.state import StateMachine

LLM_LOG = LOGS_DIR / "llm_calls.jsonl"
SCHEMA = "repoforge.metrics.v1"


def collect_llm_usage(log_path: Path | None = None) -> dict:
    path = log_path or LLM_LOG
    empty = {
        "calls": 0,
        "ok": 0,
        "failed": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "latency_sec": 0.0,
        "by_purpose": {},
    }
    if not path.is_file():
        return empty
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    by_purpose: dict[str, dict] = {}
    for row in rows:
        prefix = str(row.get("purpose", "unknown")).split("-")[0]
        bucket = by_purpose.setdefault(
            prefix,
            {"calls": 0, "failed": 0, "prompt_tokens": 0, "completion_tokens": 0, "latency_sec": 0.0},
        )
        bucket["calls"] += 1
        bucket["failed"] += 0 if row.get("ok") else 1
        bucket["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        bucket["completion_tokens"] += int(row.get("completion_tokens") or 0)
        bucket["latency_sec"] += round(int(row.get("latency_ms") or 0) / 1000, 3)

    ok_rows = [r for r in rows if r.get("ok")]
    return {
        "calls": len(rows),
        "ok": len(ok_rows),
        "failed": len(rows) - len(ok_rows),
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
        "latency_sec": round(sum(int(r.get("latency_ms") or 0) for r in rows) / 1000, 3),
        "by_purpose": dict(sorted(by_purpose.items())),
    }


def collect_validation(summary: dict) -> dict:
    runs = [run for report in summary.get("reports", []) for run in report.get("runs", [])]
    return {
        "tasks_total": summary.get("tasks_total", 0),
        "tasks_accepted": summary.get("tasks_accepted", 0),
        "runs": len(runs),
        "rewards": {
            f"{run.get('task_id')}/{run.get('agent')}": run.get("reward") for run in runs
        },
        "runtime_sec_total": round(
            sum(float(run.get("runtime_sec") or 0) for run in runs), 3
        ),
        "validation_generated_at": summary.get("generated_at", ""),
    }


def collect_mutation(mutation_rows: list[dict]) -> dict:
    attempted = sum(r.get("attempted", 0) for r in mutation_rows)
    detected = sum(r.get("detected", 0) for r in mutation_rows)
    survived = sum(r.get("survived", 0) for r in mutation_rows)
    invalid = sum(r.get("invalid", 0) for r in mutation_rows)
    valid = detected + survived
    return {
        "tasks": len(mutation_rows),
        "attempted": attempted,
        "detected": detected,
        "survived": survived,
        "invalid": invalid,
        "score": round(detected / valid, 4) if valid else None,
        "per_task": {
            r["task_id"]: {
                "attempted": r.get("attempted", 0),
                "detected": r.get("detected", 0),
                "survived": r.get("survived", 0),
                "invalid": r.get("invalid", 0),
                "score": r.get("score"),
                "error": r.get("error", ""),
            }
            for r in mutation_rows
        },
    }


def collect_quality(quality_rows: list[dict]) -> dict:
    scores = [r.get("weighted_score") for r in quality_rows if r.get("weighted_score") is not None]
    return {
        "tasks": len(quality_rows),
        "mean_weighted": round(sum(scores) / len(scores), 1) if scores else None,
        "min_weighted": min(scores) if scores else None,
        "below_gate": [r["task_id"] for r in quality_rows if r.get("below_gate")],
        "per_task": {
            r["task_id"]: {
                "weighted_score": r.get("weighted_score"),
                "below_gate": r.get("below_gate", False),
                "criteria": {
                    k: v.get("score") for k, v in r.get("criteria", {}).items()
                },
            }
            for r in quality_rows
        },
    }


def build_metrics(
    settings: Settings,
    state: StateMachine,
    summary: dict,
    mutation_rows: list[dict],
    quality_rows: list[dict],
    *,
    llm_log: Path | None = None,
) -> dict:
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repository": settings.repo_name,
        "base_commit": settings.base_commit,
        "llm": collect_llm_usage(llm_log),
        "validation": collect_validation(summary),
        "mutation": collect_mutation(mutation_rows),
        "quality": collect_quality(quality_rows),
        "stages": list(state.state.history),
    }
