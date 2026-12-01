"""Test discovery and baseline verification.

Test *totals* come from the Phase 0 baseline (recorded inside the task image,
where platform-specific node ids are the ones that will actually execute);
this module only inventories files and verifies the record still matches the
pinned commit.
"""

from __future__ import annotations

import json
from pathlib import Path

from repoforge.config import BASELINE_RECORD
from repoforge.schemas import BaselineRef, TestInventory

_SKIP_PARTS = {".git", "vendor", ".venv", ".click-venv", "__pycache__", "node_modules"}


def find_test_files(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("test_*.py")):
        rel_parts = path.relative_to(root).parts
        if any(part in _SKIP_PARTS for part in rel_parts):
            continue
        found.append(path.relative_to(root).as_posix())
    return found


def dirs_of(root: Path, test_files: list[str]) -> list[str]:
    dirs = sorted({f.rsplit("/", 1)[0] for f in test_files if "/" in f})
    return dirs


def load_baseline(commit: str) -> BaselineRef | None:
    """Read the Phase 0 record; raise if it no longer matches the pin."""
    if not BASELINE_RECORD.is_file():
        return None
    data = json.loads(BASELINE_RECORD.read_text(encoding="utf-8"))
    matches = data.get("base_commit") == commit
    if not matches:
        raise RuntimeError(
            f"baseline record is for commit {data.get('base_commit')} but the clone "
            f"is on {commit}; re-record the baseline before analysing"
        )
    return BaselineRef(
        status=data.get("baseline_status", ""),
        collected_test_count=int(data.get("collected_test_count") or 0),
        test_command=data.get("test_command", ""),
        recorded_at=data.get("recorded_at", ""),
        matches_pin=True,
    )


def build_inventory(test_files: list[str], command: str, baseline: BaselineRef | None) -> TestInventory:
    return TestInventory(
        files=test_files,
        total_tests=baseline.collected_test_count if baseline else 0,
        command=command,
        sample=test_files[:10],
    )
