"""Phase 7 - mutation testing for the generated feature tests.

Each added line of the reference patch is dropped one at a time in a
disposable worktree ("disable a newly added behaviour", blueprint 16.2); the
feature tests must catch the mutation. Mutations that do not produce a runnable
suite (syntax breakage) are counted as invalid, never as detected:

    mutation score = detected valid / (detected + survived valid)

Counts are always reported as measured - no score is claimed that was not
actually run (blueprint 16.4).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from repoforge.config import Settings
from repoforge.generator.worktree import (
    create_worktree,
    install_editable,
    remove_worktree,
    restore_baseline_install,
    run_cmd,
    run_pytest,
)
from repoforge.schemas import TaskSpec

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


@dataclass
class MutationPoint:
    """One droppable added line, located in the NEW file."""

    path: str  # repo-relative
    line_no: int  # 1-based line number after the patch is applied
    preview: str  # the dropped content, trimmed for the report


@dataclass
class TaskMutationReport:
    task_id: str
    attempted: int = 0
    detected: int = 0
    survived: int = 0
    invalid: int = 0
    sampled_from: int = 0  # total added lines before any cap
    error: str = ""
    mutations: list[dict] = field(default_factory=list)

    @property
    def valid(self) -> int:
        return self.detected + self.survived

    @property
    def score(self) -> float | None:
        """Detected / valid; None when nothing valid was measured."""
        return round(self.detected / self.valid, 4) if self.valid else None


def parse_added_lines(patch_text: str) -> list[MutationPoint]:
    """Map every ``+`` line of a unified diff to its position in the new file."""
    points: list[MutationPoint] = []
    current_path = ""
    new_line = 0
    in_hunk = False
    for raw in patch_text.splitlines():
        if raw.startswith("+++ "):
            current_path = raw[4:].strip()
            if current_path.startswith("b/"):
                current_path = current_path[2:]
            in_hunk = False
            continue
        match = _HUNK_RE.match(raw)
        if match:
            new_line = int(match.group(3))
            in_hunk = True
            continue
        if not in_hunk or not current_path:
            continue
        if raw.startswith("\\"):
            continue  # "\ No newline at end of file" marker
        if raw.startswith("+"):
            points.append(MutationPoint(current_path, new_line, raw[1:].strip()[:100]))
            new_line += 1
        elif raw.startswith("-"):
            continue  # removed lines do not consume new-file positions
        else:
            new_line += 1  # context line
    return points


def sample_points(points: list[MutationPoint], cap: int) -> list[MutationPoint]:
    """Deterministic even sample when the patch adds more lines than the cap."""
    if cap <= 0 or len(points) <= cap:
        return points
    step = len(points) / cap
    return [points[int(i * step)] for i in range(cap)]


def _classify(run, expected_ids: int) -> str:
    if run.errors or (run.passed == 0 and run.failed == 0):
        return "invalid"  # mutation broke collection/syntax: not a valid mutant
    if run.failed > 0:
        return "detected"
    if run.passed == expected_ids:
        return "survived"
    return "invalid"  # inconclusive: not every feature test ran to a result


def mutate_task(
    settings: Settings,
    spec: TaskSpec,
    *,
    test_dir: str = "tests",
    max_points: int | None = None,
    timeout: int = 600,
) -> TaskMutationReport:
    """Drop each sampled added patch line and check the feature tests notice."""
    cap = settings.mutation_max_per_task if max_points is None else max_points
    report = TaskMutationReport(task_id=spec.id)
    patch_path = Path(spec.solution_patch)
    feature_paths = [Path(p) for p in spec.feature_tests]
    if not patch_path.is_file():
        report.error = f"patch missing: {patch_path}"
        return report
    if not feature_paths or not all(p.is_file() for p in feature_paths):
        report.error = "feature test file(s) missing"
        return report

    all_points = parse_added_lines(patch_path.read_text(encoding="utf-8"))
    report.sampled_from = len(all_points)
    points = sample_points(all_points, cap)
    if not points:
        report.error = "patch adds no lines to mutate"
        return report

    task_key = f"{spec.id}_mut"
    worktree = create_worktree(settings, task_key)
    staged: list[Path] = []
    originals: dict[str, str] = {}
    try:
        install_editable(settings, worktree)

        apply = run_cmd(["git", "apply", str(patch_path)], cwd=worktree, timeout=120)
        if apply.returncode != 0:
            report.error = (
                "patch does not apply in the mutation worktree: "
                + (apply.stderr or apply.stdout or "").strip()[-400:]
            )
            return report

        # Stage the feature tests and confirm the full implementation is green.
        rel_targets: list[str] = []
        for feature in feature_paths:
            target = worktree / test_dir / feature.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(feature, target)
            staged.append(target)
            rel_targets.append(f"{test_dir}/{feature.name}")

        green = run_pytest(settings, worktree, ["-q", "--tb=no", *rel_targets], timeout=timeout)
        if green.errors or green.failed or not green.passed:
            report.error = (
                f"feature tests not green with the full patch ({green.summary}); "
                "mutation testing skipped"
            )
            return report
        expected_ids = green.passed

        for point in points:
            path = worktree / point.path
            if not path.is_file():
                report.invalid += 1
                continue
            if point.path not in originals:
                originals[point.path] = path.read_text(encoding="utf-8")
            lines = originals[point.path].splitlines(keepends=True)
            if point.line_no > len(lines):
                report.invalid += 1
                continue

            mutated = lines[: point.line_no - 1] + lines[point.line_no :]
            path.write_text("".join(mutated), encoding="utf-8", newline="\n")
            try:
                run = run_pytest(
                    settings, worktree, ["-q", "--tb=no", *rel_targets], timeout=timeout
                )
                outcome = _classify(run, expected_ids)
            finally:
                path.write_text(originals[point.path], encoding="utf-8", newline="\n")

            report.attempted += 1
            if outcome == "detected":
                report.detected += 1
            elif outcome == "survived":
                report.survived += 1
            else:
                report.invalid += 1
            report.mutations.append(
                {
                    "path": point.path,
                    "line_no": point.line_no,
                    "preview": point.preview,
                    "outcome": outcome,
                }
            )
        return report
    finally:
        # Restored originals first so `git worktree remove --force` is clean.
        for rel, text in originals.items():
            target = worktree / rel
            if target.is_file():
                target.write_text(text, encoding="utf-8", newline="\n")
        remove_worktree(settings, task_key)
        try:
            restore_baseline_install(settings)
        except RuntimeError:
            pass  # nothing was installed differently if we failed before install
