"""Phase 7 - render ``reports/submission.md`` from measured artifacts only.

Every number in the submission comes from a validation run, a mutation run or
the LLM telemetry log; nothing is estimated. Where a measurement was not
possible the table says so instead of showing a fabricated score.
"""

from __future__ import annotations

from datetime import datetime, timezone

from repoforge.config import Settings
from repoforge.quality.scorer import QUALITY_GATE, WEIGHTS


def _fmt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        text = f"{value:.3f}".rstrip("0")
        if text.endswith("."):
            text += "0"  # keep one decimal: 0.0 stays "0.0", 1.0 stays "1.0"
        return text
    return str(value)


def _reward_cell(runs: list[dict], agent: str) -> str:
    for run in runs:
        if run.get("agent") == agent:
            reward = run.get("reward")
            expected = run.get("expected_reward")
            mark = "ok" if run.get("passed") else "MISMATCH"
            return f"{_fmt(reward)} (want {_fmt(expected)}) {mark}"
    return "missing"


def render_submission(
    settings: Settings,
    summary: dict,
    mutation_rows: list[dict],
    quality_rows: list[dict],
    metrics: dict,
) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    mutation_by_id = {r["task_id"]: r for r in mutation_rows}
    quality_by_id = {r["task_id"]: r for r in quality_rows}

    lines: list[str] = []
    add = lines.append

    add("# RepoForge AI - Innodata AI Hackathon Track 1 submission")
    add("")
    add(
        f"Generated {now}. All scores below were measured, not estimated."
    )
    add("")
    add("## Snapshot")
    add("")
    add("| Field | Value |")
    add("| --- | --- |")
    add(f"| Repository | `{settings.repo_name}` |")
    add(f"| Base commit | `{settings.base_commit}` (tag `{settings.repo_tag}`) |")
    add(f"| Tasks | {summary.get('tasks_total', 0)} |")
    add(
        f"| Validation | "
        f"{'ALL PASSED' if summary.get('all_passed') else 'INCOMPLETE'} "
        f"({summary.get('tasks_accepted', 0)}/{summary.get('tasks_total', 0)} accepted) |"
    )
    add(f"| Validation run at | {summary.get('generated_at', 'n/a')} |")
    add("")

    add("## Task set")
    add("")
    add(
        "| Task | Feature | NOP | Oracle | Mutation | Quality | Gate |"
    )
    add("| --- | --- | --- | --- | --- | --- | --- |")
    for task in summary.get("reports", []):
        task_id = task["task_id"]
        runs = task.get("runs", [])
        mut = mutation_by_id.get(task_id, {})
        qual = quality_by_id.get(task_id, {})
        mut_cell = _fmt(mut.get("score"))
        if mut.get("score") is None and mut.get("error"):
            mut_cell = f"error: {mut['error'][:40]}"
        qual_cell = _fmt(qual.get("weighted_score"))
        gate_cell = "-"
        if qual:
            gate_cell = "FLAG" if qual.get("below_gate") else "ok"
        title = qual.get("title") or task_id
        add(
            f"| {task_id} | {title} | {_reward_cell(runs, 'nop')} | "
            f"{_reward_cell(runs, 'oracle')} | {mut_cell} | {qual_cell} | {gate_cell} |"
        )
    add("")
    add(
        f"Quality gate: weighted score < {QUALITY_GATE:.0f}/100 is flagged for "
        "human review. A quality score never overrides Harbor validation: a task "
        "that failed NOP/Oracle is not accepted regardless of its score."
    )
    add("")

    add("## Validation contract (Harbor NOP / Oracle)")
    add("")
    add(
        "`tests/test.sh` runs the fail_to_pass feature tests and the "
        "pass_to_pass regression suite and writes a single reward: `1.0` only if "
        "both exit 0. NOP (no agent) must score "
        f"{_fmt(settings.expected_nop_reward)}, Oracle (reference solution) must "
        f"score {_fmt(settings.expected_oracle_reward)}, for every task."
    )
    add("")
    add("Evidence: `reports/<task_id>/{nop,oracle}/<timestamp>/.../verifier/`")
    add("")

    add("## Mutation testing")
    add("")
    add(
        "Method: every added line of the reference patch is dropped one at a time "
        "in a disposable worktree; the feature tests must catch the mutation "
        "(\"disable a newly added behaviour\"). Mutations that break collection "
        "or syntax are counted as invalid and excluded from the score. "
        "`score = detected / (detected + survived)`."
    )
    add("")
    mut_metrics = metrics.get("mutation", {})
    add(
        f"Totals: {mut_metrics.get('attempted', 0)} attempted, "
        f"{mut_metrics.get('detected', 0)} detected, "
        f"{mut_metrics.get('survived', 0)} survived, "
        f"{mut_metrics.get('invalid', 0)} invalid, "
        f"score {_fmt(mut_metrics.get('score'))}."
    )
    add("")
    add("| Task | Attempted | Detected | Survived | Invalid | Score |")
    add("| --- | --- | --- | --- | --- | --- |")
    for row in mutation_rows:
        add(
            f"| {row['task_id']} | {row.get('attempted', 0)} | "
            f"{row.get('detected', 0)} | {row.get('survived', 0)} | "
            f"{row.get('invalid', 0)} | {_fmt(row.get('score'))} |"
        )
    add("")

    add("## Quality scoring (internal QA, blueprint weights)")
    add("")
    add("| Criterion | Weight |")
    add("| --- | --- |")
    for name, weight in WEIGHTS.items():
        add(f"| {name.replace('_', ' ')} | {weight:.0%} |")
    add("")
    add("| Task | " + " | ".join(k.replace("_", " ") for k in WEIGHTS) + " | Weighted |")
    add("| --- | " + " | ".join("---" for _ in WEIGHTS) + " | --- |")
    for row in quality_rows:
        cells = " | ".join(
            _fmt(row.get("criteria", {}).get(k, {}).get("score")) for k in WEIGHTS
        )
        add(f"| {row['task_id']} | {cells} | {_fmt(row.get('weighted_score'))} |")
    add("")
    flagged = metrics.get("quality", {}).get("below_gate", [])
    if flagged:
        add(f"**Flagged for human review (score < {QUALITY_GATE:.0f}):** {', '.join(flagged)}")
    else:
        add(f"All tasks scored >= {QUALITY_GATE:.0f}/100.")
    add("")

    add("## Execution metrics")
    add("")
    llm = metrics.get("llm", {})
    val = metrics.get("validation", {})
    add("| Metric | Value |")
    add("| --- | --- |")
    add(f"| LLM calls (ok/failed) | {llm.get('calls', 0)} ({llm.get('ok', 0)}/{llm.get('failed', 0)}) |")
    add(
        f"| LLM tokens (prompt/completion) | "
        f"{llm.get('prompt_tokens', 0)} / {llm.get('completion_tokens', 0)} |"
    )
    add(f"| LLM latency (total) | {llm.get('latency_sec', 0)} s |")
    add(
        f"| Harbor runs | {val.get('runs', 0)} "
        f"({val.get('runtime_sec_total', 0)} s total) |"
    )
    add(f"| Mutation runs | {mut_metrics.get('attempted', 0)} feature-test runs |")
    add("")
    if llm.get("by_purpose"):
        add("LLM usage by purpose:")
        add("")
        add("| Purpose | Calls | Prompt tok | Completion tok | Latency s |")
        add("| --- | --- | --- | --- | --- |")
        for purpose, bucket in llm["by_purpose"].items():
            add(
                f"| {purpose} | {bucket['calls']} | {bucket['prompt_tokens']} | "
                f"{bucket['completion_tokens']} | {bucket['latency_sec']} |"
            )
        add("")

    add("## Known issues and failure cases")
    add("")
    add(
        "Every infrastructure failure found while building this factory, with the "
        "fix, is documented in `reports/failure_cases.md` (Harbor install "
        "constraints, console encoding, platform-specific test ids, missing `less`, "
        "CRLF patch on the LF image, and more)."
    )
    add("")

    add("## Reproduction")
    add("")
    add("```bash")
    add("repoforge doctor          # prerequisites")
    add("repoforge status           # stage + artifacts")
    add(f"repoforge validate         # rebuild + NOP/Oracle gate (fresh if > {settings.validation_max_age_min} min old)")
    add("repoforge report           # mutation + quality + metrics + this document")
    add("```")
    add("")
    add(
        "Validation commands used per task "
        "(from `task.toml` / `tests/test.sh`):"
    )
    add("")
    add("```bash")
    add(f"harbor run -p <task_dir> -a nop    {settings.harbor_run_args}   # -> {_fmt(settings.expected_nop_reward)}")
    add(f"harbor run -p <task_dir> -a oracle {settings.harbor_run_args}   # -> {_fmt(settings.expected_oracle_reward)}")
    add("```")
    add("")
    return "\n".join(lines)
