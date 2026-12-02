"""Runtime configuration for the RepoForge AI factory.

Design rule: **nothing task-specific lives in code.** Every pipeline input -
target repository, pinned commit, language, install/test commands, feature
counts and model access - is read from the environment (``.env``). This module
only knows how to *read, validate and derive paths*; it contains no
repository, commit or feature values.

What is allowed to be a constant here:

* the factory's own folder layout (structural - describes this project),
* competition policy values (e.g. the mandatory Harbor spec), clearly marked.

Everything else comes from ``.env`` (see ``.env.example``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# --- Structural layout (this project, not any task) -------------------------
DATA_DIR = PROJECT_ROOT / "data"
REPORTS_DIR = PROJECT_ROOT / "reports"
LOGS_DIR = PROJECT_ROOT / "logs"
DOCS_DIR = PROJECT_ROOT / "docs"
TASKS_DIR = PROJECT_ROOT / "generated_tasks"
VENDOR_DIR = PROJECT_ROOT / "vendor"
BASELINE_RECORD = DATA_DIR / "repository_baseline.json"

# Competition policy (Innodata AI Hackathon Track 1), not task data.
HARBOR_REQUIRED_SPEC = "0.25.*"

# Windows shells default to cp1252; Harbor's rich output needs UTF-8.
# See reports/failure_cases.md (issue 2).
HARBOR_ENV = {"PYTHONIOENCODING": "utf-8"}


# --- Dependency-free .env loading -------------------------------------------


def load_dotenv(path: Path | None = None) -> Path:
    """Parse ``.env`` into ``os.environ`` without overwriting existing values.

    Deliberately dependency-free: configuration must be readable before any
    package other than Harbor is installed. Returns the path that was read.
    """
    path = path or PROJECT_ROOT / ".env"
    if not path.is_file():
        return path

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
    return path


load_dotenv()


def require(name: str) -> str:
    """Return a mandatory input; fail fast with an actionable message."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Required setting {name} is missing. Add it to "
            f"{PROJECT_ROOT / '.env'} (see .env.example)."
        )
    return value


def optional(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _int_setting(name: str, default: int) -> int:
    raw = optional(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from e


def _float_setting(name: str, default: float) -> float:
    raw = optional(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be a number, got {raw!r}") from e


@dataclass(frozen=True)
class Settings:
    """Immutable view of one factory run's configuration."""

    # Target repository - task data, always supplied by .env
    repo_url: str
    repo_name: str
    repo_tag: str
    base_commit: str  # "" -> resolve REPO_TAG to a hash at analyze time
    allowed_repositories: tuple[str, ...]

    # Tooling - defaults live in .env, detection at analyze time overrides
    language: str
    python_version: str
    install_cmd: str
    test_cmd: str
    baseline_venv: Path

    # Factory tunables
    num_candidates: int
    num_tasks: int
    diversity_threshold: float
    generation_max_attempts: int
    validation_max_age_min: int
    mutation_max_per_task: int
    harbor_run_args: str

    # Container packaging inputs (what the task image needs beyond the repo)
    apt_packages: str
    pip_packages: str
    expected_nop_reward: float
    expected_oracle_reward: float

    # LLM access (may be empty until Phase 4; validated by the LLM client)
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_timeout_sec: float
    llm_max_retries: int
    llm_max_tokens: int  # per-request output cap; 0 = provider default

    def validate(self) -> "Settings":
        """Fail fast on malformed or contradictory configuration."""
        if not self.allowed_repositories:
            raise ValueError("ALLOWED_REPOSITORIES must list at least one repo")
        if self.repo_name not in self.allowed_repositories:
            raise ValueError(
                f"REPO_NAME={self.repo_name!r} is not in ALLOWED_REPOSITORIES="
                f"{self.allowed_repositories}"
            )
        if not self.repo_url.startswith(("http://", "https://", "git@")):
            raise ValueError(f"REPO_URL looks invalid: {self.repo_url!r}")
        if self.base_commit and re.fullmatch(r"[0-9a-f]{40}", self.base_commit) is None:
            raise ValueError(
                f"BASE_COMMIT must be a 40-char lowercase hex hash, got {self.base_commit!r}"
            )
        if not self.base_commit and not self.repo_tag:
            raise ValueError("Set BASE_COMMIT (pin) or REPO_TAG in .env")
        if self.num_candidates < 1:
            raise ValueError("NUM_CANDIDATES must be >= 1")
        if self.num_tasks < 1:
            raise ValueError("NUM_TASKS must be >= 1")
        if self.num_tasks > self.num_candidates:
            raise ValueError("NUM_TASKS cannot exceed NUM_CANDIDATES")
        return self

    @property
    def pinned_commit_required(self) -> bool:
        return bool(self.base_commit)


def clone_dir(settings: "Settings") -> Path:
    """Working clone path, derived from the configured repository name.

    ``vendor/<repo short name>`` - structural layout, never a task literal.
    """
    return VENDOR_DIR / settings.repo_name.rsplit("/", 1)[-1]


def load_settings() -> Settings:
    """Load and validate settings from the environment (.env)."""
    settings = Settings(
        repo_url=require("REPO_URL"),
        repo_name=require("REPO_NAME"),
        repo_tag=optional("REPO_TAG"),
        base_commit=optional("BASE_COMMIT").lower(),
        allowed_repositories=tuple(
            r.strip()
            for r in optional("ALLOWED_REPOSITORIES").split(",")
            if r.strip()
        ),
        language=require("LANGUAGE"),
        python_version=optional("PYTHON_VERSION"),
        install_cmd=require("INSTALL_CMD"),
        test_cmd=require("TEST_CMD"),
        baseline_venv=PROJECT_ROOT / optional("BASELINE_VENV", "vendor/.baseline-venv"),
        num_candidates=_int_setting("NUM_CANDIDATES", 15),
        num_tasks=_int_setting("NUM_TASKS", 5),
        diversity_threshold=_float_setting("DIVERSITY_THRESHOLD", 0.6),
        generation_max_attempts=_int_setting("GENERATION_MAX_ATTEMPTS", 4),
        validation_max_age_min=_int_setting("VALIDATION_MAX_AGE_MIN", 120),
        mutation_max_per_task=_int_setting("MUTATION_MAX_PER_TASK", 40),
        harbor_run_args=optional("HARBOR_RUN_ARGS", "-k 1 --no-delete -y"),
        apt_packages=optional("APT_PACKAGES", "git"),
        pip_packages=optional("PIP_PACKAGES", "pytest"),
        expected_nop_reward=_float_setting("NOP_REWARD", 0.0),
        expected_oracle_reward=_float_setting("ORACLE_REWARD", 1.0),
        llm_api_key=optional("OPENAI_API_KEY"),
        llm_base_url=optional("OPENAI_BASE_URL"),
        llm_model=optional("MODEL_NAME"),
        llm_timeout_sec=_float_setting("LLM_TIMEOUT_SEC", 60.0),
        llm_max_retries=_int_setting("LLM_MAX_RETRIES", 3),
        llm_max_tokens=_int_setting("LLM_MAX_TOKENS", 16384),
    )
    return settings.validate()
