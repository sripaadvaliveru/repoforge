"""Phase 6 - Harbor agent runner (NOP / Oracle).

Runs ``harbor run -p <task> -a <agent> -o <out>`` with the configured run
arguments, then reads the reward contract from the trial's ``verifier/
reward.txt`` (always written by ``tests/test.sh``, even on verifier errors).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from repoforge.config import Settings
from repoforge.generator.worktree import parse_counts

HARBOR_RUN_TIMEOUT = 1800  # per task per agent (image build + two suites)


def find_harbor() -> str | None:
    found = shutil.which("harbor")
    if found:
        return found
    for name in ("harbor.exe", "harbor.cmd", "harbor"):
        candidate = Path(sys.executable).parent / name
        if candidate.is_file():
            return str(candidate)
    return None


def harbor_command(task_dir: Path, agent: str, out_dir: Path, settings: Settings) -> list[str]:
    exe = find_harbor()
    if exe is None:
        raise RuntimeError(
            "harbor CLI not found - install it into the factory venv "
            "(uv pip install 'harbor==0.25.*')"
        )
    extra = shlex.split(settings.harbor_run_args, posix=os.name != "nt")
    return [exe, "run", "-p", str(task_dir), "-a", agent, "-o", str(out_dir), *extra]


def _newest_reward(out_dir: Path) -> Path | None:
    rewards = list(out_dir.rglob("reward.txt"))
    if not rewards:
        return None
    return max(rewards, key=lambda p: p.stat().st_mtime)


def _runtime(trial_dir: Path) -> float | None:
    """Best-effort wall time from the trial's result.json timestamps."""
    path = trial_dir / "result.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        start = datetime.fromisoformat(data["started_at"])
        end = datetime.fromisoformat(data["finished_at"])
        return round((end - start).total_seconds(), 3)
    except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError):
        return None


def _log_ok(path: Path, *, expect_fail: bool) -> bool:
    """Did the suite behave as designed? (definitive counts, right direction)."""
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    counts = parse_counts(text)
    if counts["errors"] or not (counts["passed"] or counts["failed"]):
        return False
    if expect_fail:
        return counts["failed"] > 0 and counts["passed"] == 0
    return counts["failed"] == 0 and counts["passed"] > 0


def run_agent(task_dir: Path, agent: str, out_root: Path, settings: Settings) -> dict:
    """Run one agent against one task and return its parsed outcome."""
    out_dir = out_root / agent
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = harbor_command(task_dir, agent, out_dir, settings)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=HARBOR_RUN_TIMEOUT,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"{agent} timed out after {HARBOR_RUN_TIMEOUT}s for {task_dir.name}"
        ) from e

    reward_path = _newest_reward(out_dir)
    if reward_path is None:
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        tail = "\n".join(output.splitlines()[-25:])
        raise RuntimeError(
            f"{agent} produced no reward.txt for {task_dir.name} "
            f"(exit {proc.returncode}):\n{tail}"
        )

    try:
        reward = float(reward_path.read_text(encoding="utf-8").strip())
    except ValueError as e:
        raise RuntimeError(
            f"{agent}: unreadable reward in {reward_path}: {e}"
        ) from e

    expected = (
        settings.expected_nop_reward if agent == "nop" else settings.expected_oracle_reward
    )
    verifier_dir = reward_path.parent
    trial_dir = verifier_dir.parent
    return {
        "agent": agent,
        "reward": reward,
        "expected": expected,
        "passed": reward == expected,
        "feature_ok": _log_ok(verifier_dir / "feature_tests.log", expect_fail=(agent == "nop")),
        "regression_ok": _log_ok(verifier_dir / "regression_tests.log", expect_fail=False),
        "job_dir": str(trial_dir),
        "runtime": _runtime(trial_dir),
    }
