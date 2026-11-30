"""Central configuration for the RepoForge AI factory.

Everything the pipeline needs to know about the target repository, the
baseline test workflow and the required Harbor version lives here so that
later stages never re-invent these values.

The base commit below is a real, stable release commit of pallets/click
(tag 8.5.1) with a clean working tree and a passing baseline test suite.
All five generated tasks must start from this exact commit.
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# --- Target repository -----------------------------------------------------
REPOSITORY_NAME = "pallets/click"
REPOSITORY_URL = "https://github.com/pallets/click.git"
REPOSITORY_LOCAL_PATH = PROJECT_ROOT / "vendor" / "click"
BASE_COMMIT = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
BASE_COMMIT_TAG = "8.5.1"
LANGUAGE = "Python"
PYTHON_VERSION = "3.11"
TEST_RUNNER = "pytest"

# --- Baseline commands (verified at BASE_COMMIT) ---------------------------
# Run inside vendor/click with vendor/.click-venv/python.
BASELINE_INSTALL_COMMAND = "pip install -e ."
BASELINE_TEST_COMMAND = "python -m pytest -q"
BASELINE_VENV = PROJECT_ROOT / "vendor" / ".click-venv"
BASELINE_PYTHON = BASELINE_VENV / "Scripts" / "python.exe"

# --- Harbor / validation ----------------------------------------------------
HARBOR_REQUIRED_SPEC = "0.25.*"
HARBOR_VERSION = "0.25.0"
NOP_AGENT = "nop"
ORACLE_AGENT = "oracle"
ATTEMPTS_PER_TASK = 1  # -k 1
EXPECTED_NOP_REWARD = 0.0
EXPECTED_ORACLE_REWARD = 1.0

# --- Layout ----------------------------------------------------------------
DATA_DIR = PROJECT_ROOT / "data"
REPORTS_DIR = PROJECT_ROOT / "reports"
LOGS_DIR = PROJECT_ROOT / "logs"
DOCS_DIR = PROJECT_ROOT / "docs"
TASKS_DIR = PROJECT_ROOT / "generated_tasks"
BASELINE_RECORD = DATA_DIR / "repository_baseline.json"

# Windows shells default to cp1252, which breaks Harbor's rich output
# (UnicodeEncodeError on the checkmark character). Set this before invoking
# the Harbor CLI from Python.
HARBOR_ENV = {"PYTHONIOENCODING": "utf-8"}

TARGET_REPOS = ("pallets/click", "colinhacks/zod", "open-source-parsers/jsoncpp")


def validate() -> None:
    """Fail fast if the pinned target information is malformed."""
    import re

    if len(BASE_COMMIT) != 40 or re.fullmatch(r"[0-9a-f]{40}", BASE_COMMIT) is None:
        raise ValueError(f"BASE_COMMIT must be a 40-char lowercase hex hash: {BASE_COMMIT!r}")
    if REPOSITORY_NAME not in TARGET_REPOS:
        raise ValueError(f"{REPOSITORY_NAME!r} is not a permitted hackathon repository")
