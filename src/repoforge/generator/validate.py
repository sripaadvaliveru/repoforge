"""Per-task patch validation: the three gates a draft must pass.

1. ``apply``       - the reference patch applies cleanly to the pristine base;
2. ``base_feature`` - every feature test FAILS on the untouched base (a test
                      that already passes proves nothing about the feature);
3. ``patch_feature`` - with the patch applied, every feature test passes;
4. ``regression``  - the repository's full existing suite still passes with
                      the patch applied.

Failures carry the pytest/git tail so the generator can feed them back to the
model (self-healing, see reports/failure_cases.md).
"""

from __future__ import annotations

import ast
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from repoforge.config import Settings
from repoforge.generator.worktree import (
    collect_node_ids,
    run_cmd,
    run_pytest,
)

_TAIL_LINES = 25


@dataclass
class TaskValidation:
    ok: bool
    stage: str = ""
    detail: str = ""
    f2p_ids: list[str] = field(default_factory=list)
    base_summary: str = ""
    patch_summary: str = ""
    regression_summary: str = ""
    attempts: int = 1


def _tail(text: str, n: int = _TAIL_LINES) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


def _result_ids(output: str) -> tuple[set[str], set[str]]:
    """Return (passed, failed) node ids from pytest's ``-rA`` summary."""
    passed: set[str] = set()
    failed: set[str] = set()
    for line in output.splitlines():
        if line.startswith("PASSED "):
            passed.add(line[len("PASSED ") :].strip())
        elif line.startswith("FAILED "):
            failed.add(line[len("FAILED ") :].strip())
    return passed, failed


def _remove_tests(path: Path, names: set[str]) -> None:
    """Delete top-level test functions named in *names* from *path*.

    Tests that already pass on the base commit are not fail-to-pass tests: on
    the base they pass, so they prove nothing about the feature (a common case
    is asserting ``TypeError`` for a new keyword argument, which the base also
    raises for not knowing the keyword). Dropping them keeps the remaining
    suite exactly fail-to-pass without discarding an otherwise good file.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    def matching(nodes: list[ast.stmt]) -> list[ast.stmt]:
        return [
            n
            for n in nodes
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name in names
        ]

    targets = matching(tree.body)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            targets.extend(matching(node.body))
    if not targets:
        return

    lines = source.splitlines(keepends=True)
    spans = sorted(
        (
            min([n.lineno, *(d.lineno for d in n.decorator_list)]),
            n.end_lineno,
        )
        for n in targets
        if n.end_lineno is not None
    )
    for start, end in reversed(spans):
        del lines[start - 1 : end]
    path.write_text("".join(lines), encoding="utf-8")


def validate_task(
    settings: Settings,
    worktree: Path,
    patch_path: Path,
    feature_test_path: Path,
    *,
    test_dir: str = "tests",
    run_regression: bool = True,
    timeout: int = 1800,
) -> TaskValidation:
    # 1. The patch must apply cleanly to the pristine base.
    check = run_cmd(["git", "apply", "--check", str(patch_path)], cwd=worktree, timeout=120)
    if check.returncode != 0:
        return TaskValidation(
            ok=False,
            stage="apply",
            detail=f"git apply --check failed:\n{_tail((check.stderr or check.stdout or '') + chr(10) + patch_path.read_text(encoding='utf-8', errors='replace'))}",
        )

    # 2. Feature tests on the untouched base: all must fail.
    target_dir = worktree / test_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    staged = target_dir / feature_test_path.name
    shutil.copy(feature_test_path, staged)
    rel_feature = f"{test_dir}/{feature_test_path.name}"

    ids = collect_node_ids(settings, worktree, rel_feature)
    if not ids:
        return TaskValidation(
            ok=False,
            stage="base_feature",
            detail=f"no tests collected from {rel_feature}",
        )

    base_run = run_pytest(
        settings, worktree, ["-q", "--tb=no", "-rA", rel_feature], timeout=timeout
    )
    if base_run.errors:
        return TaskValidation(
            ok=False,
            stage="base_feature",
            detail=f"collection/fixture errors on base:\n{_tail(base_run.output)}",
        )

    passed, failed = _result_ids(base_run.output)
    trimmed = 0
    if passed and failed:
        # Some tests pass on base: they cannot be fail-to-pass. Drop them and
        # keep the genuinely failing ones instead of rejecting a useful file.
        names = {pid.split("::")[-1].split("[", 1)[0] for pid in passed}
        _remove_tests(feature_test_path, names)
        shutil.copy(feature_test_path, staged)
        trimmed = len(passed)
        ids = collect_node_ids(settings, worktree, rel_feature)
        if not ids:
            return TaskValidation(
                ok=False,
                stage="base_feature",
                detail=(
                    "every generated test passed on the untouched base and was "
                    "removed; nothing tests the new feature"
                ),
            )
        base_run = run_pytest(
            settings, worktree, ["-q", "--tb=no", "-rA", rel_feature], timeout=timeout
        )
        if base_run.errors:
            return TaskValidation(
                ok=False,
                stage="base_feature",
                detail=f"collection/fixture errors on base:\n{_tail(base_run.output)}",
            )

    if base_run.passed > 0 or base_run.failed == 0:
        return TaskValidation(
            ok=False,
            stage="base_feature",
            detail=(
                f"{base_run.passed}/{len(ids)} feature tests already pass on the "
                f"untouched base (they do not test the new feature):\n{_tail(base_run.output)}"
            ),
            f2p_ids=ids,
        )
    if base_run.failed < len(ids):
        return TaskValidation(
            ok=False,
            stage="base_feature",
            detail=(
                f"only {base_run.failed}/{len(ids)} feature tests ran and failed on "
                f"base:\n{_tail(base_run.output)}"
            ),
            f2p_ids=ids,
        )
    base_summary = f"{base_run.failed}/{len(ids)} failed on base (as required)"
    if trimmed:
        base_summary += f"; dropped {trimmed} that passed on base"

    # 3. Apply the patch; feature tests must all pass now.
    apply_run = run_cmd(["git", "apply", str(patch_path)], cwd=worktree, timeout=120)
    if apply_run.returncode != 0:
        return TaskValidation(
            ok=False,
            stage="apply",
            detail=f"git apply failed after successful --check:\n{_tail(apply_run.stderr or apply_run.stdout or '')}",
            f2p_ids=ids,
        )

    patch_run = run_pytest(settings, worktree, ["-q", "--tb=short", rel_feature], timeout=timeout)
    if patch_run.returncode != 0:
        return TaskValidation(
            ok=False,
            stage="patch_feature",
            detail=(
                f"feature tests fail with the patch applied "
                f"({patch_run.summary}):\n{_tail(patch_run.output)}"
            ),
            f2p_ids=ids,
            base_summary=base_summary,
        )
    patch_summary = f"all {len(ids)} feature tests pass with patch"

    # 4. Regression: the full existing suite must stay green.
    regression_summary = "not run"
    if run_regression:
        full = run_pytest(settings, worktree, ["-q", "--tb=line"], timeout=timeout)
        if full.returncode != 0:
            return TaskValidation(
                ok=False,
                stage="regression",
                detail=(
                    f"regression suite fails with the patch applied "
                    f"({full.summary}):\n{_tail(full.output)}"
                ),
                f2p_ids=ids,
                base_summary=base_summary,
                patch_summary=patch_summary,
            )
        regression_summary = full.summary

    return TaskValidation(
        ok=True,
        f2p_ids=ids,
        base_summary=base_summary,
        patch_summary=patch_summary,
        regression_summary=regression_summary,
    )
