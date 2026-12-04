"""Isolated git worktrees and test execution for Phase 5 patch validation.

Every candidate task is validated in a detached worktree of the pinned clone,
so the shared checkout never sees a draft patch. Tests run with the baseline
venv (``BASELINE_VENV``); the editable install is swapped to the worktree for
the duration of a task and restored afterwards.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from repoforge.config import Settings, VENDOR_DIR, clone_dir

WORKTREES_DIR = VENDOR_DIR / "worktrees"

_PASSED = re.compile(r"(\d+) passed")
_FAILED = re.compile(r"(\d+) failed")
_SKIPPED = re.compile(r"(\d+) skipped")
_ERRORS = re.compile(r"(\d+) error")

_QUIET_FLAGS = ("-q", "--quiet")


def single_quiet(cmd: list[str]) -> list[str]:
    """Normalize verbosity to exactly one ``-q``.

    pytest 8 distinguishes: one ``-q`` prints node ids for ``--collect-only``
    and the summary counts for runs; a second ``-q`` (e.g. test_cmd's own
    plus the caller's) silently degrades both to file-level output.
    """
    out: list[str] = []
    seen = False
    for token in cmd:
        if token in _QUIET_FLAGS:
            if seen:
                continue
            seen = True
        out.append(token)
    if not seen:
        out.append("-q")
    return out


def venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 1800,
    input: str | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        input=input,
    )


# --- worktree lifecycle -------------------------------------------------------


def create_worktree(settings: Settings, task_id: str) -> Path:
    clone = clone_dir(settings)
    path = WORKTREES_DIR / task_id
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    proc = run_cmd(
        ["git", "-C", str(clone), "worktree", "add", "--detach", str(path), settings.base_commit]
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git worktree add failed for {task_id}: {(proc.stderr or proc.stdout).strip()}"
        )
    return path


def remove_worktree(settings: Settings, task_id: str) -> None:
    clone = clone_dir(settings)
    path = WORKTREES_DIR / task_id
    if path.exists():
        run_cmd(["git", "-C", str(clone), "worktree", "remove", "--force", str(path)])
    run_cmd(["git", "-C", str(clone), "worktree", "prune"])


def reset_worktree(path: Path) -> None:
    """Return a worktree to its pristine base state.

    ``validate_task`` applies the candidate patch to the worktree. Between
    generation attempts that patch must be reverted or the next attempt's
    ``git apply --check`` sees a dirty tree and fails.
    """
    for args in (
        ["git", "-C", str(path), "reset", "--hard", "HEAD"],
        ["git", "-C", str(path), "clean", "-fdq"],
    ):
        proc = run_cmd(args)
        if proc.returncode != 0:
            raise RuntimeError(
                f"could not reset worktree {path}: "
                f"{(proc.stderr or proc.stdout).strip()}"
            )


def install_editable(settings: Settings, target: Path) -> Path:
    """Install *target* (worktree or clone) into the baseline venv via uv."""
    python = venv_python(settings.baseline_venv)
    proc = run_cmd(
        ["uv", "pip", "install", "--python", str(python), "--no-deps", "-e", str(target)],
        timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"editable install of {target} failed: {(proc.stderr or proc.stdout).strip()}"
        )
    return python


def restore_baseline_install(settings: Settings) -> None:
    """Point the baseline venv back at the pristine clone."""
    install_editable(settings, clone_dir(settings))


# --- test execution -----------------------------------------------------------


def pytest_command(settings: Settings, args: list[str]) -> list[str]:
    tokens = shlex.split(settings.test_cmd, posix=os.name != "nt")
    python = venv_python(settings.baseline_venv)
    if not tokens:
        return [str(python), "-m", "pytest", *args]
    if tokens[0].lower().startswith("python"):
        return [str(python), *tokens[1:], *args]
    # "pytest" on PATH may be an extensionless POSIX script or a Windows
    # .exe launcher; check both, else fall back to -m pytest.
    for name in (tokens[0], tokens[0] + ".exe"):
        script = python.parent / name
        if script.exists():
            return [str(script), *tokens[1:], *args]
    return [str(python), "-m", "pytest", *tokens[1:], *args]


@dataclass
class TestRun:
    returncode: int
    output: str
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    errors: int = 0
    node_ids: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = []
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.passed:
            parts.append(f"{self.passed} passed")
        if self.errors:
            parts.append(f"{self.errors} errors")
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        return ", ".join(parts) or "no counts parsed"


def parse_counts(output: str) -> dict[str, int]:
    """Extract pass/fail/skip/error counts from pytest output."""
    # Only the final summary line carries authoritative counts; scanning the
    # whole text and taking the LAST match avoids per-test log lines.
    def last(pattern: re.Pattern[str]) -> int:
        matches = pattern.findall(output)
        return int(matches[-1]) if matches else 0

    return {
        "passed": last(_PASSED),
        "failed": last(_FAILED),
        "skipped": last(_SKIPPED),
        "errors": last(_ERRORS),
    }


def run_pytest(
    settings: Settings,
    cwd: Path,
    args: list[str],
    *,
    timeout: int = 1800,
) -> TestRun:
    cmd = single_quiet(pytest_command(settings, args))
    try:
        proc = run_cmd(cmd, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return TestRun(returncode=124, output=f"pytest timed out after {timeout}s")
    output = (proc.stdout or "") + (proc.stderr or "")
    counts = parse_counts(output)
    return TestRun(returncode=proc.returncode, output=output, **counts)


def collect_node_ids(settings: Settings, cwd: Path, target: str) -> list[str]:
    run = run_pytest(settings, cwd, ["--collect-only", "-q", target])
    return [line.strip() for line in run.output.splitlines() if "::" in line]
